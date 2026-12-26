import base64
import errno
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import cluster
import offline
import rejoin
import storage_check

spec = importlib.util.spec_from_file_location("fetch", SCRIPTS / "fetch-kit.py")
fetch = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fetch)
MASTER = "192.168.7.10"
WORKER = "192.168.7.20"


class Unattended(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def test_ctr_busy(self):
        for tool in ("ctr", "crictl"):
            with patch.object(offline.sp, "run", side_effect=[
                    OSError(errno.ETXTBSY, "busy"), sp.CompletedProcess([], 0, "ok")]) as run, \
                    patch.object(offline.time, "sleep") as sleep:
                self.assertEqual(offline.read(tool, "version"), "ok")
                self.assertEqual(run.call_count, 2)
                sleep.assert_called_once()

    def test_ctr_retry_limit_and_scope(self):
        for tool, code, count in [("ctr", errno.ETXTBSY, 9), ("ctr", errno.EACCES, 1),
                                  ("sealos", errno.ETXTBSY, 1)]:
            with patch.object(offline.sp, "run", side_effect=OSError(code, "failed")) as run, \
                    patch.object(offline.time, "sleep"), self.assertRaises(OSError):
                offline.run(tool, "version")
            self.assertEqual(run.call_count, count)

    def test_dns_override(self):
        p = self.root / "dropin" / "91.conf"
        with patch.object(offline, "KIT", Path("/var/tmp/sealos-join.abcdefghij")), \
                patch.object(offline, "DNS_DROPIN", p), patch.object(offline, "run"), \
                patch.object(offline, "resolver", return_value="/etc/resolv.conf"):
            offline.bootstrap_dns(True)
            self.assertIn("--resolv-conf=/etc/resolv.conf", p.read_text())
            with self.assertRaises(FileExistsError):
                offline.bootstrap_dns(True)
            p.write_text("owned by user")
            with self.assertRaises(RuntimeError):
                offline.bootstrap_dns(False)
            self.assertEqual(p.read_text(), "owned by user")

    def test_image_gate_bound_to_one_stage(self):
        for flag in (True, False):
            unit = offline.join_override("/var/tmp/sealos-join.abcdef0000", flag)
            self.assertIn("/var/tmp/sealos-join.abcdef0000/images.ready", unit)
            self.assertIn("TimeoutStartSec=180s", unit)
            self.assertEqual("--resolv-conf" in unit, flag)
        with self.assertRaises(RuntimeError):
            offline.join_override("/tmp/untrusted; exit", True)

    def test_real_authorization_filter(self):
        auth = self.root / "authorized_keys"
        machine = self.root / "machine"
        machine.write_text("machine")
        script = rejoin.UPDATE.replace("/etc/machine-id", str(machine)).replace(
            "/root/.ssh/authorized_keys", str(auth)).replace("auth.stat().st_uid or", "False or")
        prefix = f'from="{MASTER}",no-agent-forwarding,no-X11-forwarding ssh-ed25519 '
        old = prefix + "A"*68 + " sealos-default"
        new = prefix + "B"*68 + " sealos-default"
        other = "# keep me\nssh-rsa OTHER admin\n" + prefix + "C"*68 + " sealos-default\n"
        bridge = f'from="{MASTER}",restrict,expiry-time="20991231235959" ssh-ed25519 ' + "D"*68 + " sealos-default"
        fp = "SHA256:" + base64.b64encode(hashlib.sha256(bytes(51)).digest()).decode().rstrip("=")
        auth.write_text(other + old + "\n")
        auth.chmod(0o600)

        def apply(mode, line=None, **overrides):
            data = dict(machine="machine", master=MASTER, retire=[fp], line=line, bridge=bridge, mode=mode)
            data.update(overrides)
            return sp.run([sys.executable, "-B", "-c", script], input=json.dumps(data),
                          text=True, capture_output=True).returncode

        self.assertNotEqual(apply("check", retire=["bogus"]), 0)
        self.assertNotEqual(apply("check", machine="other"), 0)
        self.assertEqual(apply("check"), 0)
        self.assertEqual(apply("stage", bridge), 0)
        self.assertNotEqual(apply("prune", new), 0)
        self.assertIn(old, auth.read_text())
        self.assertEqual(apply("authorize", new), 0)
        self.assertEqual(apply("prune", new), 0)
        self.assertEqual(auth.read_text(), other + new + "\n")
        self.assertEqual(apply("prune", new), 0)

    def test_stop_before_reinstall_if_expiring(self):
        with patch.object(rejoin, "KEY", self.root / "identity"), \
                patch.object(rejoin, "load", return_value={"cluster": "old", "expires": 0}), \
                patch.object(rejoin, "verify") as verify:
            rejoin.location(WORKER).mkdir()
            with self.assertRaisesRegex(RuntimeError, "到期"):
                rejoin.precheck(MASTER, "old", cluster.ssh)
            verify.assert_not_called()

    def test_untrusted_connection_never_prunes(self):
        with patch.object(rejoin, "KEY", self.root / "identity"), \
                patch.object(rejoin, "load", return_value={"ip": WORKER, "expires": 4102444800}), \
                patch.object(rejoin, "pair", return_value="pub"), \
                patch.object(rejoin, "update") as update, \
                patch.object(rejoin, "verify", side_effect=[
                    sp.CalledProcessError(255, "ssh"), None, RuntimeError("changed")]):
            path = rejoin.location(WORKER)
            path.mkdir()
            with self.assertRaisesRegex(RuntimeError, "changed"):
                rejoin.consume(MASTER, WORKER, cluster.ssh)
            self.assertEqual([x.args[3] for x in update.call_args_list], ["authorize"])
            self.assertTrue(path.exists())

    def test_download_split_media_requires_known_names_and_no_paths(self):
        with patch.object(fetch, "transfer") as transfer:
            for name in (None, "../k8s.py", "other.tar.gz", "kubernetes-v1.33.6.tar.gz"):
                with self.assertRaisesRegex(RuntimeError, "--asset"):
                    fetch.fetch("v1.8.0", "0"*64, False, 2, name)
            transfer.assert_not_called()

    def test_download_resume(self):
        data = b"abcdefghij"
        sha = hashlib.sha256(data).hexdigest()
        name = "sealos-kit-amd64.tar"
        calls = []

        def open_url(req, timeout):
            if isinstance(req, str):
                r = io.BytesIO(f"{sha}  {name}\n".encode())
                r.url = req
                return r
            a, b = map(int, req.headers["Range"][6:].split("-"))
            calls.append((a, b))
            r = io.BytesIO(data[a:b+1])
            r.status, r.url = 206, req.full_url
            r.headers = {"Content-Range": f"bytes {a}-{b}/{len(data)}"}
            return r

        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        cache = Path(".sealos-parts-" + sha)
        cache.mkdir(mode=0o700)
        (cache / "0").write_bytes(data[:2])
        with patch.object(fetch, "CHUNK", 4), patch.object(fetch, "urlopen", side_effect=open_url):
            fetch.fetch("v1.3.0", sha, False, 2)
        self.assertIn((2, 3), calls)
        self.assertEqual(Path(name).read_bytes(), data)
        self.assertFalse(cache.exists())

    def test_wrong_range(self):
        r = io.BytesIO(b"xxx")
        r.status, r.url = 206, "https://github.com/"
        r.headers = {"Content-Range": "bytes 1-3/7"}
        with patch.object(fetch, "urlopen", return_value=r), self.assertRaises(RuntimeError):
            fetch.request(r.url, 0, 2)

    def test_nfs_one_shot_io_and_evidence(self):
        for fail in ("", "wrong node", "nonzero exit", "mismatched data"):
            created = {}
            removed = []
            ns = "sealos-csi-" + "a"*12
            marker = "b"*32
            def run(*args, **kwargs):
                self.assertNotIn("exec", args)
                if "create" in args and "-f" in args:
                    doc = json.loads(kwargs["input"])
                    if doc["kind"] == "Pod":
                        created[doc["metadata"]["name"]] = doc
                if "delete" in args:
                    removed.append(args[args.index("delete")+2])
                if "get" in args:
                    if "pvc" in args:
                        return "pvc-test"
                    if "pv" in args:
                        return ns if "jsonpath={.spec.storageClassName}" in args else ""
                    name = args[args.index("pod")+1]
                    return json.dumps({"spec":{"nodeName": "other" if fail=="wrong node" else
                                                ("master" if name=="writer" else "worker")},
                                       "status":{"phase":"Succeeded","containerStatuses":[
                                            dict(name="check", restartCount=0, state={
                                                "terminated":{"exitCode":int(fail=="nonzero exit")}})]}})
                if "logs" in args:
                    return "bad" if fail=="mismatched data" and "reader-0" in args else marker
            with patch.object(storage_check, "read", side_effect=run), \
                    patch.object(storage_check.secrets,"token_hex",side_effect=["a"*12,marker]):
                def task():
                    storage_check.test(MASTER, {MASTER:dict(name="master",role="master"),
                                                WORKER:dict(name="worker",role="worker")},
                                       "127.0.0.1","/","image","cfg")
                if fail:
                    with self.assertRaises(RuntimeError):
                        task()
                else:
                    task()
                    self.assertEqual(list(created),["writer","reader-0"])
                    self.assertIn(marker,created["writer"]["spec"]["containers"][0]["command"][-1])
                    self.assertEqual(created["reader-0"]["spec"]["containers"][0]["command"],
                                     ["sh","-ec","cat /proof/test"])
                self.assertEqual(removed[-3:],["proof",ns,ns])
                self.assertEqual(removed[:-3],list(created))

    def test_nfs_test_namespace_cleaned_on_failure(self):
        commands = []

        def run(*args, **kwargs):
            commands.append(args)
            if "wait" in args:
                raise RuntimeError("unbound")

        with patch.object(storage_check, "read", side_effect=run), self.assertRaisesRegex(RuntimeError, "unbound"):
            storage_check.test(MASTER, {MASTER: {"role": "master", "name": "node"}},
                               "127.0.0.1", "/", "image", "cfg")
        self.assertEqual([c[c.index("delete")+1] for c in commands if "delete" in c],
                         ["pvc", "storageclass", "namespace"])

    def test_nfs_invalid_input(self):
        for ip, path in [(MASTER, "/../root"), (MASTER, "relative"), ("8.8.8.8", "/")]:
            with self.assertRaises(RuntimeError):
                storage_check.test(MASTER, {}, ip, path, "image", "cfg")
