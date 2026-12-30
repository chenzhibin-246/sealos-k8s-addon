import hashlib
import importlib.util
import io
from pathlib import Path
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import cluster
import k9s_tool as k9s
import offline
import removal

spec = importlib.util.spec_from_file_location("builder", ROOT / "scripts/build-kit.py")
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class K9sTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        archive = self.root / k9s.FILENAME
        self.target = self.root / "bin/k9s"
        self.payload = b"#!/bin/sh\nprintf 'Version              0.60.0\\n'\n"
        with tarfile.open(archive, "w:gz") as tar:
            info = tarfile.TarInfo("k9s")
            info.size = len(self.payload)
            tar.addfile(info, io.BytesIO(self.payload))
        config = patch.multiple(k9s, ARCHIVE=archive, ARCHIVE_SHA=offline.digest(archive),
                                TARGET=self.target,
                                BINARY_SHA=hashlib.sha256(self.payload).hexdigest())
        config.start()
        self.addCleanup(config.stop)
        which = patch.object(k9s.shutil, "which", return_value=None)
        which.start()
        self.addCleanup(which.stop)

    def test_install_idempotent(self):
        k9s.install()
        self.assertEqual(self.target.read_bytes(), self.payload)
        self.assertEqual(self.target.stat().st_mode & 0o777, 0o755)
        first = self.target.stat().st_ino
        k9s.install()
        self.assertEqual(self.target.stat().st_ino, first)

    def test_preflight_fails_on_modified_archive(self):
        k9s.ARCHIVE.write_bytes(b"bad")
        with self.assertRaisesRegex(RuntimeError, "SHA-256"):
            k9s.install()
        self.assertFalse(self.target.exists())

    def test_binary_check_before_execute(self):
        with patch.object(k9s, "BINARY_SHA", "0" * 64), patch.object(k9s, "read") as read:
            with self.assertRaisesRegex(RuntimeError, "二进制"):
                k9s.install()
            read.assert_not_called()
        self.assertFalse(self.target.exists())

    def test_explicit_replacement_makes_backup(self):
        self.target.parent.mkdir()
        self.target.write_bytes(b"previous")
        with self.assertRaisesRegex(RuntimeError, "replace"):
            k9s.install()
        self.assertEqual(self.target.read_bytes(), b"previous")
        k9s.install(replace=True)
        self.assertEqual(self.target.read_bytes(), self.payload)
        self.assertEqual(next(self.target.parent.glob("k9s.bak-*")).read_bytes(), b"previous")

    def test_old_binary_survives_failed_version_check(self):
        self.target.parent.mkdir()
        self.target.write_bytes(b"previous")
        with patch.object(k9s, "read", return_value="Version: v0.6.0"):
            with self.assertRaisesRegex(RuntimeError, "版本"):
                k9s.install(replace=True)
        self.assertEqual(self.target.read_bytes(), b"previous")

    def test_reject_symlink(self):
        self.target.parent.mkdir()
        self.target.symlink_to(k9s.ARCHIVE)
        with self.assertRaisesRegex(RuntimeError, "符号链接"):
            k9s.install(replace=True)

    def test_offline_build(self):
        with patch.object(builder.urllib.request, "urlopen") as urlopen:
            builder.prepare_k9s(self.root / "tools", k9s.ARCHIVE, False)
            self.assertEqual((self.root / "tools" / k9s.FILENAME).read_bytes(),
                             k9s.ARCHIVE.read_bytes())
            with self.assertRaisesRegex(RuntimeError, "download"):
                builder.prepare_k9s(self.root / "missing", None, False)
            urlopen.assert_not_called()

    def test_standalone_command_checks_cluster_without_initializing(self):
        ip = "192.168.7.10"
        argv = ["cluster.py", "install-k9s", "--master-ip", ip, "--replace"]
        with patch.object(sys, "argv", argv), patch.object(offline, "linux"), \
             patch.object(removal, "JOURNAL", self.root / "remove.pending.json"), \
             patch.object(cluster.reset, "JOURNAL", self.root / "reset"), \
             patch.object(cluster, "open", return_value=(self.root / "lock").open("a")), \
             patch.object(cluster, "guard") as guard, patch.object(cluster, "install") as init, \
             patch.object(k9s, "install") as install:
            cluster.cli()
            guard.assert_called_once_with(ip)
            init.assert_not_called()
            install.assert_called_once_with(replace=True)


if __name__ == "__main__":
    unittest.main()
