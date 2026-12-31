from contextlib import nullcontext
import hashlib
import io
import os
import runpy
from pathlib import Path
import subprocess as sp
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import fresh
import offline as host
import rejoin
import roundtrip as rt
import split_release as media

M, W = "10.1.0.10", "10.1.0.11"
FP = "SHA256:" + "S" * 43
COMMON = ["--master-ip", M, "--worker-ip", W, "--host-fingerprint", FP]
RELEASE = ["--split-release", "v1.8.0"]
OLD = ["--expect-cluster-uid", "12345678-1111-2222-3333-123456789abc",
       "--expect-node-uid", "87654321-1111-2222-3333-123456789abc"]


class SplitRebuild(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.a = rt.arguments(COMMON + OLD + RELEASE)
        self.job = fresh.Rebuild(self.a, rt.Report(self.root, self.a, fresh.STAGES))

    def test_actual_version_subprocess_cannot_pollute_home(self):
        exe = b'#!/bin/sh\nmkdir -p "$HOME/.sealos/logs"\nprintf "SealosVersion:\\n  gitVersion: 5.9.3\\n"\n'
        path = self.root / "offline-bundle/bin/sealos_5.9.3_linux_amd64.tar.gz"
        path.parent.mkdir(parents=True)
        with tarfile.open(path, "w:gz") as archive:
            member = tarfile.TarInfo("sealos")
            member.mode = 0o755
            member.size = len(exe)
            archive.addfile(member, io.BytesIO(exe))
        manifest = host.digest(path) + "  " + path.relative_to(self.root).as_posix()
        cli = self.root / "sealos"
        cli.write_bytes(exe)
        cli.chmod(0o700)
        with patch.object(host, "trusted_manifest", return_value=manifest), \
                patch.dict(os.environ, HOME=str(self.root), PATH=str(self.root)+":"+os.environ["PATH"]):
            sha = host.sealos_binary_sha(check_version=True, base=self.root)
            self.assertEqual(sha, host.digest(cli))
            self.assertFalse((self.root / ".sealos").exists())
            state = self.root / ".sealos/default"
            state.mkdir(parents=True)
            host.sealos_binary_sha(check_version=True, base=self.root)
            self.assertTrue(state.is_dir())

    def test_split_dispatch_is_distinct_from_destructive_mode(self):
        self.assertTrue(self.a.isolate and self.a.separate)
        self.assertIsNone(self.a.bootstrap_key)
        self.assertEqual(len(fresh.STAGES), 15)
        self.assertEqual(self.job.report.data["mode"], "split-roundtrip")
        a = fresh.arguments(COMMON + RELEASE + ["--source-on-worker", "--bootstrap-key", "/root/key"])
        self.assertTrue(a.source_on_worker and a.isolate)
        self.assertFalse(hasattr(a, "expect_cluster_uid"))
        a = rt.arguments(COMMON + OLD + ["--offline-dir", "/opt/media"])
        self.assertFalse(a.split_release)

    def test_unsafe_combinations_rejected(self):
        for args in [COMMON[:-2] + OLD + RELEASE, COMMON + OLD + RELEASE + ["--sha256", "1"*64],
                     COMMON + OLD + ["--offline-dir", "/kit", "--source-on-worker"],
                     COMMON + OLD + ["--split-release", "../main"],
                     COMMON + OLD + ["--split-release", "v8.8.8"],
                     COMMON + OLD[:-1] + ["wrong"] + RELEASE]:
            with self.subTest(args=args), self.assertRaises(RuntimeError):
                rt.arguments(args)

    def test_master_authoritative_even_for_worker_sidecars(self):
        dest = self.root / "downloads"
        dest.mkdir()
        p = dest / "some.tar"
        p.write_bytes(b"correct")
        side = dest / "some.tar.sha256"
        original = host.digest(p)
        expected = {p.name: original}
        side.write_text(original + "  some.tar\n")
        media.verify(dest, expected)
        for change in ("name", "content", "both"):
            if change == "name":
                side.write_text(original + "  other.tar\n")
            else:
                p.write_bytes(b"wrong")
                side.write_text((original if change == "content" else host.digest(p)) + "  some.tar\n")
            with self.subTest(change=change), self.assertRaises(RuntimeError):
                media.verify(dest, expected)

    def test_manifest_does_not_downgrade_installer(self):
        catalog = media.pins("v1.8.0")
        self.assertEqual(len(catalog), 4)
        self.assertNotIn("k8s.py", catalog)
        sums = self.root / "SHA256SUMS"
        rows = (ROOT / "releases/v1.8.0/SHA256SUMS").read_text().splitlines()
        for bad in [rows[:-1], rows + rows[1:2], rows + ["a"*64+"  ../other"]]:
            sums.write_text("\n".join(bad))
            with self.assertRaises(RuntimeError):
                media.pins("v1.8.0", sums)

    def test_release_catalog_in_entry_contains_archives_only(self):
        files = runpy.run_path(str(ROOT / "k8s.py"))["FILES"]
        for tag in ("v1.8.0", "v1.8.1", "v1.9.0", "v1.10.0", "v1.10.1", "v1.11.0"):
            with self.subTest(tag=tag):
                published = media.pins(tag, ROOT / "releases" / tag / "SHA256SUMS")
                self.assertEqual(len(published), 4)
                self.assertNotIn("k8s.py", files["release/" + tag])
                with patch.object(host, "EMBEDDED", files):
                    self.assertEqual(media.pins(tag), published)
                    args = rt.arguments(COMMON + OLD + ["--split-release", tag])
                    self.assertTrue(args.separate and args.isolate)
                    inputs = COMMON + ["--split-release", tag, "--bootstrap-key", "/root/key"]
                    preflight = fresh.arguments(inputs + ["--check-only"])
                    self.assertEqual(preflight.split_release, tag)
                    self.assertTrue(preflight.check_only)
                    self.assertFalse(preflight.isolate)
                    self.assertTrue(fresh.arguments(inputs).isolate)

    def test_worker_transfer_over_real_pipes(self):
        src, dst = self.root / "worker", self.root / "master"
        src.mkdir()
        dst.mkdir()
        path = src / "a.tar"
        path.write_bytes(b"image")
        (src / "a.tar.sha256").write_text(host.digest(path)+"  a.tar")
        hashes = {"a.tar":host.digest(path)}
        ssh = lambda ip, cmd: list(map(str, cmd))
        media.receive(ssh, W, src, dst, hashes)
        media.verify(dst, hashes)
        path.unlink()
        path.symlink_to(dst / "a.tar")
        with self.assertRaises(sp.CalledProcessError):
            media.receive(ssh, W, src, self.root, hashes)

    def test_bad_download_and_bad_live_check_do_not_reach_reset(self):
        for stage in ("verify_live", "prepare_media"):
            self.job.verify_live = Mock()
            self.job.prepare_media = Mock()
            self.job.replace = Mock()
            getattr(self.job, stage).side_effect = RuntimeError("stop")
            with self.assertRaisesRegex(RuntimeError, "stop"):
                self.job.begin()
            self.job.replace.assert_not_called()

    def test_uid_or_workload_change_stops_before_remove(self):
        job = self.job
        job.command = Mock(return_value=self.a.expect_node_uid + " 已核实重加目标")
        job.original = {"old":True}
        job.guard = job.enable_guards = Mock()
        with patch.object(fresh.checks, "preflight", return_value={}), self.assertRaises(RuntimeError):
            job.replace()
        self.assertEqual([call.args[0] for call in job.command.call_args_list], ["remove-plan"])

    def test_bridge_only_for_known_worker_and_with_time_left(self):
        tmp = self.root / "staged"
        with patch.object(rejoin, "location", return_value=tmp), patch.object(rejoin, "load") as read:
            with self.assertRaises(RuntimeError):
                rejoin.for_fresh(M,W,None)
            self.assertIsNone(rejoin.for_fresh(M,W,self.root / "first"))
            tmp.mkdir()
            read.return_value = {"expires":time.time()+120}
            with self.assertRaises(RuntimeError):
                rejoin.for_fresh(M,W,None)
            read.return_value = {"expires":time.time()+7200}
            with self.assertRaises(RuntimeError):
                rejoin.for_fresh(M,W,self.root / "other")
            self.assertEqual(rejoin.for_fresh(M,W,None),read.return_value)

    def test_migrate_transport_before_pruning(self):
        job = self.job
        job.check_cluster = Mock()
        job.bridge = {"machine":"m"}
        job.second = {}
        job.worker_identity = Mock(return_value=job.second)
        job.a.bootstrap_key = self.root / "one-use"
        job.pin.touch()
        def consume(master, ip, ssh):
            self.assertIn(str(host.KEY), job.initial(W, ["true"]))
            self.assertIn(str(host.KEY), job.guard_ssh(W, ["true"], "off"))
        with patch.object(fresh.access, "bootstrap"), patch.object(rejoin, "verify"), \
                patch.object(rejoin, "load", return_value=job.bridge), \
                patch.object(rejoin, "consume", side_effect=consume) as prune:
            job.trust()
            prune.assert_called_once()

    def test_no_credential_pruning_if_new_key_cannot_connect(self):
        job = self.job
        job.check_cluster = Mock()
        job.bridge, job.second = {"machine":"m"}, {}
        job.worker_identity = Mock(return_value={})
        with patch.object(fresh.access, "bootstrap"), patch.object(rejoin, "verify", side_effect=RuntimeError), \
                patch.object(rejoin, "consume") as prune, self.assertRaises(RuntimeError):
            job.trust()
        prune.assert_not_called()

    def test_auto_detect_offline(self):
        with patch.object(media, "urlopen", side_effect=TimeoutError):
            self.assertFalse(media.online("v1.8.0"))

    def exercise_download(self, online, force=False, corrupt=False):
        # Run the download fan-out and the SSH sender in actual subprocesses.
        # Replace GitHub with deterministic byte strings and SSH with local exec.
        worker = self.root / "worker"
        worker.mkdir()
        stub = """
import hashlib,sys
from pathlib import Path
args = sys.argv
assert args[1] == 'download'
name = args[args.index('--asset') + 1]
payload = name.encode()
sha = hashlib.sha256(payload).hexdigest()
assert args[args.index('--sha256') + 1] == sha
Path(name).write_bytes(payload if not CORRUPT else b'changed')
Path(name + '.sha256').write_text(sha + '  ' + name + '\\n')
print('jobs', args[args.index('--jobs') + 1], flush=True)
"""
        entry = (self.root if online and not force else worker) / "k8s.py"
        entry.write_text(stub.replace("CORRUPT", repr(corrupt)))
        pins = {n: hashlib.sha256(n.encode()).hexdigest() for n in media.pins("v1.8.0")}
        self.a.source_on_worker = force
        self.a.jobs = 14

        def ssh(ip, command):
            self.assertEqual(ip, W)
            return list(map(str, command))

        with patch.object(media, "pins", return_value=pins), patch.object(host, "ENTRY", entry), \
                patch.object(media, "online", return_value=online) as probe, \
                patch.object(media, "staging", return_value=nullcontext(entry)) as stage:
            details = media.download(self.a, self.root, ssh)
            self.assertEqual(probe.call_count, int(not force))
            self.assertEqual(stage.call_count, int(not online or force))
        self.assertIn("Worker 下载" if force or not online else "Master 下载", details["分包来源"])
        self.assertEqual(self.a.offline_dir, self.root / "media")
        self.assertEqual(len(list(self.a.offline_dir.iterdir())), 8)
        lines = (self.root / "download.log").read_text().splitlines()
        self.assertEqual(sum(int(line.split()[-1]) for line in lines), self.a.jobs)

    def test_four_assets_fallback_and_copy(self):
        self.exercise_download(online=False)

    def test_master_online_no_worker_staging(self):
        self.exercise_download(online=True)

    def test_explicit_worker_avoids_public_probe_on_master(self):
        self.exercise_download(online=True, force=True)

    def test_corrupted_worker_bytes_do_not_select_media(self):
        with self.assertRaisesRegex(RuntimeError, "主机复验不通过"):
            self.exercise_download(online=False, corrupt=True)
        self.assertIsNone(self.a.offline_dir)

    def test_legacy_archive_still_requires_digest_and_nfs_choice(self):
        local = COMMON[:-2] + OLD + ["--archive", "/opt/sealos-kit-amd64.tar"]
        sha = ["--sha256", "1" * 64]
        for args in (local + sha, local + ["--test-nfs"]):
            with self.assertRaisesRegex(RuntimeError, "旧完整包"):
                rt.arguments(args)
        self.assertTrue(rt.arguments(local + sha + ["--test-nfs"]).test_nfs)

    def test_local_rebuild_pins_all_inputs_without_network(self):
        src = self.root / "local"
        src.mkdir()
        expected = {}
        for name in media.pins("v1.8.0"):
            (src / name).write_bytes(name.encode())
            expected[name] = host.digest(src / name)
            (src / (name + ".sha256")).write_text(expected[name] + "  " + name + "\n")
        self.job.a = rt.arguments(COMMON + OLD + ["--offline-dir", str(src)])
        with patch.object(media, "download") as download, patch.object(self.job, "archive",
                side_effect=RuntimeError("reached archive")):
            with self.assertRaisesRegex(RuntimeError, "reached archive"):
                self.job.prepare_media()
            download.assert_not_called()
        self.assertEqual(self.job.a.offline_dir, self.root / "media")
        for name in expected:
            (src / name).write_bytes(b"changed")
        media.verify(self.job.a.offline_dir, expected)

    def test_temporary_worker_directory_cleaned_after_exception(self):
        folder = "/var/tmp/sealos-media.aB12345678"
        entry = self.root / "k8s.py"
        entry.write_text("entry")
        ssh = Mock(side_effect=lambda ip, args: list(map(str, args)))
        output = [folder, str(6 * 1024**3), host.digest(entry) + "  k8s.py", ""]
        with patch.object(host, "ENTRY", entry), patch.object(media, "run"), \
                patch.object(media, "read", side_effect=output):
            with self.assertRaisesRegex(RuntimeError, "failed fetch"):
                with media.staging(W, ssh) as remote:
                    self.assertEqual(remote, Path(folder) / "k8s.py")
                    raise RuntimeError("failed fetch")
        cleanup = ssh.call_args.args[1]
        self.assertIn("shutil.rmtree", cleanup[-2])
        self.assertEqual(cleanup[-1], folder)

    def test_before_trust_restore_guard_can_use_bridge(self):
        path = self.root / "bridge"
        path.mkdir()
        (path / "identity").touch()
        with patch.object(rejoin, "location", return_value=path):
            self.assertIn(str(path / "identity"), self.job.guard_ssh(W, ["true"], "off"))
            self.assertIn(str(host.KEY), self.job.guard_ssh(W, ["true"], "probe-local"))

    def test_future_release_needs_independent_catalog(self):
        sums = self.root / "SHA256SUMS"
        sums.write_bytes((ROOT / "releases/v1.8.0/SHA256SUMS").read_bytes())
        self.assertEqual(media.pins("v1.8.0"), media.pins("v2.0.0", sums))
        sums.chmod(0o666)
        with self.assertRaises(RuntimeError):
            media.pins("v2.0.0", sums)
