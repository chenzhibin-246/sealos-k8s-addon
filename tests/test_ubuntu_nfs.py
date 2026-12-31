"""Jammy offline dependency, startup, and storage tests. No real service or disk changes."""
from contextlib import ExitStack, nullcontext, redirect_stdout
import importlib.util
import io
from pathlib import Path
import subprocess as sp
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import linux_packages as linux
import nfs_rpc
import nfs_server as nfs
import official
import offline as host
import ubuntu_nfs as jammy
from test_official import archive, example_pins


class Jammy(unittest.TestCase):
    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        self.mock = ctx.enter_context
        self.mock(redirect_stdout(io.StringIO()))
        self.root = Path(self.mock(tempfile.TemporaryDirectory())).resolve()
        self.policy = self.mock(patch.object(jammy, "POLICY", self.root / "policy-rc.d"))
        self.mock(patch.object(jammy.disk, "trusted"))

    def test_system_boundaries(self):
        for name in ("rocky 9.0", "ubuntu 22.04", "ubuntu 20.04", "ubuntu 24.04", "debian 12"):
            with self.subTest(name=name), patch.object(nfs, "read", return_value=name):
                if name in ("rocky 9.0", "ubuntu 22.04"):
                    self.assertEqual(nfs.local_system(), name)
                else:
                    with self.assertRaisesRegex(RuntimeError, "Ubuntu 22.04"):
                        nfs.local_system()
        self.assertEqual(nfs_rpc.pipe_location('ID=ubuntu\nVERSION_ID="22.04"\n'),
                         (Path("/run/rpc_pipefs"), "run-rpc_pipefs.mount"))
        self.assertEqual(nfs_rpc.pipe_location('ID="rocky"\nVERSION_ID="9.0"\n'),
                         (Path("/var/lib/nfs/rpc_pipefs"), "var-lib-nfs-rpc_pipefs.mount"))

    def test_architecture_and_installed_packages(self):
        rows = "libfoo amd64 ii  1:9.0\nlibbar all hi  4\nlibother i386 ii  2\nrpcbind amd64 rc  1\n"
        with patch.object(jammy, "read", side_effect=["amd64", rows]):
            self.assertEqual(jammy.installed(), {"libfoo": "1:9.0", "libbar": "4"})
        with patch.object(jammy, "read", return_value="arm64"), self.assertRaisesRegex(RuntimeError, "amd64"):
            jammy.installed()

    def test_nfs_server_not_a_generic_dependency(self):
        pins = official.addons()
        old = linux.layout(pins)
        new = linux.layout(linux.extended(pins))
        self.assertEqual((len(old), len(new)), (24, 43))
        self.assertIn("deb/nfs-check/" + host.NFS_DEB, old)
        self.assertEqual(new["deb/nfs-server/" + host.NFS_DEB], linux.NFS)
        self.assertEqual(len(set(new.values())), 43)
        self.assertEqual({n for n in old if n.startswith("rpm/")}, {n for n in new if n.startswith("rpm/")})
        self.assertEqual(sum(n.endswith(".deb") for n in new), 26)
        self.assertEqual(sum(n.startswith("host-packages/packages/") for n in new.values()), 6)
        self.assertFalse(set(new.values()) & set(official.component_pins()))
        self.assertNotIn(jammy.SERVER, jammy.CLIENT)
        self.assertNotIn("xfsprogs", jammy.CLIENT)

    def test_extra_library_selection_never_replaces_installed_versions(self):
        (self.root / linux.SUPPORT).mkdir(parents=True)
        with patch.object(jammy, "package", side_effect=lambda kit, name, sha: kit / name):
            client = jammy.libraries(self.root, {"libwrap0": "installed"}, client=True)
            storage = jammy.libraries(self.root, {"libicu70": "installed"}, client=False)
        self.assertEqual({p.name.split("_")[0] for p in client}, jammy.CLIENT - {"libwrap0"})
        self.assertEqual({p.name.split("_")[0] for p in storage},
                         {"libbsd0", "libedit2", "libinih1", "libmd0", "libsqlite3-0", "psmisc", "xfsprogs"})

    def test_apt_metadata_must_match_name_version_and_architecture(self):
        server = self.root / linux.NFS
        server.parent.mkdir()
        server.touch()
        with patch.object(linux, "verify_package") as verify, patch.object(jammy, "read") as read:
            read.return_value = "nfs-kernel-server 1:2.6.1-1ubuntu1.2 amd64"
            self.assertEqual(jammy.package(self.root, linux.NFS, host.NFS_SHA), server)
            verify.assert_called_once_with(server, host.NFS_SHA)
            for mismatch in ("nfs-kernel-server 1:2.6.1-1ubuntu1.2 arm64", "other 2.6.1-1ubuntu1.2 amd64",
                             "nfs-kernel-server 2.6.0 amd64"):
                read.return_value = mismatch
                with self.assertRaisesRegex(RuntimeError, "不匹配"):
                    jammy.package(self.root, linux.NFS, host.NFS_SHA)
            server.unlink()
            server.symlink_to(self.root / "other")
            with self.assertRaisesRegex(RuntimeError, "可信"):
                jammy.package(self.root, linux.NFS, host.NFS_SHA)

    def test_policy_applies_only_to_nfs_and_restores_on_error(self):
        with self.assertRaisesRegex(RuntimeError, "simulated failure"), jammy.block_autostart():
            for service in ("nfs-server.service", "nfs-kernel-server", "nfs-mountd.service", "nfsdcld",
                            "nfs-idmapd.service", "nfs-blkmap"):
                self.assertEqual(sp.run(["sh", self.policy, "--quiet", service, "start"]).returncode, 101)
            self.assertEqual(sp.run(["sh", self.policy, "ssh.service", "start"]).returncode, 0)
            raise RuntimeError("simulated failure")
        self.assertFalse(self.policy.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_existing_and_concurrently_replaced_policy_preserved(self):
        self.policy.write_text("customer")
        with self.assertRaises(FileExistsError), jammy.block_autostart():
            self.fail("overwrote existing policy")
        self.assertEqual(self.policy.read_text(), "customer")
        with self.assertRaisesRegex(RuntimeError, "已有"):
            jammy.plan(self.root, {}, fresh=False)
        self.policy.unlink()
        with self.assertRaisesRegex(RuntimeError, "变化"), jammy.block_autostart():
            self.policy.unlink()
            self.policy.write_text("replacement")
        self.assertEqual(self.policy.read_text(), "replacement")

    def test_only_preview_before_kubernetes(self):
        self.mock(patch.object(jammy, "installed", return_value={}))
        self.mock(patch.object(jammy, "source", return_value=nullcontext(self.root)))
        self.mock(patch.object(jammy, "package", side_effect=lambda kit, name, sha: kit / name))
        self.mock(patch.object(jammy.shutil, "which", return_value="ok"))
        simulate = self.mock(patch.object(host, "deb_preview", return_value=["nfs-kernel-server"]))
        run = self.mock(patch.object(jammy, "run"))
        self.assertTrue(jammy.provision(self.root, preview=True, fresh=True))
        self.assertEqual(len(simulate.call_args.args[0]), 7)
        run.assert_not_called()
        self.assertFalse(self.policy.exists())
        with self.assertRaisesRegex(RuntimeError, "仅模拟"):
            jammy.provision(self.root, preview=False, fresh=True)

    def test_client_transaction_supplements_only_missing_base_libraries(self):
        deps = self.root / "host-packages"
        base = deps / "packages/socat_1_amd64.deb"
        base.parent.mkdir(parents=True)
        base.touch()
        (self.root / linux.SUPPORT).mkdir(parents=True)
        self.mock(patch.object(linux, "jammy_files", return_value=linux.jammy_files()))
        self.mock(patch.object(host, "KIT", self.root))
        self.mock(patch.object(host, "ENTRY", self.root / "k8s.py"))
        self.mock(patch.object(host, "DEPS", deps))
        self.mock(patch.object(jammy, "package", side_effect=lambda kit, name, sha: kit / name))
        self.mock(patch.object(jammy, "installed", return_value={n: "1" for n in jammy.CLIENT - {"libwrap0"}}))
        self.mock(patch.object(host, "verify_files"))
        preview = self.mock(patch.object(host, "deb_preview"))
        self.mock(patch.object(host, "deb_cache", side_effect=lambda debs: nullcontext({"APT_CONFIG": "private"})))
        run = self.mock(patch.object(host, "run"))
        host.install_host_packages()
        actual = preview.call_args.args[0]
        self.assertEqual([p.name.split("_")[0] for p in actual], ["socat", "libwrap0"])
        run.assert_called_once_with("apt-get", *host.APT_OFFLINE, "-y", "install", *actual,
                                    env={"APT_CONFIG": "private"})

    def test_apt_failure_removes_private_policy_without_starting_services(self):
        self.mock(patch.object(jammy, "source", side_effect=lambda kit: nullcontext(kit)))
        self.mock(patch.object(jammy, "installed", return_value={}))
        self.mock(patch.object(jammy, "plan", return_value=[self.root / linux.NFS]))
        self.mock(patch.object(host, "deb_cache", side_effect=lambda debs: nullcontext({})))
        run = self.mock(patch.object(jammy, "run", side_effect=sp.CalledProcessError(100, "apt-get")))
        with self.assertRaises(sp.CalledProcessError):
            jammy.provision(self.root, preview=False)
        self.assertEqual(run.call_count, 1)
        self.assertEqual(run.call_args.args[0], "apt-get")
        self.assertFalse(self.policy.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_no_server_restart_or_download_if_ready(self):
        with patch.object(jammy, "installed", return_value={jammy.SERVER: "present"}), \
                patch.object(jammy.shutil, "which", return_value="ok"), patch.object(jammy, "source") as src, \
                patch.object(jammy, "run") as run:
            self.assertFalse(jammy.provision(self.root, preview=False))
        src.assert_not_called()
        run.assert_not_called()

    def test_missing_tools_legacy_bundle_and_unexpected_apt_changes(self):
        self.mock(patch.object(jammy, "package", side_effect=lambda kit, name, sha: kit / name))
        with patch.object(jammy.shutil, "which", return_value=None), self.assertRaisesRegex(RuntimeError, "psmisc"):
            jammy.plan(self.root, {}, fresh=False)
        with patch.object(jammy.shutil, "which", return_value="ok"), \
                patch.object(host, "deb_preview", return_value=["unexpected"]), \
                self.assertRaisesRegex(RuntimeError, "清单外"):
            jammy.plan(self.root, {}, fresh=True)

    def test_package_install_inhibits_early_start_and_checks_port(self):
        self.mock(patch.object(jammy, "source", side_effect=lambda kit: nullcontext(kit)))
        self.mock(patch.object(jammy, "plan", return_value=[self.root / linux.NFS]))
        self.mock(patch.object(host, "deb_cache", side_effect=lambda debs: nullcontext({"APT_CONFIG": "private"})))
        def run(*args, **kwargs):
            if args[0] == "apt-get":
                self.assertIn("--no-download", args)
                self.assertIn("--no-remove", args)
                self.assertTrue(self.policy.is_file())
                self.assertEqual(kwargs["env"]["APT_CONFIG"], "private")
            else:
                self.assertFalse(self.policy.exists())
                self.assertEqual(args, ("systemctl", "daemon-reload"))
        self.mock(patch.object(jammy, "run", side_effect=run))
        for state in ("inactive", "active"):
            with patch.object(jammy, "installed", side_effect=[{}, {jammy.SERVER: "version"}]), \
                    patch.object(jammy, "read", side_effect=[state, ""]):
                if state == "active":
                    with self.assertRaisesRegex(RuntimeError, "提前启动"):
                        jammy.provision(self.root, preview=False)
                else:
                    self.assertTrue(jammy.provision(self.root, preview=False))
            self.assertFalse(self.policy.exists())

    def test_local_standalone_uses_adjacent_checked_archive_and_cleans_up(self):
        with self.assertRaisesRegex(RuntimeError, "linux-packages"), jammy.source(self.root):
            self.fail("missing archive")
        (self.root / linux.ARCHIVE).touch()
        with patch.object(official, "stage_packages") as stage, jammy.source(self.root) as folder:
            stage.assert_called_once_with(self.root / linux.ARCHIVE, folder)
            self.assertTrue(folder.is_dir())
        self.assertFalse(folder.exists())


class ExtendedArchive(unittest.TestCase):
    def test_linux_only_rebuild_from_cache_is_atomic_offline_and_reproducible(self):
        spec = importlib.util.spec_from_file_location("build_kit", Path(official.__file__).with_name("build-kit.py"))
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        with tempfile.TemporaryDirectory() as tmp, redirect_stdout(io.StringIO()):
            root = Path(tmp).resolve()
            kit = root / "input"
            original = example_pins(kit)
            old = root / "old"
            linux.export(kit, old, original)
            args = SimpleNamespace(overlay=False, addons_from=None, sealos_archive=None, sealos_sha256=None,
                                   linux_from=old, output=root / "delivery", debs=root / "cache",
                                   mirror="https://invalid.example/ubuntu", download=False)
            args.debs.mkdir()
            cache = args.debs / "downloaded.deb"
            cache.write_bytes((kit / linux.NFS).read_bytes() + b"abc")
            lock = {"pool/main/test_1_all.deb": host.digest(cache)}
            with patch.object(linux, "jammy_files", return_value=lock), \
                    patch.object(official, "addons", return_value=original), \
                    patch.object(builder.urllib.request, "urlopen") as fetch:
                payload = cache.read_bytes()
                cache.write_bytes(b"wrong")
                with self.assertRaisesRegex(RuntimeError, "缺少"):
                    builder.build(args)
                self.assertFalse(args.output.exists())
                cache.write_bytes(payload)
                builder.build(args)
                self.assertEqual({p.name for p in args.output.iterdir()}, {linux.ARCHIVE, linux.ARCHIVE + ".sha256"})
                args.linux_from = args.output / linux.ARCHIVE
                args.output = root / "rebuilt"
                cache.unlink()
                builder.build(args)
                self.assertEqual(args.linux_from.read_bytes(), (args.output / linux.ARCHIVE).read_bytes())
                fetch.assert_not_called()

    def test_legacy_and_new_layout_have_independent_pins(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp).resolve()
            kit = root / "input"
            original = example_pins(kit)
            deb = (kit / linux.NFS).read_bytes()
            extra = kit / linux.SUPPORT / "test_1_all.deb"
            extra.parent.mkdir(parents=True)
            extra.write_bytes(deb)
            with patch.object(linux, "jammy_files", return_value={"pool/main/test_1_all.deb": host.digest(extra)}), \
                    patch.object(official, "addons", return_value=original):
                for variant, pins in (("old", original), ("new", linux.extended(original))):
                    folder = root / variant
                    linux.export(kit, folder, pins)
                    stage = root / (variant+"-dir")
                    official.stage_packages(folder, stage)
                    self.assertEqual((stage / linux.SUPPORT / extra.name).exists(), variant == "new")
                    files = [("linux-packages/" + str(p.relative_to(folder)), p.read_bytes())
                             for p in folder.rglob("*") if p.is_file()]
                    path = root / (variant + ".tar.gz")
                    archive(path, files, "w:gz")
                    target = root / (variant + "-tar")
                    official.stage_packages(path, target, host.digest(path))
                    self.assertEqual((target / linux.SUPPORT / extra.name).exists(), variant == "new")
                    self.assertEqual((target / linux.NFS).read_bytes(), deb)
                    self.assertFalse((target / "host-packages/packages" / extra.name).exists())
                    if variant == "new":
                        archive(path, [(n, b"untrusted" if n.endswith(extra.name) else b) for n, b in files], "w:gz")
                        with self.assertRaisesRegex(RuntimeError, "SHA256"):
                            official.stage_packages(path, root / "tamper", host.digest(path))
                        archive(path, [(n, b) for n, b in files if not n.endswith(extra.name)], "w:gz")
                        with self.assertRaisesRegex(RuntimeError, "缺少"):
                            official.stage_packages(path, root / "incomplete", host.digest(path))
