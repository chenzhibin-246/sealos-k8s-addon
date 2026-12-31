"""Rootless, local tests for the permanent Rocky NFS control path."""
from contextlib import ExitStack, redirect_stdout
import io
import os
from pathlib import Path
import subprocess as sp
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import nfs_rpc as rpc
import nfs_server as nfs
import storage_check

IP = "192.168.7.10"


class Helpers(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.mock = stack.enter_context
        self.stdout = self.mock(redirect_stdout(io.StringIO()))
        self.root = Path(self.mock(tempfile.TemporaryDirectory()))
        for name, path in {
            "PIPE": "pipe", "CLD": "pipe/nfsd/cld", "MOUNTINFO": "mountinfo",
            "CLIENTS": "clients", "PROC": "proc",
        }.items():
            self.mock(patch.object(rpc, name, self.root / path))
        rpc.CLIENTS.mkdir()
        rpc.PIPE.mkdir()
        self.mock(patch.object(rpc.disk, "trusted"))
        self.mock(patch.object(rpc.time, "sleep"))
        self.read = self.mock(patch.object(rpc, "read"))
        self.run = self.mock(patch.object(rpc, "run"))
        self.mount_row = f"32 23 0:50 / {rpc.PIPE} rw - rpc_pipefs sunrpc rw\n"
        rpc.MOUNTINFO.write_text(self.mount_row)
        self.data = {
            name: dict(Id=name, LoadState="loaded", ActiveState="active", Result="success",
                       SubState="running", MainPID="123")
            for name in rpc.UNITS
        }
        self.data[rpc.TARGET].update(SubState="active")
        self.data[rpc.MOUNT].update(SubState="mounted", Where=str(rpc.PIPE), Type="rpc_pipefs", What="sunrpc")
        self.read.side_effect = self.show

    def show(self, *argv, **kwargs):
        self.assertEqual(argv[:2], ("systemctl", "show"))
        self.assertEqual(argv[3:], rpc.UNITS)
        return "\n\n".join("\n".join(f"{k}={v}" for k, v in props.items())
                              for props in self.data.values())

    def channels(self):
        for subdir in ("nfs", "nfsd"):
            (rpc.PIPE / subdir).mkdir()
        fd = rpc.PROC / "123/fd"
        fd.mkdir(parents=True)
        os.mkfifo(rpc.CLD)
        (fd / "4").symlink_to(rpc.CLD)

    def test_preview_stale_target_and_restore_mount_before_helpers(self):
        self.data[rpc.MOUNT]["ActiveState"] = "inactive"
        self.data[rpc.TRACKER]["ActiveState"] = self.data[rpc.IDMAP]["ActiveState"] = "failed"
        rpc.MOUNTINFO.write_text("")
        rpc.plan(True)
        self.assertIn(rpc.MOUNT, self.stdout.getvalue())
        self.assertIn(rpc.TRACKER, self.stdout.getvalue())
        self.assertIn(rpc.IDMAP, self.stdout.getvalue())
        with self.assertRaisesRegex(RuntimeError, "依赖未就绪"):
            rpc.verify(IP)
        self.run.assert_not_called()
        started = []

        def start(*cmd, **kwargs):
            if cmd[:2] == ("systemctl", "start"):
                name = cmd[2]
                started.append(name)
                self.data[name]["ActiveState"] = "active"
                if name == rpc.MOUNT:
                    rpc.MOUNTINFO.write_text(self.mount_row)
                    self.channels()

        self.run.side_effect = start
        rpc.prepare()
        self.assertEqual(started, [rpc.MOUNT, rpc.TRACKER])
        rpc.finish(IP)
        self.assertEqual(started, [rpc.MOUNT, rpc.TRACKER, rpc.IDMAP])
        rpc.prepare()
        rpc.finish(IP)
        self.assertEqual(len(started), 3)
        self.assertFalse(any("restart" in str(c) for c in self.run.call_args_list))

    def test_clean_boot_starts_real_mount_and_target_before_tracker(self):
        for unit in rpc.UNITS:
            self.data[unit]["ActiveState"] = "inactive"
        rpc.MOUNTINFO.write_text("")
        self.run.side_effect = lambda *a, **k: rpc.MOUNTINFO.write_text(self.mount_row)
        rpc.prepare()
        self.assertEqual([c.args[2] for c in self.run.call_args_list], [rpc.MOUNT, rpc.TARGET, rpc.TRACKER])

    def test_broken_mount_and_unsafe_directories_fail_closed(self):
        for row in (self.mount_row.replace("rpc_pipefs", "tmpfs"),
                    self.mount_row.replace(" / ", " /subdir "), self.mount_row * 2, ""):
            rpc.MOUNTINFO.write_text(row)
            with self.subTest(row=row), self.assertRaises(RuntimeError):
                rpc.prepare()
        self.data[rpc.MOUNT]["ActiveState"] = "inactive"
        (rpc.PIPE / "user-file").touch()
        with self.assertRaisesRegex(RuntimeError, "空目录"):
            rpc.prepare()
        self.run.assert_not_called()
        (rpc.PIPE / "user-file").unlink()
        with self.assertRaisesRegex(RuntimeError, "启动后"):
            rpc.prepare()
        self.assertEqual(self.run.call_count, 1)

    def test_missing_masked_changing_or_redirected_unit_rejected(self):
        for field, value in (("LoadState", "masked"), ("LoadState", "not-found"),
                             ("ActiveState", "deactivating"), ("Where", "/other"),
                             ("Type", "xfs"), ("What", "/dev/vda")):
            with self.subTest(field=field, value=value), patch.dict(self.data[rpc.MOUNT], {field: value}):
                with self.assertRaises(RuntimeError):
                    rpc.prepare()
        self.run.assert_not_called()

    def test_helper_requires_running_process_and_success_result(self):
        for name in (rpc.TRACKER, rpc.IDMAP):
            for change in (dict(SubState="exited"), dict(MainPID="0"), dict(Result="exit-code")):
                with self.subTest(unit=name, props=change), patch.dict(self.data[name], change):
                    with self.assertRaisesRegex(RuntimeError, "进程状态"):
                        rpc.verify(IP)
        self.run.assert_not_called()

    def test_detect_late_tracker_exit_and_rpc_failure(self):
        self.channels()
        self.data[rpc.TRACKER]["ActiveState"] = "failed"
        with self.assertRaisesRegex(RuntimeError, rpc.TRACKER):
            rpc.finish(IP)
        self.data[rpc.TRACKER]["ActiveState"] = "active"
        self.run.side_effect = sp.TimeoutExpired("rpcinfo", 10)
        with self.assertRaisesRegex(RuntimeError, "RPC 探测失败"):
            rpc.verify(IP)
        self.assertEqual(self.run.call_args.args, ("rpcinfo", "-n", "2049", "-t", IP, "100003", "4"))

    def test_umh_fallback_and_stale_pipe_are_not_success(self):
        self.channels()
        rpc.verify(IP)
        (rpc.PROC / "123/fd/4").unlink()
        with self.assertRaisesRegex(RuntimeError, "未打开"):
            rpc.verify(IP)
        rpc.CLD.unlink()
        with self.assertRaisesRegex(RuntimeError, "缺少 nfsd/cld"):
            rpc.verify(IP)
        rpc.CLD.touch()
        with self.assertRaisesRegex(RuntimeError, "无效"):
            rpc.verify(IP)

    def test_permission_failure_is_not_evidence_of_a_missing_pipe(self):
        with patch.object(Path, "lstat", side_effect=PermissionError), self.assertRaises(PermissionError):
            rpc.missing_pipe()
        self.run.assert_not_called()

    def test_idle_blocks_active_client_local_mount_or_tcp_session(self):
        self.read.side_effect = None
        self.read.return_value = ""
        rpc.require_idle()
        (rpc.CLIENTS / "1").mkdir()
        with self.assertRaisesRegex(RuntimeError, "客户端"):
            rpc.require_idle()
        (rpc.CLIENTS / "1").rmdir()
        for fs in ("nfs", "nfs4"):
            rpc.MOUNTINFO.write_text(self.mount_row + f"42 3 0:46 / /mnt rw - {fs} remote:/path rw\n")
            with self.assertRaisesRegex(RuntimeError, "挂载"):
                rpc.require_idle()
        rpc.MOUNTINFO.write_text(self.mount_row)
        self.read.return_value = "0 0 192.168.7.10:2049 192.168.7.20:1023"
        with self.assertRaisesRegex(RuntimeError, "TCP"):
            rpc.require_idle()
        self.run.assert_not_called()

    def test_verify_only_inspects_managed_server(self):
        self.mock(patch.object(nfs, "UNIT", self.root / "managed.conf"))
        check = self.mock(patch.object(rpc, "verify"))
        self.mock(patch.object(nfs, "read", return_value=IP))
        service = self.mock(patch.object(nfs, "run"))
        nfs.verify_managed()
        check.assert_not_called()
        service.assert_not_called()
        nfs.UNIT.touch()
        with patch.object(nfs.disk, "contents", return_value=None), self.assertRaisesRegex(RuntimeError, "不完整"):
            nfs.verify_managed()
        with patch.object(nfs.disk, "contents", return_value="managed"):
            nfs.verify_managed()
        check.assert_called_once_with(IP)
        service.assert_called_once_with("systemctl", "is-active", "--quiet", "nfs-server", timeout=15)

    def test_container_mount_must_match_the_volume_protocol_and_access_mode(self):
        src = "192.168.7.10:/srv/test/pvc-1"
        report = f"{src} /proof nfs4 ro,vers=4.1,proto=tcp 0 0\nvalue"
        self.assertEqual(storage_check.mounted_marker(report, src, True), "value")
        for changed in ("value", report.replace("ro,", "rw,"), report.replace("4.1,", "4.2,"),
                        report.replace("nfs4", "ext4"), report.replace("pvc-1", "pvc-2")):
            with self.subTest(line=changed), self.assertRaisesRegex(RuntimeError, "实际"):
                storage_check.mounted_marker(changed, src, True)
