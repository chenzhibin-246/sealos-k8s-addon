"""Local NFS safety checks. Never provision a real disk, service or cluster here."""

from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import Mock, patch, call

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cluster
import nfs_disk as disk
import nfs_server as nfs
import offline as host
import roundtrip
import storage_check

MASTER = "192.168.7.10"
SECOND = "192.168.7.11"
DEV = "/dev/vdb"
UUID = "12345678-1234-1234-1234-123456789abc"
OPT = nfs.Options(MASTER, MASTER, Path(nfs.SHARE), DEV, "SN123", "nfs-client")
BLANK = disk.Disk(Path(DEV), "253:16", "SN123", 300 * 1024**3, "")
USED = disk.Disk(Path(DEV), "253:16", "SN123", BLANK.size, UUID)
MOUNT = f"UUID={UUID} {OPT.path} xfs defaults,nofail,nodev,nosuid 0 0\n"


class StorageCLI(unittest.TestCase):
    def parse(self, *args):
        with patch.object(sys, "argv", ["k8s.py", args[0], "--master-ip", MASTER, *args[1:]]):
            cluster.cli()

    def test_install_and_preflight_custom_parameters(self):
        for action in ("check", "install"):
            with patch.object(roundtrip, "launch") as launch:
                self.parse(
                    action,
                    "--offline-dir",
                    "/opt/media",
                    "--data-disk",
                    "/dev/nvme1n1",
                    "--mount-path",
                    "/srv/shared/exports",
                    "--nfs-server-ip",
                    SECOND,
                    "--storage-class",
                    "nfs-data",
                    "--format-empty-disk",
                    "serial-42",
                )
                a, _, stages, _ = launch.call_args.args
                self.assertEqual(
                    a.storage,
                    nfs.Options(
                        MASTER, SECOND, Path("/srv/shared/exports"), "/dev/nvme1n1", "serial-42", "nfs-data"
                    ),
                )
                self.assertEqual("nfs" in stages, action == "install")

    def test_setup_nfs_and_external_explicit_mode(self):
        with patch.object(host, "linux"), patch.object(nfs, "setup") as setup:
            self.parse("setup-nfs", "--data-disk", DEV, "--plan")
            o = setup.call_args.args[0]
            self.assertEqual(
                (o.master, o.server, str(o.path), o.name), (MASTER, MASTER, nfs.SHARE, "nfs-client")
            )
            self.assertTrue(setup.call_args.kwargs["preview"])
            self.assertFalse(o.restart_if_idle)
            self.parse("setup-nfs", "--data-disk", DEV, "--restart-nfs-if-idle", "--verify-rw")
            self.assertTrue(setup.call_args.args[0].restart_if_idle)
            self.assertTrue(setup.call_args.kwargs["verify_rw"])
            self.parse(
                "setup-nfs", "--external-nfs", "--nfs-server-ip", SECOND, "--nfs-mount-path", "/shared"
            )
            o = setup.call_args.args[0]
            self.assertFalse(o.device)
            self.assertEqual(
                nfs.storage_class(o)["parameters"],
                {"server": SECOND, "share": "/shared", "onDelete": "archive"},
            )

    def test_bad_options_never_launch_a_job(self):
        for flags in (
            ["setup-nfs"],
            ["setup-nfs", "--nfs-server-ip", SECOND],
            ["setup-nfs", "--external-nfs", "--nfs-mount-path", "/nfs"],
            ["setup-nfs", "--data-disk", DEV, "--external-nfs"],
            ["setup-nfs", "--data-disk", DEV, "--storage-class", "bad:name"],
            ["setup-nfs", "--data-disk", DEV, "--format-empty-disk", ""],
            ["setup-nfs", "--data-disk", DEV, "--verify-rw", "--plan"],
            ["setup-nfs", "--external-nfs", "--nfs-server-ip", SECOND, "--nfs-mount-path", "/data",
             "--restart-nfs-if-idle"],
            ["setup-nfs", "--data-disk", DEV, "--format-empty-disk", "SN1", "--restart-nfs-if-idle"],
            ["install", "--offline-dir", "/opt/offline", "--data-disk", DEV, "--restart-nfs-if-idle"],
            ["install", "--data-disk", DEV],
            ["install", "--offline-dir", "/opt/media", "--data-disk", ""],
            ["check", "--format-empty-disk", "abc"],
            ["check", "--data-disk", "/dev/../etc/passwd"],
        ):
            with (
                self.subTest(flags=flags),
                redirect_stderr(io.StringIO()),
                patch.object(host, "linux") as linux,
                patch.object(roundtrip, "launch") as launch,
                self.assertRaises(SystemExit) as result,
            ):
                self.parse(*flags)
            self.assertEqual(result.exception.code, 2)
            launch.assert_not_called()
            linux.assert_not_called()

    def test_standalone_file_validates_without_checkout_or_root(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = Path(tmp) / "k8s.py"
            entry.write_bytes((Path(__file__).resolve().parents[1] / "k8s.py").read_bytes())
            for command in (["setup-nfs"], ["install", "--offline-dir", "/opt/media"]):
                r = sp.run(
                    [
                        sys.executable,
                        "-I",
                        "-B",
                        str(entry),
                        *command,
                        "--master-ip",
                        MASTER,
                        "--data-disk",
                        DEV,
                        "--nfs-mount-path",
                        "/data/../etc",
                    ],
                    cwd=tmp,
                    capture_output=True,
                    text=True,
                )
                self.assertNotEqual(r.returncode, 0)
                self.assertIn("绝对路径", r.stderr)
                self.assertNotIn("Traceback", r.stderr)


class DiskGuards(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = stack.enter_context
        self.root = Path(self.patch(tempfile.TemporaryDirectory())).resolve()
        self.target = self.root / "nfs"
        self.o = nfs.Options(MASTER, MASTER, self.target, DEV, "SN123", "nfs-client")
        self.patch(redirect_stdout(io.StringIO()))

    def test_reject_unsafe_paths(self):
        for name in (
            "/",
            "/etc/test",
            "/usr/lib/t",
            "/var/lib/etcd",
            "/data",
            "relative/m",
            "/data//nfs",
            "/mnt/nfs/",
            "/vol/a b",
            "/mnt/../x",
            "/mnt/a%p",
            "/mnt/nfs\nx",
            "/opt/sealos-release/work",
            "/srv/x#y",
        ):
            with self.subTest(name=name), self.assertRaises(RuntimeError):
                disk.validate_path(name)
        self.assertEqual(disk.validate_path("/custom/share_nfs/data-1"), Path("/custom/share_nfs/data-1"))

    def test_fstab_conflicts_and_duplicates(self):
        for content in (
            MOUNT,
            f"{DEV} /other xfs defaults 0 0\n",
            f"/dev/vdc {OPT.path}/child xfs defaults\n",
            "/dev/vda / ext4 defaults\nbad line\n",
        ):
            with self.subTest(content=content), self.assertRaises(RuntimeError):
                disk.check_fstab(content, BLANK, OPT.path)
        self.assertTrue(disk.check_fstab("# comment\n" + MOUNT, USED, OPT.path))
        for flag in ("noauto", "ro", "bind"):
            with self.assertRaises(RuntimeError):
                disk.check_fstab(MOUNT.replace("defaults", flag), USED, OPT.path)
        with self.assertRaises(RuntimeError):
            disk.check_fstab(MOUNT * 2, USED, OPT.path)
        self.assertFalse(disk.check_fstab("/dev/vda1 / ext4 defaults 0 1\n", BLANK, OPT.path))

    def test_whole_disk_and_holder_guards(self):
        device = Mock()
        device.is_block_device.return_value = True
        device.stat.return_value.st_rdev = os.makedev(8, 16)
        valid = {
            "name": str(device),
            "maj:min": "8:16",
            "type": "disk",
            "size": BLANK.size,
            "serial": "SN123",
            "wwn": None,
            "ro": False,
            "uuid": None,
            "mountpoint": None,
        }
        for override in (
            {"type": "part"},
            {"type": "lvm"},
            {"ro": True},
            {"children": [{"name": "vdb1"}]},
            {"serial": ""},
            {"maj:min": "8:32"},
        ):
            with (
                self.subTest(change=override),
                patch.object(
                    disk, "read", return_value=json.dumps({"blockdevices": [dict(valid, **override)]})
                ),
                patch.object(Path, "iterdir", return_value=[]),
                self.assertRaises(RuntimeError),
            ):
                disk.inspect_device(device)
        with (
            patch.object(disk, "read", return_value=json.dumps({"blockdevices": [valid]})),
            patch.object(Path, "iterdir", return_value=[Path("dm-1")]),
            self.assertRaisesRegex(RuntimeError, "占用"),
        ):
            disk.inspect_device(device)

    def test_blank_probe_fails_closed(self):
        with (
            patch.object(disk, "read") as wipe,
            patch.object(sp, "run") as probe,
            patch.object(os, "open") as op,
        ):
            wipe.side_effect = sp.CalledProcessError(1, "wipefs")
            with self.assertRaises(sp.CalledProcessError):
                disk.check_blank(BLANK)
            probe.assert_not_called()
            wipe.side_effect = None
            for signature, code, out, err in [
                ("gpt", 2, b"", b""),
                ("", 0, b"data", b""),
                ("", 1, b"", b""),
                ("", 2, b"", b"failure"),
                ("", 8, b"", b""),
            ]:
                wipe.return_value = signature
                probe.return_value = sp.CompletedProcess([], code, out, err)
                with self.assertRaisesRegex(RuntimeError, "签名"):
                    disk.check_blank(BLANK)
                self.assertIn("--output", wipe.call_args.args)
            op.assert_not_called()

    def test_raw_block_user_prevents_format(self):
        with (
            patch.object(disk, "read", return_value=""),
            patch.object(
                sp,
                "run",
                side_effect=[sp.CompletedProcess([], 2, b"", b""), sp.CompletedProcess([], 0, b"", b"")],
            ),
            patch.object(os, "open") as op,
            self.assertRaisesRegex(RuntimeError, "占用"),
        ):
            disk.check_blank(BLANK)
        op.assert_not_called()

    def test_nonzero_raw_data_blocks_format(self):
        device = disk.Disk(Path(DEV), "8:16", BLANK.serial, BLANK.size, "")
        with (
            patch.object(disk, "read", return_value=""),
            patch.object(
                sp,
                "run",
                side_effect=[sp.CompletedProcess([], 2, b"", b""), sp.CompletedProcess([], 1, b"", b"")],
            ),
            patch.object(os, "open", return_value=42) as op,
            patch.object(os, "close") as close,
            patch.object(os, "fstat", return_value=Mock(st_rdev=os.makedev(8, 16))),
            patch.object(os, "pread", return_value=b"data"),
            self.assertRaisesRegex(RuntimeError, "非零"),
        ):
            disk.check_blank(device)
        self.assertTrue(op.call_args.args[1] & os.O_EXCL)
        close.assert_called_once_with(42)

    def inspect_fixture(self):
        self.patch(patch.object(disk, "trusted"))
        self.patch(patch.object(disk, "device_path", return_value=Path(DEV)))
        self.device = self.patch(
            patch.object(disk, "inspect_device", return_value=({"fstype": None, "mountpoint": None}, BLANK))
        )
        self.patch(patch.object(disk, "contents", return_value=""))
        self.rows = {"mountinfo": "1 0 8:0 / / rw - ext4 /dev/vda rw\n", "swaps": "Filename Type\n"}
        self.patch(patch.object(Path, "read_text", lambda p: self.rows[p.name]))
        self.patch(patch.object(disk.shutil, "which", return_value="mkfs.xfs"))
        self.sample = self.patch(patch.object(disk, "check_blank"))
        self.run = self.patch(patch.object(disk, "run"))

    def test_preview_never_formats_and_confirmation_is_exact(self):
        self.inspect_fixture()
        for confirmation in (None, "wrong", "SN123"):
            o = nfs.Options(MASTER, MASTER, self.target, DEV, confirmation, "nfs-client")
            if confirmation != "wrong":
                self.assertEqual(disk.inspect(o, preview=True)[0], BLANK)
            if confirmation != "SN123":
                with self.assertRaisesRegex(RuntimeError, "序列号"):
                    disk.mount(o, BLANK)
        self.assertTrue(all("-N" in a.args for a in self.run.call_args_list))
        self.assertFalse(self.target.exists())

    def test_deferred_jammy_tools_do_not_bypass_disk_safety(self):
        self.inspect_fixture()
        with patch.object(disk.shutil, "which", return_value=None):
            disk.inspect(self.o, preview=True, defer_tools=True)
            self.sample.assert_called_once_with(BLANK, defer_fuser=True)
            self.run.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "xfsprogs"):
                disk.mount(self.o, BLANK)
            self.run.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "序列号"):
                disk.inspect(replace(self.o, confirm="other"), preview=True, defer_tools=True)

    def test_root_mount_swap_symlink_and_nonempty_directory_are_refused(self):
        self.inspect_fixture()
        self.rows["mountinfo"] = "1 0 253:16 / / rw - xfs /dev/vdb rw\n"
        with self.assertRaises(RuntimeError):
            disk.inspect(self.o)
        self.rows["mountinfo"] = ""
        self.rows["swaps"] += "\n/dev/vdb partition\n"
        with self.assertRaisesRegex(RuntimeError, "swap"):
            disk.inspect(self.o)
        self.rows["swaps"] = ""
        self.target.symlink_to(self.root)
        with self.assertRaisesRegex(RuntimeError, "目录"):
            disk.inspect(self.o)
        self.target.unlink()
        self.target.mkdir()
        (self.target / "old").touch()
        with self.assertRaisesRegex(RuntimeError, "非空"):
            disk.inspect(self.o)
        self.run.assert_not_called()
        self.sample.assert_not_called()

    def test_disk_replacement_and_existing_filesystem_never_run_mkfs(self):
        with patch.object(disk, "inspect", return_value=(USED, MOUNT)), patch.object(disk, "run") as run:
            self.assertEqual(disk.mount(self.o, USED), UUID)
            with self.assertRaisesRegex(RuntimeError, "不一致"):
                disk.mount(self.o, BLANK)
            run.assert_not_called()
        self.inspect_fixture()
        self.device.return_value = ({"fstype": "xfs", "mountpoint": None}, USED)
        with self.assertRaisesRegex(RuntimeError, "绝不重新格式化"):
            disk.mount(self.o, USED)
        self.run.assert_not_called()

    def test_atomic_config_and_drift(self):
        f = self.root / "test.conf"
        f.write_text("original\n")
        with patch.object(disk, "trusted"):
            with self.assertRaisesRegex(RuntimeError, "变化"):
                disk.write_config(f, "stale", "ours")
            disk.write_config(f, "original\n", "next\n")
            disk.write_config(f, "next\n", "next\n")
            self.assertEqual(f.read_text(), "next\n")
            (backup,) = self.root.glob("test.conf.before-sealos-*")
            self.assertEqual(backup.read_text(), "original\n")

    def test_new_disk_mount_and_uuid_validation(self):
        fstab = self.root / "fstab"
        fstab.write_text("# root\n")
        self.patch(patch.object(disk, "FSTAB", fstab))
        self.patch(patch.object(disk, "inspect", return_value=(BLANK, fstab.read_text())))
        self.patch(patch.object(disk, "inspect_device", return_value=({}, BLANK)))
        self.patch(patch.object(disk, "device_path", return_value=BLANK.path))
        self.patch(patch.object(disk, "trusted"))
        self.patch(patch.object(disk, "read", side_effect=[UUID, "xfs", UUID]))
        self.patch(patch.object(Path, "stat", autospec=True, side_effect=self.mock_stat()))
        run = self.patch(patch.object(disk, "run"))
        chown = self.patch(patch.object(os, "chown"))
        self.assertEqual(disk.mount(self.o, BLANK), UUID)
        chown.assert_called_once_with(self.target, 65534, 65534)
        self.assertEqual(fstab.read_text().count(f"UUID={UUID} "), 1)
        self.assertEqual(
            [c.args[0] for c in run.call_args_list], ["mkfs.xfs", "udevadm", "findmnt", "systemctl", "mount"]
        )
        self.assertNotIn("-f", run.call_args_list[0].args)
        self.assertIn("nodev,nosuid", fstab.read_text())

    def mock_stat(self):
        original = Path.stat

        def fake_stat(p, *args, **kw):
            if p == BLANK.path:
                return Mock(st_rdev=original(self.root).st_dev)
            return original(p, *args, **kw)

        return fake_stat


