from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import access
import cluster as c
import offline as h
import profiles
import removal as r
import reset_network as network
import worker

UBUNTU = "ubuntu\n22.04\nx86_64"
ROCKY = "rocky\n9.0\nx86_64"
FIRST = "192.168.0.1"
IP = "192.168.0.2"
NODE = dict(ip=IP, name="rocky", uid="uid2", role="worker", ready=True, machine="m2")
NODES = {IP: NODE, FIRST: dict(NODE, role="master", ip=FIRST, machine="m1", uid="uid1", name="master")}


def packages(path, fingerprint, ext):
    (path / "packages").mkdir(parents=True)
    (path / "HOST-OS.txt").write_text(fingerprint + "\n")
    pkg = "packages/test." + ext
    (path / pkg).write_bytes(b"package")
    (path / "SHA256SUMS").write_text("".join(
        f"{h.digest(path / n)}  {n}\n" for n in ("HOST-OS.txt", pkg)))
    return path / pkg


class Mixed(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory()
        self.addCleanup(t.cleanup)
        self.kit = Path(t.name).resolve()
        packages(self.kit / "host-packages", UBUNTU, "deb")
        self.extra = self.kit / "host-profiles/rocky-9.0-x86_64"
        self.deps = self.extra / "host-packages"
        self.rpm = packages(self.deps, ROCKY, "rpm")

    def test_exact_selection_and_hash(self):
        for fp, root, ext in [(UBUNTU, self.kit, ".deb"), (ROCKY, self.extra, ".rpm")]:
            src, names = profiles.select(self.kit, fp)
            self.assertEqual(src, root)
            self.assertEqual([x for x in names if "/packages/" in x], ["host-packages/packages/test" + ext])
        self.rpm.write_bytes(b"modified")
        with self.assertRaisesRegex(RuntimeError, "摘要"):
            profiles.select(self.kit, ROCKY)

    def test_no_fallback(self):
        for fp in ("rocky\n9.1\nx86_64", "../\n9.0\nx86_64", "rocky\n9.0\naarch64"):
            with self.assertRaises(RuntimeError):
                profiles.select(self.kit, fp)

    def test_rpm_guards_and_transaction(self):
        ok = "test.rpm: digests signatures OK"
        with patch.object(h, "DEPS", self.deps), patch.object(h.shutil, "which", return_value="tool"), \
                patch.object(h, "read") as read, patch.object(h, "run") as run:
            read.side_effect = ["", "test.rpm: digests OK"]
            with patch.object(h.sp, "run", return_value=h.sp.CompletedProcess([], 0, "digests OK")):
                with self.assertRaisesRegex(RuntimeError, "签名"):
                    h.rpm_packages(True)
            read.side_effect = ["a 0:1", ok, "a 0:2"]
            with self.assertRaisesRegex(RuntimeError, "拒绝替换"):
                h.rpm_packages(False)
            read.side_effect = ["a 0:2", ok, "a 0:2"]
            h.rpm_packages(False)
            run.assert_not_called()
            for test in (True, False):
                read.side_effect = ["", ok, "a 0:2"]
                h.rpm_packages(test)
                self.assertIn("--disablerepo=*", run.call_args.args)
                self.assertIn("--setopt=localpkg_gpgcheck=True", run.call_args.args)
                self.assertEqual("--setopt=tsflags=test" in run.call_args.args, test)

    def test_rpm_nokey_guides_operator_without_importing(self):
        with patch.object(h, "DEPS", self.deps), patch.object(h, "read", side_effect=h.sp.CalledProcessError(1, "rpmkeys")), \
                patch.object(h.sp, "run", return_value=h.sp.CompletedProcess(
                    [], 1, "Header V4 RSA/SHA256 Signature, key ID 350d275d: NOKEY\nPayload SHA256 digest: OK")) as cmd:
            with self.assertRaisesRegex(RuntimeError, "NOKEY 350d275d.*21CB256A.*rpmkeys --import"):
                h.verify_rpm_signature(self.rpm)
            self.assertEqual(cmd.call_args.args[0], ["rpmkeys", "--checksig", "--verbose", self.rpm])
            self.assertEqual(cmd.call_count, 1)

    def test_rpm_bad_or_other_key_never_suggests_import(self):
        for output in ["key ID 350d275d: NOKEY\nPayload SHA256 digest: BAD", "key ID 01234567: NOKEY",
                       "key ID 350d275d: NOTTRUSTED", "no signature"]:
            with self.subTest(output=output), patch.object(h, "DEPS", self.deps), \
                    patch.object(h, "read", side_effect=h.sp.CalledProcessError(1, "rpmkeys")), \
                    patch.object(h.sp, "run", return_value=h.sp.CompletedProcess([], 1, output)):
                with self.assertRaisesRegex(RuntimeError, "禁止跳过验签") as error:
                    h.verify_rpm_signature(self.rpm)
                self.assertNotIn("--import", str(error.exception))

    def test_dns_and_idempotence(self):
        a, b = self.kit / "systemd", self.kit / "etc"
        b.write_text("nameserver 127.0.0.53\n")
        with self.assertRaises(RuntimeError):
            h.resolver([a, b])
        b.write_text("nameserver 10.0.0.2\n")
        self.assertEqual(h.resolver([a, b]), b)
        a.write_text("nameserver 10.0.0.3\n")
        self.assertEqual(h.resolver([a, b]), a)
        old = "kind: KubeletConfiguration\nresolvConf: /run/systemd/resolve/resolv.conf\n"
        path = "/etc/resolv.conf"
        cfg = h.node_config(old, path)
        self.assertEqual(h.node_config(cfg, path), cfg)
        self.assertIn("resolvConf: " + path, cfg)
        self.assertIn("serverTLSBootstrap: true", cfg)
        for bad in [old + "resolvConf: /etc/resolv.conf\n", old.replace("/run", "/custom")]:
            with self.assertRaises(RuntimeError):
                h.node_config(bad, path)

    def test_drop_exact_copy_only(self):
        cfg = self.kit / "kubeconfig"
        cfg.write_bytes(b"other")
        with patch.object(h, "Path", return_value=cfg):
            with self.assertRaises(RuntimeError):
                h.drop_admin_copy("wrong")
            h.drop_admin_copy(h.digest(cfg), check_only=True)
            self.assertTrue(cfg.is_file())
            h.drop_admin_copy(h.digest(cfg))
            self.assertFalse(cfg.exists())

    def test_cert_before_dns_restart(self):
        actions = []
        with patch.object(c, "read", return_value="true"), patch.object(h, "digest", return_value="sha"), \
                patch.object(c, "serving", side_effect=lambda who: actions.append("serving")), \
                patch.object(c, "remote", side_effect=lambda who, ip, act: actions.append(act)):
            node = dict(NODE)
            c.finalize_kubelet(node, FIRST, "worker")
            self.assertEqual(actions, ["serving", "dns-stop", "tls", "serving"])
            self.assertEqual(node["worker_admin_sha"], "sha")

    def test_first_contact_never_trusts_unverified_scan(self):
        key = self.kit / "cloud"
        key.touch(mode=0o600)
        scan = IP + " ssh-ed25519 AAAA"
        with patch.object(Path, "stat", return_value=type("S", (), {"st_uid": 0, "st_mode": 0o100600})), \
                patch.object(access, "read", side_effect=[scan, "256 SHA256:other node (ED25519)"]), \
                patch.object(access, "run") as run, patch.object(c, "append_line") as append:
            with self.assertRaisesRegex(RuntimeError, "指纹不匹配"):
                access.bootstrap(FIRST, IP, key, "SHA256:" + "X" * 43, c.ssh, append)
            run.assert_not_called()
            append.assert_not_called()

    def test_ssh_authorization_preserves_original_and_is_idempotent(self):
        import subprocess
        auth = self.kit / "authorized_keys"
        original = "ssh-ed25519 OTHER admin"
        auth.write_text(original)
        script = access.AUTHORIZE.replace("/root/.ssh/authorized_keys", str(auth))
        script = script.replace("auth.stat().st_uid != 0", "False")
        line = f'from="{FIRST}",no-agent-forwarding,no-X11-forwarding ssh-ed25519 NEW sealos-default'
        for _ in range(2):
            subprocess.run([sys.executable, "-B", "-c", script], input=line, text=True, check=True)
        self.assertEqual(auth.read_text().splitlines(), [original, line])

    def test_forward_reverse_smoke(self):
        with patch.object(c, "guard", return_value=("uid", NODES)), \
                patch.object(c, "kube", return_value="ok"), patch.object(c, "tls_ready", return_value=True), \
                patch.object(c, "etcd"), patch.object(c, "wait_for"), patch.object(h, "check_images"), \
                patch.object(c.nfs_server, "verify_managed") as check_storage, \
                patch.object(c.k9s_tool, "TARGET", self.kit / "missing-k9s"), \
                patch.object(c, "smoke") as smoke:
            c.verify(FIRST, [IP])
            check_storage.assert_called_once_with()
            self.assertEqual([x.args for x in smoke.call_args_list],
                             [(FIRST, NODES, IP), (FIRST, NODES, FIRST, IP)])


class Removal(unittest.TestCase):
    def test_target_guard(self):
        self.assertEqual(r.check_target(NODES, IP, None, True), NODE)
        self.assertEqual(r.check_target(NODES, IP, "uid2", False), NODE)
        for address, uid in [(IP, "old"), (IP, None), (FIRST, "uid1"), ("10.0.0.9", "uid2")]:
            with self.assertRaises(RuntimeError):
                r.check_target(NODES, address, uid, False)

    def test_block_business_and_storage(self):
        pod = {"metadata": {"namespace": "kube-system", "name": "cilium-xyz", "ownerReferences": [
            {"kind": "DaemonSet", "name": "cilium", "controller": True}]}, "spec": {}}
        self.assertEqual(r.check_pods(NODE, [pod], [], []), ["cilium-xyz"])
        for args in [([], [{"spec": {"nodeName": "rocky"}}], []),
                     ([], [], [{"spec": {"local": {}}}]),
                     ([dict(pod, spec={"volumes": [{"persistentVolumeClaim": {}}]})], [], []),
                     ([dict(pod, metadata={"name": "data", "namespace": "test"})], [], [])]:
            with self.assertRaises(RuntimeError):
                r.check_pods(NODE, *args)

    def test_old_rocky_nft_warning_is_narrow(self):
        message = ('E0000 proxier.go:735] "Error cleaning up nftables rules" '
                   'err="nft version must be v1.0.1 or later (got nftables v0.9.8 (E.D.S.))"')
        self.assertTrue(network.old_nft_only(message))
        self.assertFalse(network.old_nft_only("error"))
        self.assertFalse(network.old_nft_only(message + "\nE0000 IPVS cleanup failed"))
        self.assertFalse(network.old_nft_only(message.replace("v0.9.8", "v1.0.0")))

    NFT = ('E1227 proxier.go:735] "Error cleaning up nftables rules" '
           'err="nft version must be v1.0.1 or later (got nftables v0.9.8 (E.D.S.))"')
    BUSY = ('E1227 proxier.go:722] "Error removing ipset" err=<\n'
            'error destroying set KUBE-HEALTH-CHECK-NODE-PORT, error: exit status 1('
            'ipset v7.17: Set cannot be destroyed: it is in use by a kernel component\n'
            ')\n > ipset="KUBE-HEALTH-CHECK-NODE-PORT"\n' + NFT + '\n'
            'E1227 server.go:136] "Error running ProxyServer" '
            'err="encountered an error while tearing down rules"')

    def run_proxy(self, messages, ipvs=("",)*8, tables="", worker=True, error=False):
        calls = [network.sp.CompletedProcess([], int(bool(out)), out) for out in messages]
        with patch.object(Path, "read_text", side_effect=ipvs), \
                patch.object(network, "read", return_value=tables), \
                patch.object(network.time, "sleep") as sleep, \
                patch.object(network.sp, "run", side_effect=calls) as run:
            if error:
                with self.assertRaises(RuntimeError):
                    network.cleanup_proxy({}, worker=worker)
            else:
                network.cleanup_proxy({}, worker=worker)
            return run.call_count, [x.args[0] for x in sleep.call_args_list]

    def test_transient_kube_ipset_release_on_el9(self):
        self.assertEqual(self.run_proxy([self.BUSY, self.NFT]), (2, [1]))
        self.assertEqual(self.run_proxy([self.BUSY, ""], worker=False), (2, [1]))
        self.assertEqual(self.run_proxy([self.NFT], worker=False, error=True), (1, []))

    def test_busy_sets_stay_fatal_and_retries_are_bounded(self):
        self.assertEqual(self.run_proxy([self.BUSY]*4, error=True), (4, [1, 2, 4]))
        for text in (self.BUSY.replace("KUBE-", "LOCAL-"), self.BUSY + "\nE1234 IPVS failed",
                     self.BUSY.replace("in use", "not permitted"), self.BUSY.replace("0.9.8", "1.0.0")):
            self.assertEqual(self.run_proxy([text], error=True), (1, []))

    def test_no_retry_with_ipvs_or_native_tables(self):
        live = "a\nb\nc\nTCP listener"
        self.assertEqual(self.run_proxy([self.BUSY], ipvs=[live], error=True), (1, []))
        self.assertEqual(self.run_proxy([self.BUSY], ipvs=["", live], error=True), (1, [1]))
        self.assertEqual(self.run_proxy([self.BUSY], tables="table ip kube-proxy", error=True), (1, []))

    def test_no_cancel_after_removal(self):
        job = {"uid": "u", "target": NODE, "master": FIRST, "remaining": {FIRST: "uid1"}}
        with patch.object(c, "guard", return_value=("u", {FIRST: NODES[FIRST]})), \
                patch.object(c, "kube") as kube:
            with self.assertRaises(RuntimeError):
                r.cancel_pending(job)
            kube.assert_not_called()

    def test_resume_never_runs_delete(self):
        import json
        with tempfile.TemporaryDirectory() as folder, patch.object(r, "JOURNAL", Path(folder) / "job"), \
                patch.object(r, "STATE", Path(folder)), patch.object(c, "PENDING", Path(folder) / "add.pending"):
            job = {"uid": "u", "target": NODE, "master": FIRST, "remaining": {FIRST: "uid1"}}
            r.JOURNAL.write_text(json.dumps(job))
            with patch.object(r, "finish") as finish, patch.object(r, "run") as run:
                with self.assertRaises(RuntimeError):
                    r.remove(FIRST, IP, "wrong")
                r.remove(FIRST, IP, "uid2")
                finish.assert_called_once_with(job)
                run.assert_not_called()

    def test_lvscare_scope(self):
        manifest = "- --vs\n  - 10.103.97.2:6443\n  - --rs\n  - " + FIRST + ":6443\n"
        plan = dict(masters=[FIRST], services=[])
        with patch.object(Path, "read_text", return_value=manifest), \
                patch.object(network, "network_scope") as inspect:
            worker.scope(plan)
            self.assertEqual(inspect.call_args.args[0][0]["spec"]["clusterIPs"], ["10.103.97.2"])
            with self.assertRaises(RuntimeError):
                worker.scope(dict(plan, masters=[IP]))

    def test_never_cleanup_before_confirmed_removal(self):
        job = {"uid": "u", "target": NODE, "master": FIRST, "remaining": {FIRST: "uid1"}}
        for state in [("u", NODES), ("wrong", {FIRST: NODES[FIRST]}),
                      ("u", {FIRST: dict(NODES[FIRST], uid="other")})]:
            with patch.object(c, "guard", return_value=state), patch.object(r, "call") as call:
                with self.assertRaises(RuntimeError):
                    r.finish(job)
                call.assert_not_called()


if __name__ == "__main__":
    unittest.main()
