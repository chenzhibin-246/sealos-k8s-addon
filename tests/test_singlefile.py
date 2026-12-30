import io
import json
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import cluster
import host_probe as probe
import offline
import removal
import roundtrip
import singlefile

M = "10.1.1.10"
W = "10.1.1.20"


def healthy():
    return dict(os="ubuntu", version="22.04", arch="x86_64", linux=True, root=True,
                python=[3, 9], cpu=2, ram=2*probe.GIB, disk=8*probe.GIB,
                staging=2*probe.GIB, pid1="systemd", cgroups=True, swap=False,
                release="5.10.0", config=True, missing_config=[], tools=[],
                sync="yes", name="node01", glibc="glibc 2.35", address=True,
                ports=[], ssh=True, forward="1", modules=[])


class Hosts(unittest.TestCase):
    def test_directory_install_requires_free_space_and_loadable_modules(self):
        for change in ({"disk": 9 * probe.GIB}, {"modules": ["overlay"]}):
            facts = dict(healthy(), **change)
            self.assertIn("FAIL", [r[0] for r in probe.evaluate(facts, "worker", False, strict=True)])
            self.assertNotIn("FAIL", [r[0] for r in probe.evaluate(facts, "worker", False)])

    def test_minimums_and_existing_cluster(self):
        for os_name, ver in (("ubuntu", "22.04"), ("rocky", "9.0")):
            f = dict(healthy(), os=os_name, version=ver, ports=[6443, 80, 443])
            self.assertNotIn("FAIL", [r[0] for r in probe.evaluate(f, "worker", True)])
            self.assertIn("FAIL", [r[0] for r in probe.evaluate(f, "worker", False)])
        self.assertIn("FAIL", [r[0] for r in probe.evaluate(f, "reinstall", True)])

    def test_invalid_baselines(self):
        for k, value in dict(root=False, linux=False, arch="aarch64", version="20.04",
                             python=[3, 8], cpu=1, ram=2*probe.GIB-1,
                             disk=8*probe.GIB-1, cgroups=False, swap=True, pid1="init",
                             missing_config=["BPF"], release="5.9.18", tools=["tar"],
                             name="bad_host", glibc="", address=False, ssh=False,
                             forward="0").items():
            with self.subTest(field=k):
                rows = probe.evaluate(dict(healthy(), **{k: value}), "reinstall", True)
                self.assertIn("FAIL", [s for s, *_ in rows])
        rows = probe.evaluate(healthy(), "worker", True, 2 * probe.GIB + 1)
        self.assertIn("FAIL", [s for s, *_ in rows])

    def test_failed_ssh_is_not_success(self):
        with patch.object(cluster, "read", side_effect=sp.TimeoutExpired(["ssh"], 10)), \
                self.assertRaisesRegex(RuntimeError, "Worker"):
            cluster.check_host(W, "worker", live=True, remote_host=True)

    def test_remote_uses_local_trusted_source_stdin(self):
        f = dict(healthy(), os="rocky", version="9.0", ports=[10250])
        log = io.StringIO()
        with patch.object(cluster, "read", return_value=json.dumps(f)) as call:
            cluster.check_host(W, "worker", remote_host=True, live=True, log=log)
        self.assertIn("StrictHostKeyChecking=yes", call.call_args.args)
        self.assertIn("BatchMode=yes", call.call_args.args)
        self.assertIn("python3 -I -B - "+W, call.call_args.args)
        self.assertEqual(call.call_args.kwargs["input"], (ROOT/"scripts/host_probe.py").read_text())
        self.assertIn("rocky 9.0", log.getvalue())

    def test_no_probe_on_unrelated_worker(self):
        with patch("os.path.lexists", return_value=True), \
                patch.object(cluster, "guard", return_value=("uid", {})), \
                patch.object(cluster, "check_host") as check, self.assertRaises(RuntimeError):
            cluster.check_environment(M, W)
        check.assert_not_called()

    def test_standalone_clean_host_check_needs_no_kit(self):
        with patch("os.path.lexists", return_value=False), \
                patch.object(cluster, "check_host") as host, \
                patch.object(offline, "clean_host") as clean, \
                patch.object(cluster, "install") as install:
            cluster.check_environment(M)
        host.assert_called_once_with(M, "master")
        clean.assert_called_once_with()
        install.assert_not_called()

    def test_rejoin_refused_before_cordon_or_draining(self):
        target = {"name": "worker", "uid": "uid1"}
        with tempfile.TemporaryDirectory() as tmp, patch.object(cluster, "guard", return_value=("uid", {})), \
                patch.object(cluster, "PENDING", Path(tmp) / "add.pending"), \
                patch.object(removal, "STATE", Path(tmp)), patch.object(removal, "JOURNAL", Path(tmp) / "job"), \
                patch.object(removal, "check_target", return_value=target), \
                patch.object(cluster, "check_host", side_effect=["ok", RuntimeError("cpu")]), \
                patch.object(cluster, "kube") as k, patch.object(removal, "run") as run, \
                self.assertRaisesRegex(RuntimeError, "cpu"):
            removal.remove(M, W, "uid1", prepare_rejoin=True)
        k.assert_not_called()
        run.assert_not_called()


