from contextlib import ExitStack
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import unittest
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import offline as host
import rocky


class RockyKey(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.deps = Path(tmp.name).resolve()
        (self.deps / "HOST-OS.txt").write_text("rocky\n9.0\nx86_64\n")
        (self.deps / "packages").mkdir()
        for name in ["a", "b"]:
            (self.deps / "packages" / (name + ".rpm")).write_bytes(name.encode())
        (self.deps / "SHA256SUMS").write_text("".join(
            f"{host.digest(self.deps / n)}  {n}\n"
            for n in ["HOST-OS.txt", "packages/a.rpm", "packages/b.rpm"]))
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.patch = stack.enter_context
        self.patch(patch.object(host, "DEPS", self.deps))

    def test_no_repair_without_matching_explicit_missing_vendor_key(self):
        self.patch(patch.object(host, "read", side_effect=sp.CalledProcessError(1, "rpmkeys")))
        status = self.patch(patch.object(host.sp, "run"))
        msg = "Header RSA/SHA256 Signature, key ID 702D426D350D275D: NOKEY"
        for details in (msg + "\n SHA256 digest: BAD", msg.replace("350D275D", "12345678"), "unsigned"):
            status.return_value = sp.CompletedProcess([], 1, details)
            with self.assertRaises(RuntimeError) as exc:
                host.verify_rpm_signature(self.deps / "a.rpm")
            self.assertNotIsInstance(exc.exception, host.MissingRockyKey)
        status.return_value = sp.CompletedProcess([], 1, msg)
        with self.assertRaises(host.MissingRockyKey):
            host.verify_rpm_signature(self.deps / "a.rpm")

    def test_official_key_must_match_full_fingerprint_and_owner(self):
        key = self.patch(patch.object(rocky, "KEY"))
        key.resolve.return_value = key
        key.read_bytes.return_value = b"vendor"
        key.stat.return_value = Mock(st_size=6, st_mode=0o644, st_uid=0)
        key.parents = []
        self.patch(patch.object(rocky.shutil, "which", return_value="gpg"))
        read = self.patch(patch.object(rocky, "read"))
        keydata = "pub:-:\nfpr:::::::::" + rocky.FINGERPRINT + ":\n"
        for content in (keydata.replace("21CB", "FFFF"), keydata * 2, keydata.replace("pub:-:", "pub:r:")):
            read.side_effect = ["rocky-gpg-keys", "", content]
            with self.assertRaisesRegex(RuntimeError, "指纹"):
                rocky.checked_key(self.deps)
        read.side_effect = ["other-package"]
        with self.assertRaisesRegex(RuntimeError, "归属"):
            rocky.checked_key(self.deps)
        read.side_effect = ["rocky-gpg-keys", "changed"]
        with self.assertRaisesRegex(RuntimeError, "差异"):
            rocky.checked_key(self.deps)
        read.side_effect = ["rocky-gpg-keys", "", keydata]
        self.assertEqual(rocky.checked_key(self.deps).read_bytes(), b"vendor")

    def simulate_repair(self, bad=False, conflict=False, failed_transaction=False):
        events = []
        def read(*cmd):
            if cmd[0] == "sh":
                return "rocky 9.0"
            if cmd[0] == "rpm" and "gpg-pubkey*" in cmd:
                return "3228467c"
            if "--checksig" in cmd:
                self.assertIn("--dbpath", cmd)
                events.append(cmd[-1].name)
                return "unsigned" if bad and len(events) == 2 else "digests signatures OK"
            self.fail(cmd)
        def command(*cmd):
            if cmd[:2] == ("rpmkeys", "--import"):
                events.append("system")
            else:
                self.assertIn("--dbpath", cmd)
        def inventory(root, candidate, pending, snapshot):
            self.assertEqual(len(pending), 2)
            events.append("simulation")
            if failed_transaction:
                raise sp.CalledProcessError(1, "rpm")
        self.patch(patch.object(rocky, "read", side_effect=read))
        self.patch(patch.object(rocky, "run", side_effect=command))
        self.patch(patch.object(rocky, "checked_key", return_value=self.deps / "key"))
        self.patch(patch.object(rocky, "test_inventory", side_effect=inventory))
        self.queries = self.patch(patch.object(host, "read",
                                 side_effect=["a 0:0" if conflict else "", "a 0:1", "b 0:1", ""]))
        return events

    def test_import_only_after_every_signature_and_inventory_simulation(self):
        events = self.simulate_repair()
        rocky.repair_key()
        self.assertEqual(events, ["a.rpm", "b.rpm", "simulation", "system"])
        for query in self.queries.call_args_list[1:3]:
            self.assertEqual(query.args[1], "--dbpath")
            self.assertEqual(query.args[2].name, "vendor-only")

    def test_read_only_preflight_simulates_all_signatures_without_system_import(self):
        events = self.simulate_repair()
        rocky.repair_key(check_only=True)
        self.assertEqual(events, ["a.rpm", "b.rpm", "simulation"])

    def test_rpmdb_changed_during_simulation(self):
        events = self.simulate_repair()
        self.queries.side_effect = ["", "a 0:1", "b 0:1", "changed 0:1"]
        with self.assertRaisesRegex(RuntimeError, "清单变化"):
            rocky.repair_key()
        self.assertNotIn("system", events)

    def test_bad_second_signature_never_changes_system(self):
        events = self.simulate_repair(bad=True)
        with self.assertRaisesRegex(RuntimeError, "独立验签"):
            rocky.repair_key()
        self.assertEqual(events, ["a.rpm", "b.rpm"])

    def test_package_replacement_never_changes_system(self):
        events = self.simulate_repair(conflict=True)
        with self.assertRaisesRegex(RuntimeError, "替换"):
            rocky.repair_key()
        self.assertNotIn("system", events)

    def test_inventory_failure_never_changes_system(self):
        events = self.simulate_repair(failed_transaction=True)
        with self.assertRaises(sp.CalledProcessError):
            rocky.repair_key()
        self.assertNotIn("system", events)

    def test_offline_test_repeats_after_repair_only_for_fresh_worker(self):
        for name in ["identity", "clean_host", "sealos_binary_sha", "host_check", "resolver", "run"]:
            self.patch(patch.object(host, name))
        self.patch(patch.object(host.socket, "create_connection"))
        self.patch(patch.object(host, "DNS_DROPIN", self.deps / "unused"))
        fix = self.patch(patch.object(rocky, "repair_key"))
        packages = self.patch(patch.object(host, "rpm_packages"))
        worker, master = "192.168.7.20", "192.168.7.10"
        for endpoint, fresh, repair in ((master, True, False), (master, False, True), (None, True, True)):
            packages.side_effect = host.MissingRockyKey("NOKEY")
            with self.assertRaises(host.MissingRockyKey):
                host.preflight(worker, endpoint, fresh=fresh, repair=repair)
        packages.side_effect = RuntimeError("bad signature")
        with self.assertRaisesRegex(RuntimeError, "bad signature"):
            host.preflight(worker, master, fresh=True, repair=True)
        fix.assert_not_called()
        packages.reset_mock()
        packages.side_effect = [host.MissingRockyKey("NOKEY"), None]
        host.preflight(worker, master, fresh=True, repair=True)
        fix.assert_called_once()
        self.assertEqual(packages.call_args_list, [call(test=True), call(test=True)])
