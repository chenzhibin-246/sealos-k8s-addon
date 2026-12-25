import hashlib
import io
from pathlib import Path
import subprocess as sp
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import offline as host
import cluster
import host_probe
import reset
import singlefile


class SealosProfile(unittest.TestCase):
    def test_fresh_probe_explains_failure_before_install(self):
        messages = []
        rows = [("FAIL", "swap", "已启用"), ("FAIL", "本机私网地址", "地址不在本机网卡")]
        with patch.object(host_probe, "collect", return_value={}), patch.object(host_probe, "evaluate", return_value=rows), \
                patch("builtins.print", side_effect=lambda s, **kw: messages.append(s)), \
                patch.object(host, "prepare") as prepare:
            with self.assertRaisesRegex(RuntimeError, "不满足部署条件"):
                cluster.install("192.168.7.10")
            prepare.assert_not_called()
        self.assertIn("swapon --show", "\n".join(messages))
        self.assertIn("ip -br -4 addr", "\n".join(messages))

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.version = "9.8.7-rc.1"
        self.archive = self.folder / ("sealos_" + self.version + "_linux_amd64.tar.gz")
        data = b"dummy-client-for-manifest-tests"
        with tarfile.open(self.archive, "w:gz") as tar:
            info = tarfile.TarInfo("sealos")
            info.mode, info.size = 0o755, len(data)
            tar.addfile(info, io.BytesIO(data))
        self.sha = host.digest(self.archive)
        self.binary_sha = hashlib.sha256(data).hexdigest()

    def test_default_and_explicit_pins(self):
        text, pins = singlefile.base_profile()
        self.assertIn(host.MANIFEST, pins)
        self.assertEqual(host.sealos_entry(text)[2], host.sealos_version())
        profile = singlefile.base_profile(self.archive, self.sha)
        self.assertNotIn(host.MANIFEST, profile[1])
        self.assertEqual(host.sealos_entry(profile[0]), (self.sha, "offline-bundle/bin/" + self.archive.name,
                                                        self.version))
        ns = {"__name__": "test"}
        exec(compile(singlefile.render(profile), "k8s.py", "exec"), ns)
        self.assertNotIn(self.version, singlefile.render(profile).decode())
        self.assertEqual(ns["FILES"]["base.pins"].splitlines(), profile[1])
        (self.folder / "SHA256SUMS").write_text(profile[0])
        with patch.object(host, "EMBEDDED", ns["FILES"]):
            self.assertEqual(host.sealos_version(self.folder), self.version)
            with self.assertRaisesRegex(RuntimeError, "清单不匹配"):
                host.sealos_version(ROOT / "sealos-k8s-offline")

    def test_invalid_replacement_fails_closed(self):
        for args in [(self.archive, None), (None, self.sha), (self.archive, "0"*64),
                     (self.archive.with_name("sealos_latest_linux_amd64.tar.gz"), self.sha)]:
            with self.subTest(args=args), self.assertRaises(RuntimeError):
                singlefile.base_profile(*args)
        with tarfile.open(self.archive, "w:gz") as tar:
            tar.addfile(tarfile.TarInfo("sealos"))
        with self.assertRaises(RuntimeError):
            singlefile.base_profile(self.archive, host.digest(self.archive))

    def test_cli_requires_correct_section_and_exact_version(self):
        with patch.object(host, "sealos_version", return_value=self.version):
            output = "KubernetesVersion:\n  gitVersion: v1.2.3\nSealosVersion:\n  gitVersion: v"+self.version+"\n"
            self.assertEqual(host.check_sealos_cli(output), self.version)
            for bad in (output + output, output.rstrip() + "2", output.replace("SealosVersion:", "Other:"),
                        "SealosVersion:\nOther:\n  gitVersion: " + self.version):
                with self.assertRaises(RuntimeError):
                    host.check_sealos_cli(bad)

    def test_manifest_rejected_if_missing_ambiguous_or_bad(self):
        line = self.sha + "  offline-bundle/bin/" + self.archive.name
        for text in ("", line+"\n"+line, line.replace("9.8.7", "9x8x7"),
                     line.replace("amd64", "arm64"), line.replace("bin/", "bin/../bin/")):
            with self.assertRaises(RuntimeError):
                host.sealos_entry(text)

    def test_reset_pin_derived_from_verified_client(self):
        content, pins = singlefile.base_profile(self.archive, self.sha)
        base = self.folder / "base"
        target = base / host.sealos_entry(content)[1]
        target.parent.mkdir(parents=True)
        target.write_bytes(self.archive.read_bytes())
        (base / "SHA256SUMS").write_text(content)
        with patch.object(host, "BASE", base), patch.object(host, "EMBEDDED", {"base.pins":pins[-1]}):
            self.assertEqual(reset.verified_tools()[reset.SEALOS_PATH], self.binary_sha)
            target.write_bytes(b"damaged")
            with self.assertRaises(RuntimeError):
                host.sealos_binary_sha()
            (base / "SHA256SUMS").write_text(content.replace(self.sha, host.digest(target)))
            with self.assertRaisesRegex(RuntimeError, "清单不匹配"):
                host.sealos_binary_sha()

    def test_shell_resolver_requires_unique_entry_and_valid_digest(self):
        manifest = self.folder / "SHA256SUMS"
        bundle = self.folder / "offline-bundle"
        line = self.sha + "  offline-bundle/bin/" + self.archive.name + "\n"
        (bundle / "bin").mkdir(parents=True)
        (bundle / "bin" / self.archive.name).write_bytes(self.archive.read_bytes())
        command = 'CHECK_HOST_LIB_ONLY=1; source "$1"; BUNDLE_DIR="$2"; resolve_sealos_archive; echo "$SEALOS_VERSION"'
        for content in (line, line*2, line.replace(self.sha, "0"*64), ""):
            manifest.write_text(content)
            result = sp.run(["bash", "-c", command, "bash", ROOT/"scripts/check-single-node-host.sh",
                             bundle], capture_output=True, text=True)
            if content == line:
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertEqual(result.stdout.strip(), self.version)
            else:
                self.assertNotEqual(result.returncode, 0)

    def test_overlay_cannot_silently_drop_client(self):
        run = sp.run([sys.executable, "-B", ROOT/"scripts/build-kit.py", "--overlay",
                      "--sealos-archive", self.archive, "--sealos-sha256", self.sha],
                     cwd=self.folder, text=True, capture_output=True)
        self.assertNotEqual(run.returncode, 0)
        self.assertIn("增量包和组件包不包含基础 CLI", run.stderr)
