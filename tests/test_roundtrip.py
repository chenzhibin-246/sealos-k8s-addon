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

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import roundtrip as rt

spec = importlib.util.spec_from_file_location("fetch_kit", SCRIPTS / "fetch-kit.py")
fetch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch)

VERSION = "v1.3.1"
DATA = b"published"
SHA = hashlib.sha256(DATA).hexdigest()
ARGS = ["--master-ip", "192.168.7.10", "--worker-ip", "192.168.7.20",
        "--expect-cluster-uid", "11000000-0000-0000-0000-000000000000",
        "--expect-node-uid", "22000000-0000-0000-0000-000000000000",
        "--version", VERSION, "--sha256", SHA]


def response(body, url):
    f = io.BytesIO(body)
    f.url = url
    return f


class Download(unittest.TestCase):
    def test_direct_timeout_then_api(self):
        def asset(index, filename, sha):
            return {"id": index, "name": filename, "state": "uploaded",
                    "url": fetch.API + "assets/" + str(index), "size": len(DATA),
                    "digest": "sha256:" + sha,
                    "browser_download_url": fetch.BASE + VERSION + "/" + filename}

        check = (SHA + "  " + rt.ARCHIVE + "\n").encode()
        release = {"tag_name": VERSION, "draft": False, "prerelease": False, "assets": [
            asset(1, rt.ARCHIVE, SHA),
            asset(2, rt.ARCHIVE + ".sha256", hashlib.sha256(check).hexdigest())]}
        history = []

        def serve(req, timeout):
            url = req if isinstance(req, str) else req.full_url
            history.append(url)
            if url.startswith(fetch.BASE):
                raise TimeoutError()
            if url == fetch.API + "tags/" + VERSION:
                return response(json.dumps(release).encode(), url)
            if url.startswith(fetch.API):
                self.assertEqual("application/octet-stream", req.get_header("Accept"))
            if url.endswith("/2"):
                return response(check, url)
            start, end = map(int, req.headers["Range"][6:].split("-"))
            f = response(DATA[start:end+1], "https://release-assets.githubusercontent.com/test")
            f.status = 206
            f.headers = {"Content-Range": f"bytes {start}-{end}/{len(DATA)}"}
            return f

        with tempfile.TemporaryDirectory() as tmp, patch.object(fetch, "urlopen", side_effect=serve), \
                patch.object(fetch.time, "sleep"):
            size, paths = fetch.transfer(Path(tmp), VERSION, rt.ARCHIVE, SHA, 2)
            self.assertEqual(len(DATA), size)
            self.assertEqual(DATA, b"".join(p.read_bytes() for p in paths))
            self.assertTrue(history[0].startswith(fetch.BASE))
            self.assertEqual(history[1], fetch.API + "tags/" + VERSION)
            release["assets"][0]["digest"] = "sha256:" + "0"*64
            with self.assertRaisesRegex(RuntimeError, "API 摘要"):
                fetch.connect(VERSION, rt.ARCHIVE, SHA, api=True)

    def test_integrity_failure_never_falls_back(self):
        with patch.object(fetch, "resolve", side_effect=RuntimeError("发布摘要不符")) as resolve:
            with self.assertRaisesRegex(RuntimeError, "摘要"):
                fetch.connect(VERSION, rt.ARCHIVE, SHA)
            resolve.assert_called_once()

    def test_exhausted_retries(self):
        with patch.object(fetch, "resolve", side_effect=TimeoutError()) as resolve, \
                patch.object(fetch.time, "sleep"), self.assertRaises(RuntimeError):
            fetch.connect(VERSION, rt.ARCHIVE, SHA)
        self.assertEqual([c.args[-1] for c in resolve.call_args_list], [False, True, False, True, False])


