"""Expandable single-control-plane installs. No root, SSH or network required."""
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import runpy
import subprocess as sp
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cluster as c
import fresh
import linux_packages as linux
import official
import offline as host
import roundtrip as rt
from test_official import REF, archive, example_pins, oci

ROOT = Path(__file__).resolve().parents[1]
M = "192.168.7.10"
W = "192.168.7.20"
IP = ["--master-ip", M]
MEDIA = ["--offline-dir", "/opt/media"]


class MasterCLI(unittest.TestCase):
    def test_same_preflight_and_independent_install(self):
        for flags, preview in ((["check"], True), (["install", "--check-only"], True),
                               (["install"], False), (["install", "--isolate"], False)):
            argv = ["k8s.py", *flags, *IP, *MEDIA, "--run-dir", "/opt/test"]
            with self.subTest(flags=flags), patch.object(sys, "argv", argv), \
                    patch.object(rt, "launch") as launch, patch.object(host, "linux") as linux_setup:
                c.cli()
                linux_setup.assert_not_called()  # only the job launcher may acquire the outer lock
                a, flow, stages, title = launch.call_args.args
                self.assertIs(flow, fresh.SingleMaster)
                self.assertEqual((a.master_ip, a.worker_ip, a.run_dir), (M, None, Path("/opt/test")))
                self.assertEqual((a.check_only, a.isolate), (preview, not preview))
                self.assertEqual(len(stages), 6 if preview else 8)
                self.assertEqual("install" in stages, not preview)

    def test_forbidden_combinations_do_not_fall_through_to_legacy_install(self):
        for flags in (["install", "--check-only"], ["install", "--isolate"],
                      ["install", "--run-dir", "/opt/test"],
                      ["install", *MEDIA, "--worker-ip", W], ["check", *MEDIA, "--worker-ip", W],
                      ["check", *MEDIA, "--before-reset"], ["install", *MEDIA, "--split-release", "v1.8.1"],
                      ["install", *MEDIA, "--archive", "old.tar"], ["install", *MEDIA, "--check"]):
            with self.subTest(flags=flags), patch.object(sys, "argv", ["k8s.py", *flags, *IP]), \
                    patch.object(host, "linux") as prepare, patch.object(rt, "launch") as launch, \
                    redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as stop:
                c.cli()
            self.assertEqual(stop.exception.code, 2)
            prepare.assert_not_called()
            launch.assert_not_called()

    def test_preexisting_complete_kit_keeps_legacy_entry(self):
        with patch.object(sys, "argv", ["k8s.py", "install", *IP]), \
                patch.object(host, "linux", side_effect=RuntimeError("legacy")), \
                patch.object(rt, "launch") as launch, self.assertRaisesRegex(RuntimeError, "legacy"):
            c.cli()
        launch.assert_not_called()

    def test_invalid_task_path_rejected(self):
        with patch.object(rt, "launch") as launch, self.assertRaisesRegex(RuntimeError, "绝对"):
            fresh.single_master(M, Path("/opt/media"), Path("relative"))
        launch.assert_not_called()

    def test_generated_cli_loads_workflow_without_adjacent_modules(self):
        with tempfile.TemporaryDirectory() as tmp:
            entry = Path(tmp) / "k8s.py"
            entry.write_bytes((ROOT / "k8s.py").read_bytes())
            for action in ("check", "install"):
                cmd = [sys.executable, "-I", "-B", str(entry), action]
                help_text = sp.check_output(cmd + ["--help"], text=True)
                self.assertIn("--offline-dir", help_text)
                # Invalid task paths fail after dispatch but before touching the system.
                p = sp.run(cmd + IP + MEDIA + ["--run-dir", "relative"], capture_output=True, text=True)
                self.assertNotEqual(p.returncode, 0)
                self.assertIn("绝对", p.stderr)
                self.assertNotIn("Traceback", p.stderr)