class Standalone(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.script = singlefile.render()

    def test_all_sources_and_resources_preserved(self):
        ns = {"__name__": "template_test"}
        exec(compile(self.script, "k8s.py", "exec"), ns)
        for name in singlefile.BUNDLED:
            self.assertEqual(ns["FILES"][name], (ROOT/"scripts"/name).read_text())
        self.assertEqual(self.script, singlefile.render())
        self.assertEqual(self.script, (ROOT/"k8s.py").read_bytes(), "重新生成仓库根目录 k8s.py")

    def test_checkout_entry_checksum_matches_the_published_filename(self):
        expected = offline.digest(ROOT / "k8s.py") + "  k8s.py\n"
        self.assertEqual((ROOT / "k8s.py.sha256").read_text("ascii"), expected)

    def test_no_adjacent_files_or_pythonpath(self):
        with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as cwd:
            entry = Path(folder)/"k8s.py"
            entry.write_bytes(self.script)
            actions = ("check install setup-nfs resume verify install-k9s add-master add-worker "
                       "finish-add remove-worker reset reinstall download roundtrip fresh _join").split()
            for action in [None] + actions:
                with self.subTest(action=action):
                    args = [action, "--help"] if action else []
                    result = sp.run([sys.executable, "-I", str(entry), *args],
                                    cwd=cwd, text=True, capture_output=True, timeout=10)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertNotIn("scripts/", result.stdout)
                    if not action:
                        self.assertIn("只读环境检查", result.stdout)
                        self.assertIn("删除原集群数据", result.stdout)
            self.assertEqual(list(Path(folder).iterdir()), [entry])
            self.assertFalse(list(Path(cwd).iterdir()))

    def test_single_file_remote_staging(self):
        with patch.object(offline, "ENTRY", Path("/opt/kit/k8s.py")):
            for removing, action in [(False, "_join"), (True, "_remove")]:
                self.assertEqual(offline.staged_program("/tmp/stage", removing),
                                 ["/tmp/stage/k8s.py", action])
        self.assertEqual(offline.staged_program("/tmp/legacy"), ["/tmp/legacy/scripts/offline.py"])

    def test_single_file_and_legacy_release_dispatch(self):
        with tempfile.TemporaryDirectory() as directory:
            job = roundtrip.Workflow.__new__(roundtrip.Workflow)
            job.kit, job.master = Path(directory), M
            self.assertIn(str(job.kit/"scripts/cluster.py"), job.cli("verify"))
            (job.kit/"k8s.py").write_bytes(self.script)
            self.assertEqual(job.cli("verify")[3:], [str(job.kit/"k8s.py"), "verify", "--master-ip", M])

    def test_only_one_python_entry_in_mixed_role_transfer(self):
        with patch.object(offline, "ENTRY", Path("/root/k8s.py")), \
                patch.object(offline, "verify_files", return_value=["data"]), \
                patch.object(Path, "is_file", return_value=True):
            names = offline.files_to_send()
        self.assertEqual([s for s in names if s.endswith(".py")], ["k8s.py"])

    def test_embedded_egress_nfs_and_probe(self):
        with patch.object(offline, "EMBEDDED", {"egress-check.sh":"network",
                                                  "host_probe.py":"host", "nfs-fixture.sh":"nfs"}):
            self.assertEqual(offline.resource("egress-check.sh"), "network")
            self.assertEqual(offline.resource("nfs-fixture.sh"), "nfs")
            self.assertEqual(offline.resource("host_probe.py"), "host")
            with self.assertRaises(KeyError):
                offline.resource("../untrusted.py")
