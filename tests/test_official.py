"""Vendor media tests run without root, network, Linux executables or a live cluster."""
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import acceptance
import cluster
import fresh
import linux_packages as linux
import official
import offline as host
import roundtrip as rt

REF = "registry.cn-shanghai.aliyuncs.com/labring/kubernetes:v1.34.1"
ARGS = ["--master-ip", "192.168.7.10", "--worker-ip", "192.168.7.20",
        "--bootstrap-key", "/root/initial", "--host-fingerprint", "SHA256:" + "Z" * 43]


def archive(path, files, mode="w:"):
    with tarfile.open(path, mode) as tar:
        for name, data in files:
            info = tarfile.TarInfo(name)
            info.mode, info.size = 0o755, len(data)
            tar.addfile(info, io.BytesIO(data))


def oci(path, ref=REF, version="v1.34.1", arch="amd64", kind="rootfs", corrupt=False):
    files = []
    def blob(content):
        data = json.dumps(content).encode()
        sha = hashlib.sha256(data).hexdigest()
        files.append(("blobs/sha256/" + sha, data))
        return {"size": len(data), "digest": "sha256:" + sha}
    layer = blob("sample layer")
    if corrupt:
        files[0] = (files[0][0], b"X" * layer["size"])
    config = blob({"os": "linux", "architecture": arch, "config": {
        "Labels": {"version": version, "sealos.io.type": kind, "sealos.io.version": "v1beta1"},
        "Env": ["SEALOS_SYS_CRI_ENDPOINT=/var/run/containerd/containerd.sock",
                "registryDomain=sealos.hub", "registryPort=5000"]}})
    manifest = blob({"schemaVersion": 2, "config": config, "layers": [layer]})
    manifest["annotations"] = {"org.opencontainers.image.ref.name": ref}
    files.append(("index.json", json.dumps({"schemaVersion": 2, "manifests": [manifest]}).encode()))
    files.append(("oci-layout", b'{"imageLayoutVersion": "1.0.0"}'))
    archive(path, files)


def example_pins(kit):
    """Small payloads with real ar / rpm signatures. Target package managers check the full format."""
    deb = b"!<arch>\ndebian-binary   " + b" " * 42 + b"\x60\n2.0\n"
    rpm = b"\xed\xab\xee\xdb" + bytes(84)
    pins = {}

    def add(name, data):
        path = kit / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        pins[name] = host.digest(path)

    add(linux.NFS, deb + b"nfs")
    add("tools/k9s_Linux_amd64.tar.gz", b"tools")
    add(official.BASE + "/" + official.INSTALLER, host.resource(official.INSTALLER).encode())
    for kind, (folder, identity) in linux.PROFILES.items():
        add(folder + "/HOST-OS.txt", identity.encode())
        name, data = ("x_1_amd64.deb", deb) if kind == "deb" else ("x-1.noarch.rpm", rpm)
        add(folder + "/packages/" + name, data)
        sums = "".join(pins[folder + "/" + n] + "  " + n + "\n" for n in ["HOST-OS.txt", "packages/" + name])
        add(folder + "/SHA256SUMS", sums.encode())
    return pins