class SingleMaster(unittest.TestCase):
    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        ctx.enter_context(redirect_stdout(io.StringIO()))
        self.root = Path(ctx.enter_context(tempfile.TemporaryDirectory())).resolve()
        self.media = self.root / "media"
        self.media.mkdir()
        self.source = self.root / "fixture"
        pins = example_pins(self.source)
        self.cli = self.media / "sealos_5.2.3_linux_amd64.tar.gz"
        self.image = self.media / "kubernetes-v1.34.1.tar"
        self.addons = self.media / official.COMPONENTS
        self.deps = self.media / linux.ARCHIVE
        archive(self.cli, [("sealos", b"\x7fELF\x02\x01" + bytes(12) + b"\x3e\x00" + bytes(48))], "w:gz")
        oci(self.image)
        ctx.enter_context(patch.object(official, "addons", return_value=pins))
        ctx.enter_context(patch.object(host, "NFS_SHA", pins[linux.NFS]))
        archive(self.addons, [("sealos-kit/" + n, (self.source / n).read_bytes())
                              for n in official.component_pins()], "w:gz")
        archive(self.deps, [("linux-packages/" + n, (self.source / src).read_bytes())
                            for n, src in linux.layout(pins).items()] +
                [("linux-packages/SHA256SUMS", linux.checksums(pins).encode())], "w:gz")
        self.inputs = (self.cli, self.image, self.addons, self.deps)
        for p in self.inputs:
            Path(str(p) + ".sha256").write_text(host.digest(p) + "  " + p.name + "\n")
        ctx.enter_context(patch.object(host, "ENTRY", ROOT / "k8s.py"))
        self.first = dict(ip=M, name="master", machine="a"*32)
        self.nodes = {M: dict(self.first, uid="node-uid", role="master", ready=True)}

        def stub(obj, name, **kw):
            return ctx.enter_context(patch.object(obj, name, **kw))

        self.identity = stub(host, "fresh_identity", return_value=self.first)
        self.os_info = stub(fresh, "read", return_value="ubuntu\n22.04\nx86_64")
        self.host = stub(c, "check_host", return_value="ok")
        self.guard = stub(c, "guard", return_value=("cluster-uid", self.nodes))
        stub(c, "kube", return_value='{"gitVersion":"v1.34.1"}')
        self.charts = stub(official, "check_charts")
        self.inspect = stub(fresh, "run")
        stub(fresh.rejoin, "pair")
        stub(fresh.shutil, "disk_usage", return_value=Mock(free=20 * 1024**3))
        stub(fresh.shutil, "which", return_value=str(self.cli))
        stub(host, "sealos_binary_sha", return_value=host.digest(self.cli))
        for obj, name in ((sp, "Popen"), (rt.Workflow, "download"), (c, "ssh"), (c, "reset_or_reinstall")):
            stub(obj, name, side_effect=AssertionError("Unexpected " + name))
        self.logs = {"master-check": "预检完成，未安装或修改主机",
                     "install": "HTTP 200 synthetic\n" * 6,
                     "verify": "K9s 只读终端已核对 nodes 1\nK9s 只读终端已核对 pods 10\n"}

    def make_job(self, preview=False, storage=None):
        run = self.root / ("check" if preview else "install")
        run.mkdir(mode=0o700)
        with patch.object(rt, "launch") as launch:
            fresh.single_master(M, self.media, run, check_only=preview, storage=storage)
        a, workflow, order, title = launch.call_args.args
        job = workflow(a, rt.Report(run, a, order, title))
        job.guard = Mock()
        job.command = Mock(side_effect=lambda name, argv: self.logs[name])
        return job

    def test_preview_leaves_reports_only_and_never_enables_guard(self):
        job = self.make_job(True)
        job.run()
        self.assertEqual(job.report.data["result"], "PASS")
        self.assertEqual(job.guard.call_args_list, [call(M, "check")])
        self.assertEqual(job.command.call_count, 1)
        self.assertEqual(job.command.call_args.args[0], "master-check")
        self.assertFalse(job.kit.exists())
        self.assertNotIn("Worker None", (job.root / "report.md").read_text())
        self.assertIn("manifest.json", {p.name for p in job.root.iterdir()})
        self.assertFalse(any(p.is_dir() for p in job.root.iterdir()))
        self.charts.assert_called_once_with(job.kit / official.BASE, "v1.34.1")

    def test_install_hands_off_same_entry_and_profiles_to_both_join_roles(self):
        job = self.make_job()
        before = {p: host.digest(p) for p in self.media.iterdir()}
        job.run()
        self.assertEqual(before, {p: host.digest(p) for p in self.media.iterdir()})
        self.assertEqual(job.guard.call_args_list,
                         [call(M, a) for a in ("check", "on", "probe", "probe", "off")])
        self.assertEqual([x.args[0] for x in job.command.call_args_list], ["master-check", "install", "verify"])
        entry = job.kit / "k8s.py"
        self.assertEqual(entry.read_bytes(), host.ENTRY.read_bytes())
        for command, action in zip(job.command.call_args_list, ("check", "install", "verify")):
            args = command.args[1]
            self.assertEqual(args[:8], [sys.executable, "-I", "-B", "-u", str(entry), action, *IP])
            self.assertNotIn("--offline-dir", args)
        self.assertIn("--k9s-ui", args)
        data = json.loads((job.root / "state.json").read_text())
        self.assertEqual((data["result"], data["mode"]), ("PASS", "master-install"))
        self.assertEqual(list(data["stages"]), fresh.MASTER_STAGES)
        self.assertEqual(data["details"]["新集群 UID"], "cluster-uid")
        self.assertEqual(data["details"]["维护入口"], str(entry))
        self.assertTrue({host.digest(p) for p in self.inputs} <= set(data["details"].values()))
        self.inspect.assert_called_once_with("sealos", "inspect", REF, stdout=sp.DEVNULL)
        base = job.kit / official.BASE
        self.assertEqual(host.sealos_version(base), "5.2.3")
        self.assertEqual(c.kubernetes_image(base), REF)
        files = runpy.run_path(str(entry))["FILES"]
        with patch.multiple(host, KIT=job.kit, ENTRY=entry, EMBEDDED=files,
                            BASE=base, DEPS=job.kit / "host-packages"), \
                patch.object(c, "KIT", job.kit), patch.object(c, "ssh", return_value=[]), \
                patch.object(c, "transfer") as transfer, patch.object(c, "remote"):
            names = host.files_to_send()
            for role, ip, ext in (("master", "192.168.7.11", "deb"), ("worker", W, "rpm")):
                with patch.object(c, "read", side_effect=[linux.PROFILES[ext][1], "/var/tmp/sealos-join.1234567890"]):
                    c.stage(M, {"ip": ip, "role": role}, names)
                sources, packages = transfer.call_args.args[4::2]
                self.assertTrue({"k8s.py", "official.lock"} <= set(sources))
                self.assertEqual([Path(n).suffix for n in packages if "/packages/" in n], ["." + ext])

    def test_dirty_master_stops_before_media(self):
        job = self.make_job()
        self.identity.side_effect = RuntimeError("已有状态")
        with patch.object(official, "scan") as scan, self.assertRaisesRegex(RuntimeError, "已有状态"):
            job.run()
        scan.assert_not_called()
        job.command.assert_not_called()
        job.guard.assert_not_called()
        self.assertEqual(job.report.data["result"], "FAIL")

    def test_new_identity_after_preflight_is_refused(self):
        job = self.make_job()
        self.identity.side_effect = [self.first, dict(self.first, machine="b"*32)]
        with self.assertRaisesRegex(RuntimeError, "身份"):
            job.run()
        self.assertEqual(job.command.call_count, 1)
        self.assertEqual(job.guard.call_args_list, [call(M, "check")])

    def test_missing_dependencies_no_legacy_or_online_fallback(self):
        job = self.make_job()
        self.deps.unlink()
        with self.assertRaisesRegex(RuntimeError, "0 个候选.*Linux 依赖包"):
            job.run()
        job.command.assert_not_called()
        self.assertEqual(job.guard.call_args_list, [call(M, "check")])

    def test_each_wrong_sidecar_blocks_installation(self):
        for i, package in enumerate(self.inputs):
            with self.subTest(package=package.name):
                path = Path(str(package) + ".sha256")
                original = path.read_text()
                path.write_text("0"*64 + "  " + package.name + "\n")
                job = self.make_job(True)
                with self.assertRaisesRegex(RuntimeError, "SHA256"):
                    job.run()
                self.assertEqual(job.report.data["result"], "FAIL")
                self.assertEqual(job.guard.call_args_list, [call(M, "check")])
                job.command.assert_not_called()
                self.assertFalse(job.kit.exists())
                path.write_text(original)
                job.root.rename(self.root / ("failed-" + str(i)))

    def test_bad_chart_does_not_start_install(self):
        job = self.make_job()
        self.charts.side_effect = RuntimeError("chart")
        with self.assertRaisesRegex(RuntimeError, "chart"):
            job.run()
        self.assertEqual(job.command.call_count, 1)
        self.assertEqual(job.guard.call_args_list, [call(M, "check")])

    def test_ambiguous_rpm_deb_archive_fails_before_install(self):
        second = self.media / "copy"
        second.mkdir()
        (second / self.deps.name).write_bytes(self.deps.read_bytes())
        job = self.make_job()
        with self.assertRaisesRegex(RuntimeError, "2 个候选.*Linux"):
            job.run()
        job.command.assert_not_called()

    def test_master_does_not_require_a_remote_cgroup_probe(self):
        job = self.make_job()
        self.os_info.return_value = "cgroup2fs"
        job.target_hosts("v1.35.0")
        self.os_info.return_value = "tmpfs"
        with self.assertRaisesRegex(RuntimeError, "Master.*cgroup v2"):
            job.target_hosts("v1.35.0")

    def test_wrong_platform_and_workspace_capacity_block_before_check(self):
        job = self.make_job()
        for os_info in ("rocky\n9.1\nx86_64", "rocky\n9.0\naarch64", "ubuntu\n24.04\nx86_64"):
            self.os_info.return_value = os_info
            with self.assertRaisesRegex(RuntimeError, "Ubuntu.*Rocky"):
                job.preflight()
        fresh.shutil.disk_usage.return_value.free = 1024
        with self.assertRaisesRegex(RuntimeError, "5 GiB"):
            job.preflight()
        job.command.assert_not_called()

    def test_rocky_primary_and_ubuntu_secondary_match_the_recorded_manifest(self):
        job = self.make_job()
        self.os_info.return_value = "rocky\n9.0\nx86_64"
        self.logs["master-check"] += "\nRPM 签名已核对 1 待安装 1\n离线依赖待处理 RPM x-1.noarch.rpm"
        job.run()
        self.assertEqual((job.kit / "host-packages/HOST-OS.txt").read_text(), linux.PROFILES["rpm"][1])
        secondary = job.kit / "host-profiles/ubuntu-22.04-x86_64"
        self.assertEqual(fresh.profiles.select(job.kit, linux.PROFILES["deb"][1])[0], secondary)
        self.assertEqual(fresh.profiles.select(job.kit, self.os_info.return_value)[0], job.kit)
        self.assertEqual(json.loads((job.root / "manifest.json").read_text()),
                         {str(p.relative_to(job.kit)): host.digest(p) for p in job.kit.rglob("*") if p.is_file()})
        self.assertEqual(job.report.data["details"]["Master 待处理依赖"], "RPM x-1.noarch.rpm")
        self.assertEqual(job.report.data["result"], "PASS")
        self.assertFalse((job.kit / "host-profiles/rocky-9.0-x86_64").exists())

    def test_rocky_preview_accepts_only_independent_signature_proof(self):
        job = self.make_job(True)
        self.os_info.return_value = "rocky\n9.0\nx86_64"
        self.logs["master-check"] += "\n独立验签通过\nNOKEY 350d275d，预检只使用临时 RPM 库\n离线依赖待处理 RPM 无"
        job.run()
        self.assertIn("临时", job.report.data["details"]["Rocky 公钥"])
        self.assertFalse(job.kit.exists())
        job = self.make_job()
        self.logs["master-check"] = "预检完成，未安装或修改主机"
        with self.assertRaisesRegex(RuntimeError, "签名"):
            job.run()
        self.assertNotIn("install", job.report.data["stages"])

    def test_rocky_os_drift_blocks_before_mutation(self):
        job = self.make_job()
        self.os_info.side_effect = ["ubuntu\n22.04\nx86_64", "rocky\n9.0\nx86_64"]
        with self.assertRaisesRegex(RuntimeError, "指纹变化"):
            job.run()
        self.assertEqual(job.guard.call_args_list, [call(M, "check")])

    def test_rocky_nfs_on_verified_cluster(self):
        self.os_info.return_value = "rocky\n9.0\nx86_64"
        self.logs["master-check"] += "\nRPM 签名已核对 1 待安装 1"
        self.logs["install"] += "已导入 Rocky 9 正式公钥，重新核验系统信任和依赖\n"
        o = fresh.nfs_server.Options(M, M, Path("/data/tenant/nfs"), "/dev/vdb", "SN1", "teams")
        device = Mock(path="/dev/vdb", size=100, serial="SN1")
        with patch.object(fresh.nfs_server, "preflight", return_value=device) as pre, \
                patch.object(fresh.nfs_server, "setup", return_value={"存储": "verified"}) as setup:
            for preview in (True, False):
                job = self.make_job(preview, storage=o)
                job.run()
                stages = list(job.report.data["stages"])
                self.assertEqual(len(stages), 6 if preview else 9)
                self.assertEqual(json.loads((job.root / "storageclass.json").read_text())["metadata"]["name"],
                                 "teams")
                if preview:
                    setup.assert_not_called()
                    pre.assert_called_once_with(o, preview=True, fresh=True)
                    continue
                self.assertEqual(stages[-3:], ["verify", "nfs", "cleanup"])
                setup.assert_called_once_with(o, expected=device, cluster_uid="cluster-uid",
                                              base=job.kit / official.BASE)
                self.assertEqual(job.report.data["details"]["存储"], "verified")
                self.assertIn("已导入", job.report.data["details"]["Rocky 公钥"])
                self.assertEqual(job.guard.call_args_list[-1], call(M, "off"))

    def test_jammy_local_nfs_runs_offline_plan_before_install(self):
        o = fresh.nfs_server.Options(M, M, Path("/data/tenant/nfs"), "/dev/vdb", "SN1", "teams")
        device = Mock(path="/dev/vdb", size=100, serial="SN1")
        with patch.object(fresh.nfs_server, "preflight", return_value=device), \
                patch.object(fresh.ubuntu_nfs, "provision") as plan, \
                patch.object(fresh.nfs_server, "setup", return_value={"存储": "verified"}) as setup:
            for preview in (True, False):
                job = self.make_job(preview, storage=o)
                job.run()
                stages = list(job.report.data["stages"])
                self.assertEqual(len(stages), 6 if preview else 9)
                plan.assert_called_once_with(job.kit, preview=True, fresh=True)
                self.assertIn("Ubuntu 本机 NFS", job.report.data["details"])
                if preview:
                    setup.assert_not_called()
                    plan.reset_mock()
                else:
                    self.assertEqual(stages[-3:], ["verify", "nfs", "cleanup"])
                    setup.assert_called_once_with(o, expected=device, cluster_uid="cluster-uid",
                                                  base=job.kit / official.BASE)

    def test_missing_jammy_dependencies_stop_before_install(self):
        o = fresh.nfs_server.Options(M, M, Path("/data/nfs"), "/dev/vdb", "SN1", "nfs-client")
        with patch.object(fresh.nfs_server, "preflight", return_value=Mock()), \
                patch.object(fresh.ubuntu_nfs, "provision", side_effect=RuntimeError("offline DEB")), \
                patch.object(fresh.nfs_server, "setup") as setup:
            job = self.make_job(storage=o)
            with self.assertRaisesRegex(RuntimeError, "offline DEB"):
                job.run()
            self.assertNotIn("install", job.report.data["stages"])
            self.assertEqual(job.guard.call_args_list, [call(M, "check")])
            setup.assert_not_called()

    def test_external_nfs_never_selects_jammy_local_server(self):
        o = fresh.nfs_server.Options(M, W, Path("/external/nfs"), None, None, "shared")
        with patch.object(fresh.nfs_server, "preflight", return_value=None), \
                patch.object(fresh.ubuntu_nfs, "provision") as plan, \
                patch.object(fresh.nfs_server, "setup", return_value={"存储": "external"}):
            job = self.make_job(storage=o)
            job.run()
            self.assertEqual(len(job.report.data["stages"]), 9)
            plan.assert_not_called()

    @patch.object(fresh.ubuntu_nfs, "provision")
    def test_disk_drift_stops_install_and_nfs_failure_preserves_kit(self, plan):
        o = fresh.nfs_server.Options(M, M, Path("/data/tenant/nfs"), "/dev/vdb", "SN1", "teams")
        with patch.object(fresh.nfs_server, "preflight", side_effect=[Mock(), Mock()]), \
                patch.object(fresh.nfs_server, "setup") as setup:
            job = self.make_job(storage=o)
            with self.assertRaisesRegex(RuntimeError, "数据盘"):
                job.run()
            self.assertEqual(job.command.call_count, 1)
            setup.assert_not_called()
            job.root.rename(self.root / "changed")
        with patch.object(fresh.nfs_server, "preflight", return_value=Mock()), \
                patch.object(fresh.nfs_server, "setup", side_effect=RuntimeError("mount failed")):
            job = self.make_job(storage=o)
            with self.assertRaisesRegex(RuntimeError, "setup-nfs"):
                job.run()
            self.assertEqual(job.report.data["stages"]["verify"]["result"], "PASS")
            self.assertEqual(job.report.data["stages"]["nfs"]["result"], "FAIL")
            self.assertEqual(job.guard.call_args_list[-1], call(M, "off"))
            self.assertTrue((job.kit / "k8s.py").is_file())

    def test_changed_staged_entry_is_never_executed(self):
        job = self.make_job()
        job.begin()
        job.preflight()
        job.archive()
        job.integrity()
        (job.kit / "k8s.py").write_text("raise AssertionError")
        with self.assertRaisesRegex(RuntimeError, "k8s.py 已变化"):
            job.dependencies()
        job.command.assert_not_called()

    def test_guard_activation_failure_restores_even_before_install(self):
        job = self.make_job()
        job.guard.side_effect = [None, RuntimeError("guard failure"), None]
        with self.assertRaisesRegex(RuntimeError, "guard failure"):
            job.run()
        self.assertEqual(job.guard.call_args_list, [call(M, op) for op in ("check", "on", "off")])
        self.assertEqual(job.command.call_count, 1)

    def test_install_failure_restores_egress_and_keeps_recovery_kit(self):
        job = self.make_job()
        job.command.side_effect = [self.logs["master-check"], RuntimeError("install failed")]
        with self.assertRaisesRegex(RuntimeError, "install failed"):
            job.run()
        self.assertEqual(job.guard.call_args_list[-1], call(M, "off"))
        self.assertTrue((job.kit / "k8s.py").is_file())
        self.assertEqual(job.report.data["result"], "FAIL")
        self.assertNotIn("verify", job.report.data["stages"])

    def test_verify_requires_k9s_and_egress_restore(self):
        job = self.make_job()
        self.logs["verify"] = "K9s 只读终端已核对 nodes 1"
        with self.assertRaisesRegex(RuntimeError, "K9s"):
            job.run()
        self.assertEqual(job.guard.call_args_list[-1], call(M, "off"))
        self.assertEqual(job.report.data["result"], "FAIL")

    def test_guard_restore_failure_overrides_stage_success(self):
        job = self.make_job()
        def guard(ip, action):
            if action == "off":
                raise RuntimeError("nft")
        job.guard.side_effect = guard
        with self.assertRaisesRegex(RuntimeError, "未确认撤销"):
            job.run()
        self.assertEqual(job.report.data["result"], "FAIL")
        self.assertTrue(all(s["result"] == "PASS" for s in job.report.data["stages"].values()))