class PermanentStorage(unittest.TestCase):
    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        self.mock = ctx.enter_context
        self.mock(redirect_stdout(io.StringIO()))
        self.root = Path(self.mock(tempfile.TemporaryDirectory())).resolve()
        self.foreign = nfs.Options(MASTER, SECOND, Path("/some/share"), None, None, "shared")

    def test_rocky_v4_config_uses_secondary_ip_and_uuid(self):
        with patch.object(nfs, "read", side_effect=["test.mount", f"local {SECOND} dev lo src {SECOND}"]):
            o = nfs.Options(MASTER, SECOND, Path("/srv/tenant/runtime"), DEV, None, "shared")
            cfg = nfs.config(o, UUID)
        self.assertIn("RequiresMountsFor=/srv/tenant/runtime", cfg[nfs.UNIT])
        self.assertIn("UUID=" + UUID, cfg[nfs.UNIT])
        self.assertIn("BindsTo=test.mount", cfg[nfs.UNIT])
        self.assertIn("host=" + SECOND, cfg[nfs.OVERRIDE])
        self.assertIn("vers3=n", cfg[nfs.OVERRIDE])
        self.assertIn("--no-tcp --no-udp", cfg[nfs.MOUNTD])
        self.assertEqual(
            cfg[nfs.EXPORT], f"{o.path} {SECOND}(rw,sync,secure,root_squash,no_subtree_check,mountpoint)\n"
        )
        with (
            patch.object(nfs, "read", return_value=f"{SECOND} via {MASTER} dev eth0 src {MASTER}"),
            self.assertRaises(RuntimeError),
        ):
            nfs.client_ip(o)

    def test_local_ip_required_on_local_server_and_remote_only_checks_connectivity(self):
        with (
            patch.object(nfs, "read", side_effect=["rocky 9.0", f"inet {MASTER}/24 dev eth0"]),
            patch.object(disk, "inspect") as probe,
            patch.object(nfs.socket, "create_connection") as connect,
        ):
            with self.assertRaisesRegex(RuntimeError, "不在本机"):
                nfs.preflight(nfs.Options(MASTER, SECOND, OPT.path, DEV, None, OPT.name), preview=True)
            self.assertIsNone(nfs.preflight(self.foreign, preview=False))
            connect.assert_called_once_with((SECOND, 2049), timeout=5)
            probe.assert_not_called()

    def test_existing_class_must_match_and_no_other_default_or_pending_claim(self):
        cls = nfs.storage_class(OPT)
        with (
            patch.object(cluster, "get", return_value={"items": [cls]}) as get,
            patch.object(cluster, "kube") as kube,
        ):
            self.assertTrue(nfs.class_exists(OPT))
            for change in (
                dict(parameters={"server": SECOND}),
                dict(mountOptions=[]),
                dict(provisioner="other"),
                dict(reclaimPolicy="Retain"),
                dict(metadata={"name": "nfs-client"}),
                dict(metadata={"name": "other", "annotations": {nfs.DEFAULT: "true"}}),
                dict(
                    metadata={
                        "name": "other",
                        "annotations": {"storageclass.beta.kubernetes.io/is-default-class": "true"},
                    }
                ),
            ):
                get.return_value = {"items": [dict(cls, **change)]}
                with self.assertRaises(RuntimeError):
                    nfs.class_exists(OPT)
            for spec in ({}, {"storageClassName": "nfs-client"}):
                get.side_effect = [{"items": []}, {"items": [{"spec": spec}]}]
                with self.assertRaisesRegex(RuntimeError, "未绑定"):
                    nfs.class_exists(OPT)
            kube.assert_not_called()
            get.side_effect = [{"items": []}, {"items": [{"spec": {"storageClassName": ""}}]}]
            self.assertFalse(nfs.class_exists(OPT))
            kube.assert_called_once_with("create", "--dry-run=server", "-f", "-", input=json.dumps(cls))

    def test_preflight_refuses_foreign_exports_or_listener(self):
        with (
            patch.object(disk, "contents", return_value=" /other 10.0.0.1(rw)\n"),
            patch.object(nfs, "config") as config,
            patch.object(nfs, "run") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "已有其他共享"):
                nfs.check_config(OPT, "")
            config.assert_not_called()
            run.assert_not_called()
        with (
            patch.object(disk, "contents", return_value=None),
            patch.object(nfs, "config", return_value={}),
            patch.object(sp, "run", return_value=sp.CompletedProcess([], 3, "inactive")),
            patch.object(nfs, "read", return_value="tcp LISTEN 0 64 0.0.0.0:2049 0.0.0.0:*"),
        ):
            with self.assertRaisesRegex(RuntimeError, "2049"):
                nfs.check_config(OPT, "")

    def test_existing_class_and_service_no_restart(self):
        with (
            patch.object(nfs, "check_config", return_value=True),
            patch.object(nfs.rpc, "prepare") as prepare,
            patch.object(nfs.rpc, "finish") as finish,
            patch.object(nfs, "run") as run,
            patch.object(disk, "mount") as mount,
            patch.object(disk, "write_config") as write,
        ):
            self.assertEqual(nfs.configure_server(OPT, USED, "c1"), UUID)
        prepare.assert_called_once_with()
        finish.assert_called_once_with(OPT.server)
        run.assert_not_called()
        mount.assert_not_called()
        write.assert_not_called()

    def test_new_server_writes_only_reviewed_files(self):
        conf = "[nfsd]\n# host=\n\n# vers3=y\nrdma=y\nrdma-port=20049\n[statd]\nrdma=y\n"
        with (
            patch.object(nfs, "local_system", return_value="rocky 9.0"),
            patch.object(nfs, "check_config", return_value=False),
            patch.object(nfs.rpc, "prepare") as prepare,
            patch.object(nfs.rpc, "finish") as finish,
            patch.object(nfs, "run") as run,
            patch.object(disk, "mount", return_value=UUID),
            patch.object(nfs, "check_server") as verify,
            patch.object(disk, "contents", side_effect=lambda p: conf if p == nfs.CONF else None),
            patch.object(
                nfs, "read", side_effect=["test.mount", f"local {MASTER} dev lo src {MASTER}", MASTER, "n"]
            ),
            patch.object(disk, "write_config") as write,
        ):
            self.assertEqual(nfs.configure_server(OPT, BLANK, "c1"), UUID)
        prepare.assert_called_once_with()
        finish.assert_called_once_with(OPT.server)
        self.assertEqual(write.call_args_list[0].args[2], conf.replace("rdma=y", "#rdma=y", 1))
        self.assertEqual(
            {x.args[0] for x in write.call_args_list},
            {nfs.CONF, nfs.UNIT, nfs.MOUNTD, nfs.EXPORT, nfs.OVERRIDE},
        )
        self.assertIn(call("systemctl", "enable", "--now", "nfs-server"), run.call_args_list)
        verify.assert_called_once_with(OPT)

    def test_restart_only_if_opted_in_missing_pipe_and_idle(self):
        opts = replace(OPT, confirm=None, restart_if_idle=True)
        self.mock(patch.object(nfs, "check_config", return_value=True))
        self.mock(patch.object(nfs.rpc, "prepare"))
        self.mock(patch.object(nfs.rpc, "finish"))
        self.mock(patch.object(nfs.rpc, "pending", return_value=[]))
        idle = self.mock(patch.object(nfs, "check_idle"))
        run = self.mock(patch.object(nfs, "run"))
        pipe = self.mock(patch.object(nfs.rpc, "CLD", self.root / "cld"))
        nfs.configure_server(OPT, USED, "c1")
        idle.assert_not_called()
        os.mkfifo(pipe)
        nfs.configure_server(opts, USED, "c1")
        idle.assert_not_called()
        pipe.unlink()
        idle.side_effect = RuntimeError("busy")
        with self.assertRaisesRegex(RuntimeError, "busy"):
            nfs.configure_server(opts, USED, "c1")
        run.assert_not_called()
        idle.side_effect = None
        nfs.configure_server(opts, USED, "c1")
        idle.assert_called_with(opts, USED, "c1")
        run.assert_called_once_with("systemctl", "try-restart", "nfs-server.service", timeout=120)

    def test_idle_requires_same_cluster_disk_class_and_empty_share(self):
        o = replace(OPT, path=self.root, confirm=None, restart_if_idle=True)
        guard = self.mock(patch.object(cluster, "guard", return_value=("c1", {MASTER: {}})))
        inspect = self.mock(patch.object(disk, "inspect", return_value=(USED, MOUNT)))
        self.mock(patch.object(nfs, "check_config", return_value=True))
        found = self.mock(patch.object(nfs, "class_exists", return_value=True))
        get = self.mock(patch.object(cluster, "get", return_value={"items": []}))
        clients = self.mock(patch.object(nfs.rpc, "require_idle"))
        with self.assertRaisesRegex(RuntimeError, "集群"):
            nfs.check_idle(o, USED, "changed")
        guard.return_value = ("c1", {MASTER: {}, SECOND: {}})
        with self.assertRaisesRegex(RuntimeError, "节点"):
            nfs.check_idle(o, USED, "c1")
        guard.return_value = ("c1", {MASTER: {}})
        inspect.return_value = (BLANK, MOUNT)
        with self.assertRaisesRegex(RuntimeError, "磁盘"):
            nfs.check_idle(o, USED, "c1")
        inspect.return_value = (USED, MOUNT)
        found.return_value = False
        with self.assertRaisesRegex(RuntimeError, "StorageClass"):
            nfs.check_idle(o, USED, "c1")
        found.return_value = True
        for kind in ("pv", "pvc"):
            get.side_effect = lambda k, *a: {"items": [{}] if k == kind else []}
            with self.assertRaisesRegex(RuntimeError, "PV"):
                nfs.check_idle(o, USED, "c1")
        get.side_effect = None
        (self.root / "data").touch()
        with self.assertRaisesRegex(RuntimeError, "非空"):
            nfs.check_idle(o, USED, "c1")
        clients.assert_not_called()
        (self.root / "data").unlink()
        nfs.check_idle(o, USED, "c1")
        clients.assert_called_once()

    def setup_flow(self):
        nodes = {MASTER: dict(ready=True, role="master", name="controller")}
        self.system = self.mock(patch.object(nfs, "local_system", return_value="rocky 9.0"))
        self.guard = self.mock(patch.object(cluster, "guard", return_value=("c1", nodes)))
        self.mock(patch.object(cluster, "components", return_value=True))
        self.mock(patch.object(host, "STATE", self.root))
        self.mock(patch.object(cluster.reset, "JOURNAL", self.root / "unset"))
        self.mock(patch.object(nfs.fcntl, "flock"))
        self.mock(patch.object(nfs, "open", side_effect=lambda *args: io.StringIO()))
        self.exists = self.mock(patch.object(nfs, "class_exists", return_value=True))
        self.pre = self.mock(patch.object(nfs, "preflight", return_value=USED))
        self.configure = self.mock(patch.object(nfs, "configure_server", return_value=UUID))
        self.rpc_check = self.mock(patch.object(nfs.rpc, "verify"))
        self.io = self.mock(patch.object(storage_check, "test"))
        self.create = self.mock(patch.object(cluster, "kube"))

    def test_preview_and_repeat_leave_existing_resources_intact(self):
        self.setup_flow()
        nfs.setup(OPT, preview=True)
        self.configure.assert_not_called()
        self.rpc_check.assert_not_called()
        nfs.setup(OPT)
        self.io.assert_not_called()
        self.create.assert_not_called()
        nfs.setup(OPT, verify_rw=True)
        self.assertEqual(self.io.call_args.kwargs, {"permanent": OPT.name})

    def test_restart_preview_guards_and_busy_refusal_before_start(self):
        self.setup_flow()
        o = replace(OPT, confirm=None, restart_if_idle=True)
        self.mock(patch.object(nfs.rpc, "missing_pipe", return_value=True))
        idle = self.mock(patch.object(nfs, "check_idle"))
        nfs.setup(o, preview=True)
        idle.assert_called_once_with(o, USED, "c1")
        idle.side_effect = RuntimeError("busy")
        with self.assertRaisesRegex(RuntimeError, "busy"):
            nfs.setup(o, verify_rw=True)
        self.exists.return_value = False
        with self.assertRaisesRegex(RuntimeError, "已有的匹配存储类"):
            nfs.setup(o)
        self.configure.assert_not_called()
        self.create.assert_not_called()
        self.io.assert_not_called()

    def test_failed_final_rpc_probe_must_fail_storage_stage(self):
        self.setup_flow()
        self.rpc_check.side_effect = RuntimeError("lost pipe")
        with self.assertRaisesRegex(RuntimeError, "lost pipe"):
            nfs.setup(OPT, verify_rw=True)
        self.io.assert_called_once()

    def test_restart_skipped_if_pipe_returns_during_idle_check(self):
        o = replace(OPT, confirm=None, restart_if_idle=True)
        self.mock(patch.object(nfs, "check_config", return_value=True))
        self.mock(patch.object(nfs.rpc, "prepare"))
        self.mock(patch.object(nfs.rpc, "pending", return_value=[]))
        self.mock(patch.object(nfs.rpc, "missing_pipe", side_effect=[True, False]))
        self.mock(patch.object(nfs, "check_idle"))
        finish = self.mock(patch.object(nfs.rpc, "finish"))
        run = self.mock(patch.object(nfs, "run"))
        nfs.configure_server(o, USED, "c1")
        finish.assert_called_once_with(MASTER)
        run.assert_not_called()

    def test_new_class_runs_real_path_but_never_owns_existing_storage(self):
        self.setup_flow()
        self.exists.side_effect = [False, False, True]
        details = nfs.setup(OPT, cluster_uid="c1", expected=USED)
        self.create.assert_called_once_with("create", "-f", "-", input=json.dumps(nfs.storage_class(OPT)))
        self.io.assert_called_once()
        self.assertEqual(details["NFS 磁盘 UUID"], UUID)
        self.assertIn("nfsdcld", details["NFS 辅助服务"])
        self.rpc_check.assert_called_once_with(MASTER)
        self.assertIn("重挂", details["存储"])

    def test_ubuntu_checks_disk_before_and_after_offline_packages(self):
        self.setup_flow()
        self.system.return_value = "ubuntu 22.04"
        packages = self.mock(patch.object(nfs.ubuntu_nfs, "provision", return_value=True))
        base = self.root / "sealos-k8s-offline"
        nfs.setup(OPT, preview=True, base=base)
        packages.assert_called_once_with(self.root, preview=True)
        self.pre.assert_called_once_with(OPT, preview=True, fresh=True)
        self.configure.assert_not_called()
        self.pre.reset_mock()
        self.pre.side_effect = [USED, BLANK]
        with self.assertRaisesRegex(RuntimeError, "数据盘身份变化"):
            nfs.setup(OPT, expected=USED, base=base)
        self.assertEqual(self.pre.call_args_list, [call(OPT, preview=False, fresh=True), call(OPT, preview=False)])
        packages.assert_called_with(self.root, preview=False)
        self.configure.assert_not_called()

    def test_ubuntu_failed_transaction_does_not_mount_or_create_storage(self):
        self.setup_flow()
        self.system.return_value = "ubuntu 22.04"
        with patch.object(nfs.ubuntu_nfs, "provision", side_effect=RuntimeError("apt failed")) as packages:
            with self.assertRaisesRegex(RuntimeError, "数据盘"):
                nfs.setup(OPT, expected=BLANK)
            packages.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "apt failed"):
                nfs.setup(OPT)
        self.configure.assert_not_called()
        self.create.assert_not_called()
        self.io.assert_not_called()

    def test_external_does_not_configure_server_or_probe_disk(self):
        self.setup_flow()
        self.pre.return_value = None
        self.exists.side_effect = [False, False, True]
        nfs.setup(self.foreign)
        self.system.assert_not_called()
        self.configure.assert_not_called()
        self.rpc_check.assert_not_called()
        self.io.assert_not_called()
        self.assertNotIn("mountPermissions", self.create.call_args.kwargs["input"])

    def test_mismatch_before_any_mutations(self):
        self.setup_flow()
        with self.assertRaisesRegex(RuntimeError, "UID"):
            nfs.setup(OPT, cluster_uid="other")
        with self.assertRaisesRegex(RuntimeError, "数据盘"):
            nfs.setup(OPT, expected=BLANK)
        (self.root / "bootstrap.pending.json").touch()
        with self.assertRaisesRegex(RuntimeError, "未完成"):
            nfs.setup(OPT)
        self.configure.assert_not_called()
        self.io.assert_not_called()
        self.create.assert_not_called()

    def test_only_the_exact_test_archive_can_be_removed(self):
        name = "archived-pvc-" + UUID
        folder = self.root / name
        folder.mkdir()
        with patch.object(Path, "is_mount", return_value=True):
            (folder / "test").write_text("wrong\n")
            with self.assertRaisesRegex(RuntimeError, "标记"):
                storage_check.check_marker(self.root, name, "proof", cleanup=True)
            (folder / "test").write_text("proof\n")
            (folder / "user").touch()
            with self.assertRaisesRegex(RuntimeError, "意外"):
                storage_check.check_marker(self.root, name, "proof", cleanup=True)
            self.assertTrue((folder / "test").is_file())
            (folder / "user").unlink()
            storage_check.check_marker(self.root, name, "proof", cleanup=True)
            self.assertFalse(folder.exists())
            for bad in ["../backup", "archived-pvc-myapp", "archived-pvc-123/new"]:
                with self.assertRaises(RuntimeError):
                    storage_check.check_marker(self.root, bad, "proof", cleanup=True)
