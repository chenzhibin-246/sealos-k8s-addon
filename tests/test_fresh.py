import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import acceptance
import access
import cluster
import fresh
import offline
import roundtrip as rt

M, W = "192.168.7.10", "192.168.7.20"
COMMON = ["--master-ip", M, "--worker-ip", W, "--bootstrap-key", "/root/bootstrap",
          "--host-fingerprint", "SHA256:" + "X" * 43]
MEDIA = ["--archive", "/opt/full.tar", "--sha256", "a" * 64]
ROCKY = "rocky\n9.0\nx86_64"


class Fresh(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.job = self.make_job(MEDIA)

    def make_job(self, args, stages=fresh.STAGES):
        a = fresh.arguments(COMMON + args)
        return fresh.Fresh(a, rt.Report(self.root, a, stages, "首次安装"))

    def state(self):
        return json.loads((self.root / "state.json").read_text())

    def simulate(self, job, failure=None):
        calls = []
        def action(name):
            def run(*args):
                calls.append(name)
                if name == failure:
                    raise RuntimeError("stop " + name)
                return {}
            return run
        for name in ("connect preflight hosts archive integrity dependencies install trust plan add "
                     "check verify components nfs health cleanup").split():
            setattr(job, name, Mock(side_effect=action(name)))
        job.guard = Mock()
        job.fetch = Mock(side_effect=AssertionError("unexpected download"))
        return calls

    def test_real_flow_order_and_report_with_fake_hosts(self):
        job = self.job
        calls = self.simulate(job)
        job.run()
        expected = "preflight hosts archive integrity dependencies install trust plan add-worker check verify components nfs health cleanup".split()
        self.assertEqual(list(self.state()["stages"]), expected)
        self.assertEqual(self.state()["result"], "PASS")
        self.assertEqual(calls, ["connect"] + [n if n != "add-worker" else "add" for n in expected])
        self.assertIn("首次安装", (self.root / "report.md").read_text())
        self.assertEqual(job.guard.call_args_list, [
            call(M, "check"), call(W, "check"), call(M, "on"), call(M, "probe"),
            call(W, "on"), call(W, "probe"), call(M, "probe"), call(W, "probe"),
            call(W, "off"), call(M, "off")])

    def test_check_only_never_installs_or_activates_firewall(self):
        for media, count in (([], 2), (MEDIA, 5), (["--offline-dir", "/opt/media"], 5)):
            order = fresh.STAGES[:count] + ["cleanup"]
            with patch.object(rt, "launch") as launch, patch.object(sys, "argv",
                    ["k8s.py"] + COMMON + media + ["--check-only"]):
                fresh.main()
                self.assertEqual(launch.call_args.args[2], order)
            job = self.make_job(media + ["--check-only"], order)
            self.simulate(job)
            job.run()
            self.assertEqual(list(self.state()["stages"]), order)
            self.assertTrue(all(c.args[1].startswith("check") for c in job.guard.call_args_list))
            job.install.assert_not_called()
            job.trust.assert_not_called()

    def test_directory_mode_uses_same_15_stages_without_download(self):
        job = self.make_job(["--offline-dir", "/opt/media"])
        calls = self.simulate(job)
        job.run()
        self.assertEqual(list(self.state()["stages"]), fresh.STAGES)
        self.assertEqual(calls, ["connect"] + ["add" if s == "add-worker" else s for s in fresh.STAGES])
        job.fetch.assert_not_called()
        self.assertEqual(self.state()["result"], "PASS")
        self.assertTrue(job.a.isolate)

    def test_separate_archives_use_same_stages_and_do_not_download(self):
        media = ["--sealos-tar", "/opt/sealos_5.1.1_linux_amd64.tar.gz",
                 "--k8s-tar", "/opt/kubernetes.tar", "--addons-tar", "/opt/k8s-addons-amd64.tar"]
        for check in (False, True):
            order = fresh.STAGES[:5] + ["cleanup"] if check else fresh.STAGES
            job = self.make_job(media + (["--check-only"] if check else []), order)
            self.simulate(job)
            with patch.object(fresh.official, "check_roles") as roles, \
                    patch.object(fresh.linux_packages, "inspect") as packages:
                job.run()
            roles.assert_called_once_with(*job.a.archives)
            self.assertEqual(packages.call_args.args[0], Path("/opt/linux-packages"))
            self.assertEqual(list(self.state()["stages"]), order)
            self.assertEqual(self.state()["result"], "PASS")
            self.assertEqual(job.a.isolate, not check)
            self.assertTrue(job.local_media)
            job.fetch.assert_not_called()
            if check:
                job.install.assert_not_called()

    def test_guard_on_disconnected_lan_uses_no_public_endpoint(self):
        script = offline.resource("egress-check.sh")
        # Run the actual Bash branches with isolated command substitutes, never change nftables.
        shell = """
ip() {
    if [[ "$*" == *"route get"* ]]; then return 2; fi
    if [[ "$1" == -4 && -n "$routes4" ]]; then echo "$routes4"; fi
    return 0
}
systemd-run() { return 99; }
nft() {
    case "$*" in
      'list table '*) return 1 ;;
      'list chain '*) echo 'counter packets 0 bytes 0 reject' ;;
      '--check -f -') cat ;;
      *) exit 42 ;;
    esac
}
curl() { echo unexpected-probe; exit 42; }
routes4=$3
"""
        def run(action, routes=""):
            return sp.run(["bash", "-c", shell + script, "bash", action, "kitproof0123456789ab", routes],
                          capture_output=True, text=True, timeout=5)
        rules = run("check-local")
        self.assertEqual(rules.returncode, 0, rules.stderr)
        self.assertIn('oifname "lo" return', rules.stdout)
        self.assertIn("ct direction reply return", rules.stdout)
        proof = run("probe-local")
        self.assertEqual(proof.returncode, 0, proof.stderr)
        self.assertIn("No default or test route", proof.stdout)
        self.assertIn('oifname != "ens3"', run("check-local", "default dev ens3").stdout)
        self.assertNotEqual(run("check-local", "default dev ens3\ndefault dev ens4").returncode, 0)
        self.assertNotEqual(run("check").returncode, 0)

    def test_mutating_commands_are_noninteractive_and_not_retried(self):
        job = self.job
        with patch.object(fresh, "run", side_effect=sp.CalledProcessError(23, "systemd-run")) as launch:
            with self.assertRaisesRegex(RuntimeError, "finish-add") as error:
                job.command("add-worker", ["python3", "k8s.py", "add-worker"])
            launch.assert_called_once()
            self.assertEqual(launch.call_args.kwargs["stdin"], sp.DEVNULL)
            self.assertIn("--property=StandardInput=null", launch.call_args.args)
            self.assertIn("--property=Restart=no", launch.call_args.args)
            self.assertEqual(error.exception.returncode, 23)

    def test_no_mutations_on_preflight_failure(self):
        for failure in ["connect", "hosts", "integrity", "dependencies"]:
            job = self.make_job(MEDIA)
            self.simulate(job, failure)
            with self.assertRaisesRegex(RuntimeError, "stop"):
                job.run()
            job.install.assert_not_called()
            job.trust.assert_not_called()
            job.add.assert_not_called()
            job.cleanup.assert_called_once()
            key = "preflight" if failure == "connect" else failure
            self.assertEqual(self.state()["stages"][key]["result"], "FAIL")
            if failure == "connect":
                job.guard.assert_not_called()
            else:
                self.assertEqual(job.guard.call_args_list[-2:], [call(W, "off"), call(M, "off")])

    def test_partial_guard_failure_restores_both(self):
        self.simulate(self.job)
        def fail(ip, action):
            if ip == W and action == "on":
                raise sp.CalledProcessError(1, "nft")
        self.job.guard.side_effect = fail
        with self.assertRaisesRegex(RuntimeError, "首装准备失败"):
            self.job.run()
        self.assertEqual(self.job.guard.call_args_list[-2:], [call(W, "off"), call(M, "off")])
        self.job.install.assert_not_called()

    def test_no_mutation_retries(self):
        job = self.job
        self.simulate(job, "add")
        with self.assertRaisesRegex(RuntimeError, "stop add"):
            job.run()
        job.install.assert_called_once()
        job.add.assert_called_once()
        job.verify.assert_not_called()
        job.cleanup.assert_called_once()
        self.assertEqual(self.state()["result"], "FAIL")

    def test_input_validation(self):
        for bad in [[], ["--version", "latest", "--sha256", "1" * 64], MEDIA[:-2],
                    MEDIA + ["--worker-ip", M], MEDIA + ["--host-fingerprint", "unverified"],
                    MEDIA + ["--bootstrap-key", "relative"], MEDIA + ["--run-dir", "/tmp/%h"],
                    ["--source-on-worker", "--check-only"]]:
            with self.assertRaises(RuntimeError):
                fresh.arguments(COMMON + bad)
        self.assertTrue(self.job.a.isolate)

    def test_pinned_initial_connection(self):
        self.job.pin.touch()
        cmd = self.job.initial(W, ["id", "-u"])
        self.assertIn("IdentityAgent=none", cmd)
        self.assertIn("StrictHostKeyChecking=yes", cmd)
        self.assertIn("UserKnownHostsFile=" + str(self.job.pin), cmd)
        self.assertIn("BatchMode=yes", cmd)
        self.assertNotIn(str(offline.KEY), cmd)
        self.assertNotIn(str(self.job.a.bootstrap_key), cmd[-1])
        with self.assertRaises(RuntimeError):
            self.job.initial(M, ["id"])
        with patch.object(access.sp, "run", return_value=sp.CompletedProcess([], 0, W + " ssh-ed25519 OLD")):
            with self.assertRaisesRegex(RuntimeError, "不同主机密钥"):
                access.already_known(self.job.pin, W, W + " ssh-ed25519 NEW")

    def test_copy_from_worker_checks_both_files_without_network(self):
        src = self.root / "full.tar"
        src.write_bytes(b"offline kit")
        digest = offline.digest(src)
        job = self.make_job(["--source-on-worker", "--archive", str(src), "--sha256", digest])
        job.initial = lambda ip, argv: list(map(str, argv))
        side = self.root / "full.tar.sha256"
        side.write_text(digest + "  full.tar\n")
        job.archive()
        self.assertEqual(offline.digest(self.root / rt.ARCHIVE), digest)
        self.assertEqual((self.root / (rt.ARCHIVE + ".sha256")).read_text().split(), [digest, rt.ARCHIVE])
        other = self.root / "bad"
        other.mkdir()
        job.root = other
        side.write_text(digest + "  different.tar\n")
        with self.assertRaisesRegex(RuntimeError, "校验文件"):
            job.archive()
        self.assertFalse((other / rt.ARCHIVE).exists())

    def test_download_precedes_guard_and_only_by_request(self):
        job = self.make_job(["--version", "v2.1.3", "--sha256", "a" * 64, "--source-on-worker"])
        job.stage_dir = self.root
        job.entry = self.root / "k8s.py"
        job.pin.touch()
        job.connect = Mock()
        events = []
        job.command = lambda name, cmd: events.append(name)
        job.copy_from_worker = lambda path: events.append("copy")
        job.guard = lambda ip, action: events.append(action)
        job.begin()
        self.assertEqual(events[:4], ["download", "copy", "check", "check"])
        self.assertEqual(job.a.archive, self.root / rt.ARCHIVE)

    def test_both_hosts_checked_when_first_probe_fails(self):
        with patch.object(cluster, "check_host", side_effect=[RuntimeError("failed"), "ok"]) as check:
            with self.assertRaisesRegex(RuntimeError, "hosts.log"):
                self.job.hosts()
        self.assertEqual([c.args[0] for c in check.call_args_list], [M, W])

    def test_worker_identity_error_is_actionable_but_filters_sensitive_logs(self):
        self.job.pin.touch()
        self.job.entry = self.root / "k8s.py"
        for line, expected in (("新节点操作失败 请先关闭 swap", "swap"),
                               ("新节点操作失败 token=secret", "SSH")):
            error = sp.CalledProcessError(1, "ssh", stderr=line)
            with patch.object(fresh, "read", side_effect=error), self.assertRaisesRegex(RuntimeError, expected) as exc:
                self.job.worker_identity()
            self.assertNotIn("secret", str(exc.exception))

    def test_existing_worker_cannot_be_substituted_by_another_vm(self):
        job = self.job
        job.first, job.second = ({"ip": ip, "name": name, "machine": name * 32}
                                 for ip, name in [(M, "a"), (W, "b")])
        job.uid, job.master_uid = "cluster", "master"
        nodes = {M: dict(job.first, ready=True, role="master", uid="master"),
                 W: dict(job.second, ready=True, role="worker", uid="worker")}
        with patch.object(cluster, "guard", return_value=("cluster", nodes)):
            self.assertEqual(job.check_cluster(True), nodes)
            nodes[W]["machine"] = "c" * 32
            with self.assertRaisesRegex(RuntimeError, "身份"):
                job.check_cluster(True)

    def test_dependencies_selects_worker_mode_and_only_matching_profile(self):
        job = self.job
        job.kit.mkdir()
        job.worker_root, job.worker_deps = self.root, ["worker.rpm"]
        (self.root / "worker.rpm").touch()
        (job.kit / "sealos-k8s-offline").mkdir()
        (job.kit / "sealos-k8s-offline/firmware").touch()
        job.files = {"sealos-k8s-offline/firmware": "", "host-packages/master.deb": "", "k8s.py": ""}
        job.pin.touch()
        job.stage_dir, job.entry = self.root, self.root / "k8s.py"
        job.second, job.secondary = {"machine": "a" * 32}, ROCKY
        job.preflight = Mock()
        with patch.object(offline, "ENTRY", Path(__file__)), patch.object(cluster, "check_host"), \
                patch.object(cluster, "transfer") as transfer:
            for check_only, action in [(True, "fresh-check"), (False, "fresh-repair")]:
                job.a.check_only = check_only
                job.command = Mock(side_effect=["离线依赖待处理 DEB socat, rpcbind",
                    "RPM 签名已核对 17\n离线依赖待处理 RPM socat.x86_64.rpm\nWorker 空机离线依赖检查通过"])
                result = job.dependencies()
                self.assertEqual(result["Master 待处理依赖"], "DEB socat, rpcbind")
                self.assertEqual(result["Worker 待处理依赖"], "RPM socat.x86_64.rpm")
                self.assertIn("17", result["Worker RPM"])
                self.assertIn(action, job.command.call_args.args[1][-1])
                self.assertEqual(transfer.call_args.args[4], ["sealos-k8s-offline/firmware"])
                self.assertEqual(transfer.call_args.args[-1], ["worker.rpm"])

    def test_verify_new_warning_and_image_drift_fail_closed(self):
        pod = {"metadata": {"uid": "x", "name": "ingress-nginx-controller-a"},
               "spec": {"containers": [{"readinessProbe": {"httpGet": {"path": "/healthz", "port": 10254}}}]},
               "status": {"podIP": M, "containerStatuses": [{"ready": True}]}}
        event = {"involvedObject": {"uid": "x"}, "count": 1}
        with patch.object(cluster, "inventory", return_value={M: {}}), \
                patch.object(cluster, "get", return_value=pod), patch.object(acceptance.time, "sleep"), \
                patch.object(acceptance, "read", return_value="200 0.006") as probe, \
                patch.object(acceptance, "items", side_effect=[[pod], [], [event]]), \
                redirect_stdout(io.StringIO()), self.assertRaisesRegex(RuntimeError, "新告警"):
            acceptance.ingress_readiness()
        self.assertEqual(probe.call_count, 13)
        sha = "sha256:" + "a" * 64
        pods = [{"spec": {"nodeName": ip}, "status": {"containerStatuses": [
            {"ready": True, "imageID": "example@" + sha, "state": {"running": {}},
             "name": "controller", "image": "image"}]}} for ip in (M, W)]
        with patch.object(cluster, "guard", return_value=("cluster", {ip: {"name": ip} for ip in (M, W)})), \
                patch.object(acceptance, "scope", return_value=pods), redirect_stdout(io.StringIO()), \
                patch.object(acceptance, "read", side_effect=["ref mime " + sha, '{"images":[]}']), \
                patch.object(acceptance, "remote", side_effect=["ref mime sha256:" + "b" * 64, '{"images":[]}']), \
                self.assertRaisesRegex(RuntimeError, "运行镜像未匹配"):
            acceptance.runtime_images(M, W)