class LinuxPackages(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        kit = self.root / "source"
        self.pins = example_pins(kit)
        self.folder = self.root / linux.DIRECTORY
        linux.export(kit, self.folder, self.pins)

    def test_real_lock_partition_is_complete_and_disjoint(self):
        pins = official.addons()
        paths = linux.layout(pins)
        self.assertEqual(sum(n.startswith("rpm/") for n in paths), 17)
        self.assertEqual(sum(n.startswith("deb/") for n in paths), 7)
        self.assertEqual(paths["deb/nfs-check/" + host.NFS_DEB], linux.NFS)
        components = official.component_pins()
        self.assertEqual(len(components), 15)
        self.assertFalse(set(paths.values()) & set(components))
        helper = official.BASE + "/" + official.INSTALLER
        self.assertEqual(pins[helper], host.digest(ROOT / "scripts" / official.INSTALLER))
        metadata = {d + "/" + n for d, _ in linux.PROFILES.values() for n in ("HOST-OS.txt", "SHA256SUMS")}
        self.assertEqual(set(pins), set(paths.values()) | set(components) | {helper} | metadata)

    def test_compressed_packages_reject_wrong_digest_and_contamination(self):
        path = self.root / linux.ARCHIVE
        for extra in ("../x", "linux-packages/rpm/extra.rpm", "linux-packages/deb/extra.deb",
                      "linux-packages/SHA256SUMS"):
            entries = [("linux-packages/" + str(p.relative_to(self.folder)), p.read_bytes())
                       for p in self.folder.rglob("*") if p.is_file()]
            archive(path, entries + [(extra, b"x")], "w:gz")
            with self.assertRaisesRegex(RuntimeError, "SHA256"):
                official.check_packages(path, "0" * 64)
            with patch.object(official, "addons", return_value=self.pins), \
                    self.assertRaisesRegex(RuntimeError, "多余"):
                official.stage_packages(path, self.root / "kit", host.digest(path))
        self.assertFalse((self.root / "x").exists())

    def test_compressed_components_require_digest_and_exact_members(self):
        path = self.root / official.COMPONENTS
        files = [("sealos-kit/tools/k9s_Linux_amd64.tar.gz", b"tools")]
        archive(path, files, "w:gz")
        with self.assertRaisesRegex(RuntimeError, "sha256"):
            official.extract_addons(path, self.root / "kit", strict=True)
        with self.assertRaisesRegex(RuntimeError, "SHA256"):
            official.extract_addons(path, self.root / "kit", strict=True, explicit="1" * 64)
        with self.assertRaisesRegex(RuntimeError, "归档内文件 SHA256"):
            official.extract_addons(path, self.root / "kit", strict=True, explicit=host.digest(path))
        archive(path, [], "w:gz")
        with self.assertRaisesRegex(RuntimeError, "缺少必要"):
            official.extract_addons(path, self.root / "empty", strict=True, explicit=host.digest(path))

    def test_missing_or_misplaced_package_and_links(self):
        rpm = self.folder / "rpm/x-1.noarch.rpm"
        misplaced = self.folder / "deb" / rpm.name
        rpm.rename(misplaced)
        with self.assertRaisesRegex(RuntimeError, "放错目录"):
            linux.inspect(self.folder, self.pins)
        misplaced.unlink()
        with self.assertRaisesRegex(RuntimeError, "缺少.*noarch.rpm"):
            linux.inspect(self.folder, self.pins)
        rpm.symlink_to(self.folder / "SHA256SUMS")
        with self.assertRaisesRegex(RuntimeError, "链接"):
            linux.inspect(self.folder, self.pins)
        with self.assertRaisesRegex(RuntimeError, "--packages-dir"):
            linux.inspect(self.root / "missing", self.pins)

    def test_wrong_format_pin_and_modified_manifest_rejected(self):
        deb, rpm = self.folder / "deb/x_1_amd64.deb", self.folder / "rpm/x-1.noarch.rpm"
        deb_data, rpm_data = deb.read_bytes(), rpm.read_bytes()
        for path, wrong, message in ((rpm, deb_data, "RPM 格式"), (deb, rpm_data, "DEB 格式"),
                                     (deb, deb_data + b"corrupt", "SHA256")):
            original = path.read_bytes()
            path.write_bytes(wrong)
            with self.assertRaisesRegex(RuntimeError, message):
                linux.stage(self.folder, self.root / message, self.pins)
            path.write_bytes(original)
        (self.folder / "SHA256SUMS").write_text("untrusted")
        with self.assertRaisesRegex(RuntimeError, "SHA256SUMS"):
            linux.inspect(self.folder, self.pins)

    def test_deb_plan_reports_only_pending_packages_without_downloading(self):
        with patch.object(host, "read", return_value="Inst socat (1.7.4 local)\nConf socat (1.7.4 local)") as read, \
                patch("builtins.print") as display:
            host.deb_preview([Path("socat.deb"), Path("rpcbind.deb")])
        self.assertIn("-s", read.call_args.args)
        self.assertIn("--no-download", read.call_args.args)
        display.assert_called_with("离线依赖待处理 DEB", "socat", flush=True)


class Official(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.media = self.root / "incoming"
        self.media.mkdir()
        self.cli = self.media / "sealos_5.2.3_linux_amd64.tar.gz"
        self.image = self.media / "sub/kubernetes.tar"
        self.image.parent.mkdir()
        self.addons = self.media / official.ADDONS
        archive(self.cli, [("sealos", b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00" + bytes(48))], "w:gz")
        oci(self.image)
        archive(self.addons, [("sealos-kit/k8s.py", b"never trust an external entry")])
        self.flags = ARGS + ["--offline-dir", str(self.media)]
        self.a = fresh.arguments(self.flags + ["--sealos-sha256", host.digest(self.cli),
                                               "--k8s-sha256", host.digest(self.image)])
        self.job = fresh.Fresh(self.a, rt.Report(self.root, self.a, fresh.STAGES))

    def separate_args(self, *extra):
        return fresh.arguments(ARGS + ["--sealos-tar", str(self.cli), "--k8s-tar", str(self.image),
            "--addons-tar", str(self.media / official.COMPONENTS), "--sealos-sha256", host.digest(self.cli),
            "--k8s-sha256", host.digest(self.image), *extra])

    def test_separate_inputs_are_complete_and_exclusive(self):
        for flags in (["--sealos-tar", "cli"], ["--k8s-tar", "image", "--addons-tar", "addons"],
                      ["--packages-dir", "/deps", "--check-only"],
                      ["--archive", official.COMPONENTS, "--sha256", "0"*64],
                      ["--archive", self.image.name, "--sha256", "0"*64]):
            with self.subTest(flags=flags), self.assertRaises(RuntimeError):
                fresh.arguments(ARGS + flags)
        for flags in (["--offline-dir", "/other"], ["--version", "v1.7.0"], ["--archive", "old.tar"],
                      ["--source-on-worker"], ["--sha256", "1"*64], ["--addons-sha256", "bad"],
                      ["--addons-tar", str(self.image)]):
            with self.subTest(flags=flags), self.assertRaises(RuntimeError):
                self.separate_args(*flags)

    def test_explicit_paths_skip_scan_and_take_package_override(self):
        a = self.separate_args("--packages-dir", str(self.root / "linux"))
        (self.media / "another.tar").touch()
        with patch.object(official, "scan", side_effect=AssertionError("unexpected directory scan")):
            selection, companion = official.stage_inputs(a, self.job.kit)
        self.assertEqual(selection["ref"], REF)
        self.assertEqual(companion, a.archives[2])
        self.assertEqual(official.package_source(a, companion), self.root / "linux")

    def test_scan_separates_known_archives_and_finds_linux_at_root(self):
        folder = self.media / "sub"
        component = folder / official.COMPONENTS
        for name in (official.OVERLAY, official.FULL, official.COMPONENTS):
            (folder / name).touch()
        self.assertEqual(official.scan(self.media), (self.cli, self.image, component))
        self.assertEqual(official.package_source(self.a, component), self.media / linux.ARCHIVE)
        (self.media / linux.ARCHIVE).touch()
        (self.media / linux.DIRECTORY).mkdir()
        with self.assertRaisesRegex(RuntimeError, "多份系统依赖"):
            official.package_source(self.a, component)
        (self.media / official.COMPONENTS).touch()
        with self.assertRaisesRegex(RuntimeError, "2 个候选.*--addons-tar"):
            official.scan(self.media)

    def test_wrong_roles_rejected_before_ssh_or_guard(self):
        a = self.separate_args()
        a.archives = self.cli, self.addons, self.image
        job = fresh.Fresh(a, rt.Report(self.root, a, fresh.STAGES))
        with patch.object(job, "connect") as connect, patch.object(job, "guard") as guard, \
                self.assertRaisesRegex(RuntimeError, "--k8s-tar"):
            job.begin()
        connect.assert_not_called()
        guard.assert_not_called()

    def test_duplicate_inodes_symlink_and_legacy_addons_rejected(self):
        component = self.media / official.COMPONENTS
        os.link(self.image, component)
        with self.assertRaisesRegex(RuntimeError, "同一文件"):
            official.check_roles(self.cli, self.image, component)
        component.unlink()
        component.symlink_to(self.addons)
        with self.assertRaisesRegex(RuntimeError, "链接"):
            official.check_roles(self.cli, self.image, component)
        with self.assertRaisesRegex(RuntimeError, "--addons-tar"):
            official.check_roles(self.cli, self.image, self.addons)

    def test_mixed_payloads_fail_even_if_renamed(self):
        with tarfile.open(self.image, "a") as tar:
            tar.addfile(tarfile.TarInfo("sealos"))
        with self.assertRaisesRegex(RuntimeError, "--k8s-tar"):
            official.image_archive(self.image)
        archive(self.cli, [("sealos", b"binary"), ("kubernetes.tar", b"oci")], "w:gz")
        with self.assertRaisesRegex(RuntimeError, "--sealos-tar"):
            official.cli_archive(self.cli)
        with patch.object(official, "component_pins", return_value={"part": "0"*64}):
            for extra in ("pkg.deb", "pkg.rpm", "sealos", "kubernetes.tar"):
                archive(self.addons, [("sealos-kit/part", b"part"), ("sealos-kit/"+extra, b"extra")])
                with self.assertRaisesRegex(RuntimeError, "--addons-tar"):
                    official.extract_addons(self.addons, self.job.kit, strict=True)

    def test_addons_digest_rejected_before_extraction(self):
        with self.assertRaisesRegex(RuntimeError, "SHA256"):
            official.extract_addons(self.addons, self.job.kit, strict=True, explicit="0"*64)
        self.assertFalse(self.job.kit.exists())

    def test_builder_and_singlefile_roundtrip_separate_media(self):
        spec = importlib.util.spec_from_file_location("build_kit", ROOT / "scripts/build-kit.py")
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        kit, delivery = self.root / "build/sealos-kit", self.root / "delivery"
        data = example_pins(kit)
        base = kit / official.BASE
        cli_name = "offline-bundle/bin/" + self.cli.name
        (base / cli_name).parent.mkdir(parents=True)
        (base / cli_name).write_bytes(self.cli.read_bytes())
        (base / "SHA256SUMS").write_text(host.digest(self.cli) + "  " + cli_name + "\n")
        image = base / "offline-bundle/images/kubernetes-v1.34.1.tar"
        image.parent.mkdir()
        image.write_bytes(self.image.read_bytes())
        (kit / "k8s.py").write_bytes((ROOT / "k8s.py").read_bytes())
        with patch.object(official, "addons", return_value=data), patch.object(host, "ENTRY", ROOT / "k8s.py"):
            builder.export_media(kit, delivery)
            cli, cluster_image, component = official.scan(delivery)
            self.assertEqual({p.name for p in delivery.iterdir() if p.is_file() and not p.name.endswith(".sha256")},
                             {"k8s.py", self.cli.name, image.name, official.COMPONENTS, linux.ARCHIVE})
            deps = delivery / linux.ARCHIVE
            with tarfile.open(deps, "r:gz") as tar:
                self.assertEqual(set(tar.getnames()),
                                 {"linux-packages/" + n for n in [*linux.layout(data), "SHA256SUMS"]})
            for path in (cli, cluster_image, component, delivery / "k8s.py", deps):
                self.assertEqual(official.checksum(path, host.digest(path)), host.digest(path))
            with tarfile.open(component, "r:gz") as tar:
                self.assertEqual(tar.getnames(), ["sealos-kit/tools/k9s_Linux_amd64.tar.gz"])
            a = fresh.arguments(ARGS + ["--sealos-tar", str(cli), "--k8s-tar", str(cluster_image),
                "--addons-tar", str(component), "--sealos-sha256", host.digest(cli),
                "--k8s-sha256", host.digest(cluster_image), "--addons-sha256", host.digest(component),
                "--packages-tar", str(deps), "--packages-sha256", host.digest(deps)])
            official.check_roles(*a.archives)
            self.assertEqual(official.package_source(a, component), deps)
            auto = fresh.arguments(ARGS + ["--offline-dir", str(delivery)])
            self.assertEqual(official.package_source(auto, component), deps)
            settings, source = official.stage_inputs(a, self.job.kit)
            files = official.stage_kit(self.job.kit, settings, source, explicit=a.addons_sha256,
                                       packages_dir=official.package_source(a, source), packages_sha256=a.packages_sha256)
            for name, sha in data.items():
                self.assertEqual(files[name], sha)
            for kind, (folder, identity) in linux.PROFILES.items():
                root, names = fresh.profiles.select(self.job.kit, identity)
                self.assertEqual(root / "host-packages", self.job.kit / folder)
                self.assertEqual([n for n in names if n.endswith("." + kind)],
                                 ["host-packages/packages/" + ("x_1_amd64.deb" if kind == "deb" else "x-1.noarch.rpm")])
                self.assertNotIn(linux.NFS, names)

    def test_nested_unversioned_image_real_tag_and_selected_cli(self):
        result = self.job.archive()
        self.assertEqual(result["集群镜像"], REF)
        self.assertEqual(self.job.selection["cli"], "5.2.3")
        self.assertTrue(self.image.is_file())
        self.assertTrue(self.a.isolate)
        self.assertTrue(self.job.local_media)
        self.assertEqual(self.job.companion, self.addons)
        self.assertTrue((self.job.kit / official.BASE / "offline-bundle/images/kubernetes-v1.34.1.tar").is_file())

    def test_supported_versions_and_rejections(self):
        for version in ("1.32.0", "1.33.6", "1.34.10", "1.35.1"):
            self.assertEqual(official.compatibility("5.1.0", REF.replace("1.34.1", version)), "v" + version)
        for version in ("1.31.9", "1.36.0", "2.0.0", "latest", "1.34.1-rc.1"):
            with self.assertRaisesRegex(RuntimeError, "请"):
                official.compatibility("5.2.0", REF.replace("1.34.1", version))
        for cli in ("5.0.99", "6.0.0", "5.1.1-beta.1"):
            with self.assertRaisesRegex(RuntimeError, "Sealos"):
                official.compatibility(cli, REF)

    def test_forged_or_incompatible_image(self):
        for case in ({"version": "v1.34.10"}, {"arch": "arm64"}, {"kind": "app"},
                     {"ref": REF.replace("kubernetes", "kubernetes-docker")}, {"corrupt": True}):
            oci(self.image, **case)
            with self.subTest(case=case), self.assertRaisesRegex(RuntimeError, "请"):
                official.image_archive(self.image)

    def test_filename_tag_mismatch(self):
        self.image.rename(self.media / "kubernetes-v1.35.1.tar")
        with self.assertRaisesRegex(RuntimeError, "文件名与镜像版本"):
            self.job.archive()

    def test_ambiguous_sources(self):
        for filename in ("sealos_5.1.0_linux_amd64.tar.gz", "second.tar", official.FULL):
            other = self.media / filename
            other.touch()
            with self.assertRaisesRegex(RuntimeError, "2 个候选"):
                official.scan(self.media)
            other.unlink()
        self.addons.unlink()
        with self.assertRaisesRegex(RuntimeError, official.ADDONS):
            self.job.archive()

    def test_ignore_old_binaries_in_extracted_companion(self):
        self.addons.unlink()
        folder = self.media / "sealos-kit"
        folder.mkdir()
        (folder / self.cli.name).touch()
        (folder / self.image.name).touch()
        self.assertEqual(official.scan(self.media), (self.cli, self.image, folder))
        with patch.object(official, "addons", return_value={"fixture": hashlib.sha256(b"x").hexdigest()}):
            (folder / "fixture").write_bytes(b"x")
            official.extract_addons(folder, self.job.kit)
            self.assertEqual([p.name for p in self.job.kit.iterdir()], ["fixture"])

    def test_cgroup_v2_check_is_version_specific_and_checks_both_hosts(self):
        with patch.object(fresh, "read", return_value="cgroup2fs") as master, \
                patch.object(self.job, "remote", return_value="tmpfs") as worker:
            self.job.target_hosts("v1.34.1")
            master.assert_not_called()
            with self.assertRaisesRegex(RuntimeError, "Worker.*请启用统一 cgroup"):
                self.job.target_hosts("v1.35.0")
            master.return_value = "tmpfs"
            with self.assertRaisesRegex(RuntimeError, "Master"):
                self.job.target_hosts("v1.35.0")
            worker.return_value = master.return_value = "cgroup2fs"
            self.job.target_hosts("v1.35.0")

    def test_chart_preflight_uses_target_and_stops_on_error(self):
        charts = self.root / "charts"
        charts.mkdir()
        for name in cluster.RELEASES:
            (charts / (name + "-1.0.0.tgz")).touch()
        with patch.object(official.sp, "run") as render:
            official.render_charts("helm", self.root, "v1.34.1")
            self.assertEqual(render.call_count, 4)
            for call in render.call_args_list:
                args = call.args[0]
                self.assertEqual(args[args.index("--kube-version")+1], "v1.34.1")
                self.assertEqual(call.kwargs["stdin"], sp.DEVNULL)
            render.side_effect = sp.CalledProcessError(1, "helm")
            with self.assertRaisesRegex(RuntimeError, "cilium.*请核对"):
                official.render_charts("helm", self.root, "v1.34.1")

    def test_unsafe_archive_members(self):
        for names in [("../escape",), ("/absolute",), ("sealos", "sealos")]:
            archive(self.cli, [(n, b"abc") for n in names], "w:gz")
            with self.assertRaisesRegex(RuntimeError, "危险路径"):
                official.cli_archive(self.cli)
        archive(self.cli, [("sealos", bytes(90))], "w:gz")
        with self.assertRaisesRegex(RuntimeError, "架构"):
            official.cli_archive(self.cli)
        (self.media / "link").symlink_to(self.cli)
        with self.assertRaisesRegex(RuntimeError, "链接"):
            official.scan(self.media)

    def test_checksums_required_and_sidecar_must_match(self):
        with self.assertRaisesRegex(RuntimeError, "sha256"):
            official.checksum(self.cli)
        digest = host.digest(self.cli)
        side = Path(str(self.cli) + ".sha256")
        side.write_text(digest + "  " + self.cli.name + "\n")
        self.assertEqual(official.checksum(self.cli, digest), digest)
        with self.assertRaisesRegex(RuntimeError, "校验"):
            official.checksum(self.cli, "1" * 64)
        side.write_text(digest + "  other\n")
        with self.assertRaisesRegex(RuntimeError, "文件名"):
            official.checksum(self.cli, digest)
        side.unlink()
        self.a.k8s_sha256 = "0" * 64
        with patch.object(official, "image_archive") as read, self.assertRaisesRegex(RuntimeError, "SHA256"):
            self.job.archive()
        read.assert_not_called()

    def test_component_allowlist_and_tamper_detection(self):
        self.job.archive()
        with self.assertRaisesRegex(RuntimeError, "请补齐"):
            self.job.integrity()
        self.assertFalse((self.job.kit / "k8s.py").exists())
        name = "tools/test.bin"
        with patch.object(official, "addons", return_value={name: hashlib.sha256(b"known").hexdigest()}):
            archive(self.addons, [("sealos-kit/" + name, b"unknown")])
            with self.assertRaisesRegex(RuntimeError, "组件 SHA256"):
                official.extract_addons(self.addons, self.job.kit)

    def test_dynamic_profile_pins_checker_and_only_changes_two_inputs(self):
        self.job.archive()
        data = b"fixed"
        pins = {official.BASE + "/install-host-packages-offline.sh": hashlib.sha256(data).hexdigest()}
        archive(self.addons, [("sealos-kit/" + next(iter(pins)), data), ("sealos-kit/k8s.py", b"forged"),
                              ("sealos-kit/sealos-k8s-offline/check-single-node-host.sh", b"forged")])
        kit = self.job.kit
        with patch.object(official, "addons", return_value=pins), patch.object(host, "ENTRY", ROOT / "k8s.py"):
            files = official.stage_kit(kit, self.job.selection, self.addons)
            base = kit / official.BASE
            self.assertEqual(files["k8s.py"], host.digest(host.ENTRY))
            self.assertEqual(files[official.BASE + "/" + official.CHECKER], host.digest(ROOT/"scripts"/official.CHECKER))
            self.assertEqual(host.sealos_version(base), "5.2.3")
            self.assertEqual(cluster.kubernetes_image(base), REF)
            record = "\n  hosts:\n  - ips:\n    - 192.168.7.10:22\n    roles:\n    - master\n  image:\n  - " + REF + "\n  phase: ClusterSuccess"
            self.assertEqual(cluster.cluster_hosts(record, base), {"192.168.7.10": "master"})
            with self.assertRaises(RuntimeError):
                cluster.cluster_hosts(record.replace(REF, REF+"0"), base)
            target = base / "SHA256SUMS"
            target.write_text(target.read_text().replace(next(iter(pins.values())), "0"*64))
            with self.assertRaisesRegex(RuntimeError, "工作清单"):
                host.verify_files(base)

    def test_failed_preflight_stops_before_mutations(self):
        with patch.object(self.job, "begin"), patch.object(self.job, "preflight"), \
                patch.object(self.job, "hosts"), patch.object(self.job, "dependencies") as deps, \
                patch.object(self.job, "install") as install, patch.object(self.job, "cleanup"), \
                patch.object(self.job, "fetch") as fetch, self.assertRaisesRegex(RuntimeError, "请补齐"):
            self.job.run()
        for action in (deps, install, fetch):
            action.assert_not_called()
        report = (self.root / "report.md").read_text()
        self.assertIn("请补齐", report)
        self.assertIn("未执行", report)

    def test_check_only_has_media_stages_and_rejects_download_options(self):
        with patch.object(rt, "launch") as launch, patch.object(sys, "argv", ["k8s.py"] + self.flags + ["--check-only"]):
            fresh.main()
            self.assertEqual(launch.call_args.args[2], fresh.STAGES[:5] + ["cleanup"])
            self.assertFalse(launch.call_args.args[0].isolate)
        for extra in (["--source-on-worker"], ["--sha256", "a"*64], ["--k8s-sha256", "x"]):
            with self.assertRaises(RuntimeError):
                fresh.arguments(self.flags + extra)

    def test_shell_validates_selected_ref_and_tag(self):
        cmd = """CHECK_HOST_LIB_ONLY=1
source "$1"
parse_install_args install-k8s --bundle-dir /opt/offline --kubernetes-image "$2"
printf '%s' "$K8S_IMAGE_REF"
"""
        for ref in (REF, REF+";exit", REF+"/extra"):
            result = sp.run(["bash", "-c", cmd, "bash", ROOT/"scripts"/official.CHECKER, ref],
                            capture_output=True, text=True)
            if ref == REF:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, ref)
            else:
                self.assertNotEqual(result.returncode, 0)

    def test_node_versions_use_exact_values(self):
        info = {"kubeletVersion": "v1.34.1", "containerRuntimeVersion": "containerd://1.7.30"}
        out = ("Kubernetes v1.34.1\ncontainerd github.com/containerd/containerd v1.7.30 commit\n"
               "RuntimeName: containerd\nRuntimeVersion: 1.7.30\nRuntimeApiVersion: v1\n")
        self.assertEqual(acceptance.node_versions(out, info, "v1.34.1"), "1.7.30")
        for old, new in (("1.34.1", "1.34.10"), ("1.7.30", "1.7.31"), ("v1\n", "v1alpha2\n")):
            with self.assertRaisesRegex(RuntimeError, "核对"):
                acceptance.node_versions(out.replace(old, new), info, "v1.34.1")