class Run(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.args = rt.arguments(ARGS + ["--test-nfs"])
        self.report = rt.Report(self.root, self.args)
        self.work = rt.Workflow(self.args, self.report)

    def state(self):
        return json.loads((self.root / "state.json").read_text())

    def simulate(self, failure=None):
        def action(stage):
            def do(*args):
                if stage == "nfs":
                    state = self.state()
                    self.assertEqual(state["result"], "RUNNING")
                    self.assertEqual(state["stages"]["components"]["result"], "PASS")
                if stage == failure:
                    raise sp.CalledProcessError(23, ["cmd", "secret"])
            return do

        for name in rt.STAGES:
            if name != "components":
                setattr(self.work, name.split("-")[0], action(name))
        with patch.object(rt.checks, "components", side_effect=action("components")):
            self.work.run()

    def test_complete_from_another_directory(self):
        self.addCleanup(os.chdir, os.getcwd())
        other = self.root / "other"
        other.mkdir()
        os.chdir(other)
        self.simulate()
        state = self.state()
        self.assertEqual(list(state["stages"]), rt.STAGES)
        self.assertEqual(state["result"], "PASS")
        self.assertEqual(list(other.iterdir()), [])
        self.assertIn("**PASS**", (self.root / "report.md").read_text())
        self.assertEqual((self.root / "state.json").stat().st_mode & 0o077, 0)
        with self.assertRaisesRegex(RuntimeError, "重复"):
            self.report.stage("reinstall", self.fail)

    def test_block_early_nfs(self):
        with self.assertRaisesRegex(RuntimeError, "前置"):
            self.report.stage("nfs", self.fail)

    def test_host_failure_prevents_download_and_destruction(self):
        with self.assertRaises(sp.CalledProcessError):
            self.simulate("hosts")
        result = self.state()
        self.assertEqual(list(result["stages"]), ["preflight", "hosts", "cleanup"])
        self.assertEqual(result["stages"]["hosts"]["result"], "FAIL")
        self.assertEqual(result["result"], "FAIL")

    def test_check_both_existing_nodes_before_download(self):
        with patch.object(rt.c, "check_host", side_effect=["ok", RuntimeError("Worker CPU")]) as check:
            with self.assertRaisesRegex(RuntimeError, "Worker CPU"):
                self.work.hosts()
            calls = check.call_args_list
            self.assertEqual(calls[0].args, (self.args.master_ip, "reinstall"))
            self.assertTrue(calls[0].kwargs["live"])
            self.assertEqual(calls[1].args, (self.args.worker_ip, "worker"))
            self.assertTrue(calls[1].kwargs["remote_host"])
            self.assertTrue(calls[1].kwargs["live"])

    def test_plan_rechecks_after_download_and_stops_on_drift(self):
        self.work.before = {}
        with patch.object(rt.checks, "preflight", return_value={}), \
                patch.object(self.work, "hosts", side_effect=RuntimeError("磁盘不足")) as probe, \
                patch.object(self.work, "command") as command:
            with self.assertRaisesRegex(RuntimeError, "磁盘不足"):
                self.work.plan()
            probe.assert_called_once_with(recheck=True)
            command.assert_not_called()

    def test_stop_before_removal(self):
        with self.assertRaises(sp.CalledProcessError):
            self.simulate("integrity")
        self.assertNotIn("remove-worker", self.state()["stages"])
        self.assertEqual(self.state()["stages"]["cleanup"]["result"], "PASS")

    def test_propagate_verify_failure(self):
        with self.assertRaises(sp.CalledProcessError):
            self.simulate("verify")
        self.assertEqual(self.state()["result"], "FAIL")
        self.assertEqual(self.state()["stages"]["verify"]["code"], 23)
        self.assertNotIn("nfs", self.state()["stages"])
        self.assertNotIn("secret", (self.root / "report.md").read_text())

    def test_cleanup_failure_is_failure(self):
        with self.assertRaises(sp.CalledProcessError):
            self.simulate("cleanup")
        self.assertEqual(self.state()["result"], "FAIL")

    def test_storage_failure_is_failure(self):
        with self.assertRaises(sp.CalledProcessError):
            self.simulate("nfs")
        self.assertEqual(self.state()["result"], "FAIL")
        self.assertNotIn("health", self.state()["stages"])

    def test_reject_bad_archive(self):
        src = self.root / rt.ARCHIVE
        sidecar = self.root / (rt.ARCHIVE + ".sha256")
        for name, kind in (("sealos-kit/../oops", tarfile.REGTYPE),
                           ("sealos-kit/link", tarfile.SYMTYPE)):
            with tarfile.open(src, "w:") as tf:
                member = tarfile.TarInfo(name)
                member.type = kind
                tf.addfile(member)
            sha = rt.digest(src)
            sidecar.write_text(sha + "  " + rt.ARCHIVE)
            with self.assertRaisesRegex(RuntimeError, "不安全"):
                rt.unpack(self.root, sha)
            with self.assertRaisesRegex(RuntimeError, "摘要"):
                rt.unpack(self.root, SHA)
        self.assertFalse((self.root / "oops").exists())

    def test_k9s_and_requests_required(self):
        log = "HTTP 200 ok\nHTTPS 200 ok\nK9s 只读终端已核对 nodes 2\nK9s 只读终端已核对 pods 19\n"
        self.assertIn("独立网络验收", rt.network_result(log, 2, True))
        for bad in ("nodes 2", "pods 19", "HTTPS 200"):
            with self.assertRaises(RuntimeError):
                rt.network_result(log.replace(bad, "failed"), 2, True)

    def test_nfs_requires_reader_and_reclaim(self):
        self.work.uid = "new"
        self.args.nfs_server, self.args.nfs_share = "192.168.7.1", "/test"
        with patch.object(rt.c, "guard", return_value=("new", {})), \
                patch.object(self.work, "command", return_value="NFS CSI writer master"), \
                self.assertRaisesRegex(RuntimeError, "证据"):
            self.work.nfs()

    def test_reject_ambiguous_target(self):
        for option in (["--jobs", "0"], ["--sha256", "bad"], ["--worker-ip", ARGS[1]],
                       ["--expect-node-uid", ARGS[5]], ["--nfs-share", "/tmp"]):
            with self.assertRaises(RuntimeError):
                rt.arguments(ARGS + ["--test-nfs"] + option)
        with self.assertRaises(RuntimeError):
            rt.arguments(ARGS + ["--nfs-server", "192.168.7.1", "--nfs-share", "/../root"])

    def test_fixture_uses_dedicated_user_and_cleans_up(self):
        user = rt.pwd.getpwuid(os.getuid())
        folder = tempfile.TemporaryDirectory(dir=self.root)

        def download(cmd, **kw):
            self.assertEqual(kw["user"], user.pw_uid)
            self.assertEqual(kw["group"], user.pw_gid)
            self.assertEqual(kw["extra_groups"], [])
            self.assertEqual(kw["stdin"], sp.DEVNULL)
            self.assertIn("download", cmd)
            (Path(kw["cwd"]) / "nfs-kernel-server_amd64.deb").write_bytes(DATA)

        with patch.object(rt.pwd, "getpwnam", return_value=user) as account, \
                patch.object(rt.tempfile, "TemporaryDirectory", return_value=folder), \
                patch.object(rt.os, "chown"), patch.object(rt.sp, "run", side_effect=download):
            self.work.fetch_fixture()
            account.assert_called_once_with("_apt")
        self.assertEqual(self.work.pkg.read_bytes(), DATA)
        self.assertFalse(Path(folder.name).exists())
        self.work.cleanup()
        self.assertFalse(self.work.pkg.exists())
