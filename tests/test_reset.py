from contextlib import ExitStack
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import cluster
import reset
import reset_network as network

IP = "192.168.7.10"
UID = "11111111-1111-1111-1111-111111111111"
PUB = "ssh-ed25519 test-deployment sealos-default"
LOCAL = f'from="{IP}",no-agent-forwarding,no-X11-forwarding {PUB}\n'
OTHER = "# cloud-init\nssh-rsa keep-me root\n"


class ResetGuards(unittest.TestCase):
    def test_preserve_other_ssh_keys(self):
        self.assertEqual(reset.authorized_after(OTHER + LOCAL, PUB, IP), OTHER)
        for content in (LOCAL, LOCAL + "# ssh-rsa nope", OTHER, OTHER + LOCAL * 2,
                        OTHER + LOCAL + PUB, OTHER + LOCAL.replace(IP, "192.168.7.11")):
            with self.assertRaises(RuntimeError):
                reset.authorized_after(content, PUB, IP)

    def test_previously_installed_package_not_owned(self):
        log = ("Commandline: apt-get --no-download -y install /kit/packages/socat_1.deb\n"
               "Upgrade: socat:amd64 (1, 2)\nInstall: nfs-common:amd64 (1:2.6), rpcbind:amd64 (3)\n\n"
               "Commandline: apt-get install curl\nInstall: curl:amd64 (123)\n")
        self.assertEqual(reset.legacy_packages(log, Path("/kit/packages")),
                         {"nfs-common": "1:2.6", "rpcbind": "3"})
        self.assertEqual(reset.legacy_packages(log, Path("/other")), {})

    def test_reject_apt_side_effects(self):
        for output in ("Purg socat\nPurg other\n", "Inst socat\n", "Remv socat\n", ""):
            with patch.object(reset, "read", return_value=output), self.assertRaises(RuntimeError):
                reset.check_purge(["socat"])
        with patch.object(reset, "read", return_value="Purg socat [1]"):
            reset.check_purge(["socat"])
        with self.assertRaises(RuntimeError):
            reset.purge(["not-managed"])

    def test_preexisting_or_upgraded_packages_survive(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "packages").mkdir()
            for name in reset.PACKAGES:
                (d / "packages" / (name + ".deb")).touch()
            versions = {k: "1" for k in reset.PACKAGES}
            versions["socat"] = "2"
            with patch.object(reset.host, "DEPS", d), \
                 patch.object(reset, "package_versions", return_value=versions), \
                 patch.object(reset, "read", side_effect=lambda *cmd: cmd[-1].stem + " 1"):
                result = reset.plan_packages({"packages": ["conntrack"]})
                self.assertEqual(set(result), reset.PACKAGES - {"socat", "conntrack"})

    def test_path_and_mount_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tree = root / "tree"
            tree.mkdir()
            (root / "redirect").symlink_to(tree)
            with self.assertRaises(RuntimeError):
                reset.check_paths([root / "redirect" / "child"])
            with self.assertRaises(RuntimeError):
                reset.check_paths([tree], [tree / "volume"])
            with patch.object(reset, "KIT", tree / "nested"), self.assertRaises(RuntimeError):
                reset.check_paths([tree])

    def test_only_confirmed_sealos_success_may_continue(self):
        success = "succeeded in deleting current cluster\n"
        expected = "[FAIL] reset 后仍有残留： cilium_host\n"
        reset.reset_result(0, success)
        reset.reset_result(1, success + expected)
        for pair in ((1, expected), (1, success), (0, ""), (2, success + expected),
                     (1, success + "[FAIL] error"), (1, success + expected + "[FAIL] error")):
            with self.assertRaises(RuntimeError):
                reset.reset_result(*pair)

    def test_only_cluster_chains_are_removed(self):
        saved = ('*filter\n:INPUT ACCEPT [0:0]\n:CUSTOM - [0:0]\n:KUBE-X - [0:0]\n'
                 ':CILIUM_INPUT - [0:0]\n-A INPUT -j CUSTOM\n'
                 '-A INPUT -m comment --comment "hello world" -j KUBE-X\n'
                 '-A KUBE-X -j CILIUM_INPUT\nCOMMIT\n')
        items = list(network.chain_commands(saved))
        self.assertEqual(items[0], ("-t", "filter", "-D", "INPUT", "-m", "comment",
                                    "--comment", "hello world", "-j", "KUBE-X"))
        self.assertEqual([c[2] for c in items], ["-D", "-F", "-F", "-X", "-X"])
        self.assertTrue(all(c[-1] in ("KUBE-X", "CILIUM_INPUT") for c in items))

    def test_reject_foreign_ipvs_services(self):
        records = "IPVS\nheader\nheader\nTCP  0A600001:01BB rr\n  -> something\nTCP  C0A8070A:7580 rr\n"
        services = [{"spec": {"clusterIPs": ["10.96.0.1"], "ports": [
            {"port": 443, "protocol": "TCP", "nodePort": 30080}]}}]
        network.check_ipvs(records, services, {IP})
        for extra in ("UDP  0A600001:01BB rr\n", "FWM  123\n", "TCP  0A600101:01BB rr\n"):
            with self.assertRaises(RuntimeError):
                network.check_ipvs(records + extra, services, {IP})

    def test_reject_foreign_or_changed_tools(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            (p / "cilium-dbg").write_text("unverified binary")
            with self.assertRaises(RuntimeError):
                network.tools_env(p)


class Lifecycle(unittest.TestCase):
    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        self.args = SimpleNamespace(master_ip=IP, expect_cluster_uid=UID, plan=False,
                                    action="reinstall", allow_storage_loss=False)
        self.nodes = {IP: {"role": "master"}}
        self.journal = Path(ctx.enter_context(tempfile.TemporaryDirectory())) / "pending"
        ctx.enter_context(patch.object(reset, "JOURNAL", self.journal))
        ctx.enter_context(patch.object(cluster.rejoin, "KEY", self.journal.parent / "test-key"))
        self.guard = ctx.enter_context(patch.object(cluster, "guard", return_value=(UID, self.nodes)))
        self.get = ctx.enter_context(patch.object(cluster, "get", return_value={"items": []}))
        self.execute = ctx.enter_context(patch.object(reset, "execute"))
        self.install = ctx.enter_context(patch.object(cluster, "install"))
        self.probe = ctx.enter_context(patch.object(cluster, "check_host"))

    def test_no_reset_on_host_failure(self):
        self.probe.side_effect = RuntimeError("不满足部署条件")
        with self.assertRaisesRegex(RuntimeError, "部署条件"):
            cluster.reset_or_reinstall(self.args)
        self.probe.assert_called_once_with(IP, "reinstall", live=True)
        self.execute.assert_not_called()
        self.install.assert_not_called()

    def test_wrong_or_missing_uid(self):
        for incorrect in ("", None, "wrong"):
            self.args.expect_cluster_uid = incorrect
            with self.assertRaises(RuntimeError):
                cluster.reset_or_reinstall(self.args)
        self.execute.assert_not_called()
        self.install.assert_not_called()

    def test_multiple_masters_or_workers(self):
        self.nodes["192.168.7.11"] = {"role": "worker"}
        with self.assertRaises(RuntimeError):
            cluster.reset_or_reinstall(self.args)
        self.execute.assert_not_called()

    def test_volumes_require_explicit_consent(self):
        self.get.return_value = {"items": [{}]}
        with self.assertRaises(RuntimeError):
            cluster.reset_or_reinstall(self.args)
        self.execute.assert_not_called()
        self.args.allow_storage_loss = True
        self.args.action = "reset"
        cluster.reset_or_reinstall(self.args)
        self.assertTrue(self.execute.call_args.args[-1])
        self.assertIn("--allow-storage-loss", reset.reset_command(IP, UID, True))
        self.assertNotIn("--allow-storage-loss", reset.reset_command(IP, UID, False))

    def test_plan_never_installs(self):
        self.args.plan, self.args.expect_cluster_uid = True, None
        cluster.reset_or_reinstall(self.args)
        self.execute.assert_called_once_with(IP, UID, [], True, False)
        self.install.assert_not_called()

    def test_reset_does_not_bootstrap(self):
        self.args.action = "reset"
        cluster.reset_or_reinstall(self.args)
        self.probe.assert_not_called()
        self.execute.assert_called_once_with(IP, UID, [], False, False)
        self.install.assert_not_called()

    def test_failed_cleanup_prevents_install(self):
        self.execute.side_effect = RuntimeError("not clean")
        with self.assertRaisesRegex(RuntimeError, "not clean"):
            cluster.reset_or_reinstall(self.args)
        self.install.assert_not_called()

    def test_reinstall_requires_new_uid(self):
        with self.assertRaisesRegex(RuntimeError, "UID 未改变"):
            cluster.reset_or_reinstall(self.args)
        self.install.assert_called_once_with(IP)

    def test_reset_install_verify_order(self):
        actions = []
        self.guard.side_effect = [(UID, self.nodes), ("new", self.nodes)]
        self.execute.side_effect = lambda *a: actions.append("reset")
        self.install.side_effect = lambda *a: actions.append("install")
        cluster.reset_or_reinstall(self.args)
        self.assertEqual(actions, ["reset", "install"])
        self.assertEqual(self.guard.call_count, 2)

    def test_pending_resume_never_repeats_sealos_reset(self):
        self.journal.mkdir()
        self.args.action = "reset"
        with patch.object(reset, "pending") as resume:
            cluster.reset_or_reinstall(self.args)
            resume.assert_called_once_with(IP, UID, False)
        self.execute.assert_not_called()
        self.install.assert_not_called()


if __name__ == "__main__":
    unittest.main()
