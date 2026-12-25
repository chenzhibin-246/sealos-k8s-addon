import contextlib
import hashlib
import importlib.util
import io
import os
from pathlib import Path
from types import SimpleNamespace
import sys
import subprocess as sp
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import removal
import roundtrip as rt
import worker

spec = importlib.util.spec_from_file_location("build_kit", SCRIPTS / "build-kit.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)

DATA = b"local bundle"
SHA = hashlib.sha256(DATA).hexdigest()
ARGS = ["--master-ip", "192.168.7.10", "--worker-ip", "192.168.7.20",
        "--expect-cluster-uid", "11000000-0000-0000-0000-000000000000",
        "--expect-node-uid", "22000000-0000-0000-0000-000000000000",
        "--test-nfs", "--isolate", "--sha256", SHA]


class ReadRetries(unittest.TestCase):
    def setUp(self):
        saved = rt.c.API_RETRIES
        self.addCleanup(setattr, rt.c, "API_RETRIES", saved)
        self.timeout = sp.CalledProcessError(1, ["kubectl"], stderr=(
            "Unable to connect to the server: net/http: request canceled while waiting for "
            "connection (Client.Timeout exceeded while awaiting headers)"))

    def test_healthy_response_required_after_transient_error(self):
        with patch.object(rt.c, "read", side_effect=[self.timeout, '{"items": []}']) as read, \
                patch.object(rt.c.time, "sleep") as wait:
            self.assertEqual(rt.c.get("nodes"), {"items": []})
            self.assertEqual(read.call_count, 2)
            wait.assert_called_once_with(1)

    def test_get_bounded_and_action_reported(self):
        with patch.object(rt.c, "read", side_effect=self.timeout) as read, \
                patch.object(rt.c.time, "sleep"), self.assertRaises(sp.CalledProcessError) as cm:
            rt.c.kube("get", "--raw=/readyz")
        self.assertEqual(read.call_count, 4)
        self.assertEqual(cm.exception.api_operation, "get --raw=/readyz")
        self.assertEqual(cm.exception.api_attempts, 4)

    def test_no_replay_of_writes_and_auth_errors(self):
        for action, error in [("delete", self.timeout), ("patch", self.timeout),
                              ("get", sp.CalledProcessError(1, ["kubectl"], stderr="Forbidden"))]:
            with patch.object(rt.c, "read", side_effect=error) as read, \
                    self.assertRaises(sp.CalledProcessError):
                rt.c.kube(action, "node", "node-1")
            self.assertEqual(read.call_count, 1)


class Offline(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.src = self.root / "customer.tar"
        self.side = self.root / "customer.tar.sha256"
        self.src.write_bytes(DATA)
        self.side.write_text(f"{SHA}  customer.tar\n")
        self.args = rt.arguments(ARGS + ["--archive", str(self.src)])
        run = self.root / "run"
        run.mkdir()
        self.w = rt.Workflow(self.args, rt.Report(run, self.args))

    def test_exactly_one_source(self):
        with contextlib.redirect_stderr(io.StringIO()):
            for more in ([], ["--archive", str(self.src), "--version", "v1.4.0"]):
                with self.assertRaises(SystemExit):
                    rt.arguments(ARGS + more)

    def test_component_inputs_never_pass_as_complete_reinstall_archives(self):
        for name in ("k8s-addons-amd64.tar", "sealos-addons-amd64.tar", "sealos-overlay-amd64.tar",
                     "kubernetes-v1.33.6.tar", "sealos_5.1.1_linux_amd64.tar.gz"):
            with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "--archive.*完整包"):
                rt.arguments(ARGS + ["--archive", name])

    def test_copy_renamed_archive_without_fetch(self):
        with patch.object(self.w, "command") as command:
            self.assertIn("本地", self.w.download()["包来源"])
            command.assert_not_called()
        self.assertEqual(self.src.read_bytes(), DATA)
        self.assertEqual((self.w.root / rt.ARCHIVE).read_bytes(), DATA)
        self.assertEqual((self.w.root / (rt.ARCHIVE + ".sha256")).read_text().split(),
                         [SHA, rt.ARCHIVE])

    def test_corrupt_copy_never_falls_back(self):
        self.src.write_bytes(b"altered")
        with patch.object(self.w, "command") as command, self.assertRaisesRegex(RuntimeError, "SHA256"):
            self.w.download()
        command.assert_not_called()

    def test_wrong_sidecar(self):
        self.side.write_text(f"{SHA}  unrelated.tar")
        with self.assertRaisesRegex(RuntimeError, "校验文件"):
            self.w.download()
        self.assertFalse((self.w.root / rt.ARCHIVE).exists())

    def test_reject_symlink_or_oversize(self):
        link = self.root / "link.tar"
        link.symlink_to(self.src)
        for path in (link, self.src):
            with self.assertRaises(RuntimeError):
                rt.copy_local(path, self.root / "output", 1)
        self.assertFalse((self.root / "output").exists())

    def test_script_mismatch_aborts(self):
        with patch.object(rt, "unpack", return_value={"k8s.py": "b"*64}), \
                patch.object(rt.host, "ENTRY", self.src), self.assertRaisesRegex(RuntimeError, "入口"):
            self.w.integrity()

    def test_nfs_included_and_verified_without_network(self):
        dest = self.w.kit / "tools"
        dest.mkdir(parents=True)
        args = SimpleNamespace(nfs_deb=self.src, download=False, mirror="https://invalid.invalid")
        with patch.object(builder, "NFS_SHA", SHA), patch.object(rt, "NFS_SHA", SHA), \
                patch.object(builder.urllib.request, "urlopen") as net, \
                patch.object(self.w, "fetch_fixture") as fetch:
            builder.prepare_nfs(dest, args)
            self.assertIn("完整包内置", self.w.stage_fixture()["NFS 验收工具"])
            self.assertEqual(self.w.pkg.read_bytes(), DATA)
            self.w.cleanup()
            self.assertFalse(self.w.pkg.exists())
            self.assertEqual((dest / rt.NFS_DEB).read_bytes(), DATA)
            net.assert_not_called()
            fetch.assert_not_called()

    def test_offline_fixture_must_exist_and_match(self):
        with self.assertRaisesRegex(RuntimeError, "禁止联网"):
            self.w.fetch_fixture()
        with patch.object(self.w, "fetch_fixture") as fetch:
            with self.assertRaisesRegex(RuntimeError, "缺少"):
                self.w.stage_fixture()
            self.args.nfs_deb = self.src
            with self.assertRaisesRegex(RuntimeError, "摘要"):
                self.w.stage_fixture()
            fetch.assert_not_called()

    def test_early_guard_failure_releases_both_hosts(self):
        events = []

        def guard(ip, action):
            events.append((ip, action))
            if ip == self.w.worker and action == "on":
                raise RuntimeError("guard")

        with patch.object(rt.checks, "preflight"), patch.object(self.w, "guard", side_effect=guard), \
                patch.object(self.w, "remove") as remove, self.assertRaisesRegex(RuntimeError, "guard"):
            self.w.run()
        self.assertEqual(events[-2:], [(self.w.worker, "off"), (self.w.master, "off")])
        self.assertEqual(self.w.report.data["result"], "FAIL")
        remove.assert_not_called()

    def test_guards_cover_first_and_last_stage(self):
        events = []
        def record(ip, action):
            events.append((action, ip, len(self.w.report.data["stages"])))
        for attr in ("preflight", "hosts", "download", "integrity", "prepare", "plan", "remove",
                     "reinstall", "add", "verify", "nfs", "health"):
            setattr(self.w, attr, lambda: None)
        with patch.object(rt.checks, "preflight"), patch.object(rt.checks, "components", return_value={}), \
                patch.object(self.w, "guard", side_effect=record):
            self.w.run()
        self.assertEqual(self.w.report.data["result"], "PASS")
        self.assertEqual(list(self.w.report.data["stages"]), rt.STAGES)
        for ip in (self.w.master, self.w.worker):
            self.assertIn(("on", ip, 0), events)
            self.assertIn(("probe", ip, 0), events)
            self.assertIn(("probe", ip, 15), events)
            self.assertIn(("off", ip, 15), events)
        self.assertIn("隔离终检", self.w.report.data["details"])


class MirrorLogs(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.plan = {"target": {"name": "worker-1", "uid": "uid"}, "lvscare": "a"*32}
        self.logs = self.root / "pods" / ("kube-system_kube-sealos-lvscare-worker-1_" + "a"*32) / "kube-sealos-lvscare"
        self.logs.mkdir(parents=True)
        self.log = self.logs / "9.log"
        self.log.write_bytes(DATA)
        self.links = self.root / "containers"
        self.links.mkdir()
        self.link = self.links / ("kube-sealos-lvscare-worker-1_kube-system_kube-sealos-lvscare-" + "b"*64 + ".log")
        self.link.symlink_to(self.log)
        for ctx in (patch.object(worker, "LOG_ROOT", self.root), patch.object(worker, "read", return_value="/")):
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_preview_then_narrow_idempotent_cleanup(self):
        extra = self.logs / "other.log"
        extra.write_bytes(DATA)
        rotated = self.logs / "9.log.20261225-123456.gz"
        rotated.write_bytes(DATA)
        sibling = self.logs.parent.parent / "kube-system_kube-sealos-lvscare-worker-10_bad"
        sibling.mkdir()
        self.assertEqual(worker.lvscare_logs(self.plan), (2, 1))
        self.assertTrue(self.link.is_file())
        self.assertEqual(worker.lvscare_logs(self.plan, True), (2, 1))
        self.assertFalse(os.path.lexists(self.link))
        self.assertFalse(self.log.exists())
        self.assertEqual(worker.lvscare_logs(self.plan, True), (0, 0))
        self.assertEqual(extra.read_bytes(), DATA)
        self.assertTrue(sibling.is_dir())

    def test_foreign_link_preserved(self):
        self.link.unlink()
        self.link.symlink_to(self.root / "other" / "9.log")
        worker.lvscare_logs(self.plan, True)
        self.assertTrue(self.link.is_symlink())

    def test_reject_unsafe_paths_before_deleting(self):
        attack = self.logs / "8.log"
        attack.symlink_to(self.log)
        with self.assertRaises(RuntimeError):
            worker.lvscare_logs(self.plan, True)
        self.assertTrue(self.link.is_file())
        attack.unlink()
        os.link(self.log, attack)
        with self.assertRaises(RuntimeError):
            worker.lvscare_logs(self.plan, True)
        self.assertTrue(self.log.is_file())
        attack.unlink()
        with patch.object(worker, "read", return_value=str(self.logs)), self.assertRaises(RuntimeError):
            worker.lvscare_logs(self.plan, True)
        self.assertTrue(self.log.is_file())

    def test_mirror_requires_owning_node_uid(self):
        target = self.plan["target"]
        ref = {"controller": True, "kind": "Node", "uid": "different"}
        pod = {"spec": {"nodeName": "worker-1"}, "metadata": {"name": "kube-sealos-lvscare-worker-1",
               "namespace": "kube-system", "ownerReferences": [ref],
               "annotations": {"kubernetes.io/config.mirror": "a"*32}}}
        with patch.object(removal.c, "get", return_value=pod):
            with self.assertRaises(RuntimeError):
                removal.mirror_hash(target)
            ref["uid"] = target["uid"]
            self.assertEqual(removal.mirror_hash(target), "a"*32)
