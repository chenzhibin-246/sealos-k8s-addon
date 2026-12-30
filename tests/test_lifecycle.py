"""Safety boundaries of split reset, key rotation and single-to-worker acceptance."""
import argparse
import base64
from contextlib import redirect_stderr
from hashlib import sha256
import io
import json
import os
from pathlib import Path
import subprocess as sp
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch, call

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import lifecycle as flow
import roundtrip as rt
import cluster as c
import offline as host
import rejoin
import singlefile

M, W = "10.5.0.5", "10.5.0.8"
CID, WID = "10000000-1111-2222-3333-123456789abc", "20000000-1111-2222-3333-123456789abc"
SPLIT = ["--master-ip", M, "--worker-ip", W, "--expect-cluster-uid", CID, "--expect-node-uid", WID,
         "--host-fingerprint", "SHA256:" + "B"*43]
LOCAL = SPLIT + ["--offline-dir", "/opt/packages", "--single-then-expand"]


class Local(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()

    def cli(self, *args):
        with patch.object(sys, "argv", ["k8s.py", *args, "--master-ip", M]):
            return c.cli()

    def test_entry_works_without_source_directory(self):
        path = self.root / "k8s.py"
        path.write_bytes(singlefile.render())
        for action, token in [("reset", "--offline-dir"), ("roundtrip", "--single-then-expand"),
                              ("add-worker", "--test-nfs"), ("add-master", "--isolate")]:
            result = sp.run([sys.executable, "-I", "-B", str(path), action, "--help"],
                            text=True, capture_output=True, cwd=self.root, check=True)
            self.assertIn(token, result.stdout)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_generated_verify_loads_lifecycle_without_external_files(self):
        # --help alone exits before verify imports its workflow.
        path = self.root / "k8s.py"
        path.write_bytes(singlefile.render())
        result = sp.run([sys.executable, "-I", "-B", str(path), "verify", "--test-nfs",
                         "--master-ip", M, "--worker-ip", M],
                        text=True, capture_output=True, cwd=self.root)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Master 与 Worker 不能相同", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(list(self.root.iterdir()), [path])

    def test_dangerous_flags_do_not_fall_through(self):
        with patch.object(rt, "launch") as launch, patch.object(host, "linux") as linux, redirect_stderr(io.StringIO()):
            for args in (("reset", "--offline-dir", "/opt/pkg"), ("reset", "--offline-dir", "/opt",
                          "--expect-cluster-uid", "invalid"), ("reset", "--run-dir", "/opt/reset"),
                         ("reset", "--off", "/opt/pkg", "--plan"),
                         ("add-worker", "--ips", W, "--test-nfs", "--basic"),
                         ("add-worker", "--ips", W, M, "--test-nfs"),
                         ("add-worker", "--ips", W, "--isolate", "--plan"),
                         ("add-worker", "--ips", W, "--isolate", "--run-dir", "relative"),
                         ("add-worker", "--ips", W, "--isolate", "--expect-cluster-uid", "bad")):
                with self.subTest(args=args), self.assertRaises((SystemExit,RuntimeError)):
                    self.cli(*args)
            launch.assert_not_called()
            linux.assert_not_called()

    def test_new_route_requires_local_media_and_explicit_flag(self):
        for flags in (SPLIT + ["--offline-dir", "/opt/pkg", "--plan"],
                      SPLIT + ["--split-release", "v1.8.1", "--single-then-expand"],
                      LOCAL + ["--source-on-worker"], LOCAL + ["--nfs-server", W],
                      LOCAL + ["--expect-node-uid", CID]):
            with self.subTest(args=flags), self.assertRaises(RuntimeError):
                rt.arguments(flags)
        for plan in (True,False):
            a = rt.arguments(LOCAL + (["--plan"] if plan else []))
            with patch.object(rt, "launch") as launch:
                flow.rehearse(a)
            self.assertEqual(launch.call_args.args[1],flow.Rehearsal)
            self.assertEqual("reset" in launch.call_args.args[2],not plan)
            self.assertTrue(a.isolate)

    def test_staged_reset_preserves_uid_guard_and_preview(self):
        for plan in (True,False):
            flags = ["--plan"] if plan else ["--expect-cluster-uid",CID]
            with patch.object(rt, "launch") as launch:
                self.cli("reset","--offline-dir","/opt/pkg",*flags)
            a,cls,order,title = launch.call_args.args
            self.assertEqual(cls,flow.SplitReset)
            self.assertEqual("reset" in order,not plan)
            self.assertTrue(a.check_only)
            self.assertEqual(a.expect_cluster_uid,None if plan else CID)
            self.assertFalse(a.allow_storage_loss)

    def test_stale_uid_or_multiple_members_block_reset(self):
        a = rt.arguments(LOCAL)
        a.allow_storage_loss = False
        job=flow.SplitReset(a,rt.Report(self.root,a,["preflight","cleanup"]))
        job.begin()
        with patch.object(host,"ENTRY",Path(__file__)),patch.object(flow,"protected_input"), \
                patch.object(flow,"read",return_value="ubuntu\n22.04\nx86_64"), \
                patch.object(flow.shutil,"disk_usage",return_value=Mock(free=12*1024**3)), \
                patch.object(c.reset,"JOURNAL",self.root/"absent"):
            for uid,nodes in [(WID,{M:{"role":"master"}}),(CID,{M:{"role":"master"},W:{"role":"worker"}})]:
                with patch.object(c,"guard",return_value=(uid,nodes)),self.assertRaises(RuntimeError):
                    job.preflight()

    def test_isolate_plan_and_expansion_roles(self):
        for action in ("add-worker","add-master"):
            with patch.object(rt,"launch") as launch:
                self.cli(action,"--ips",W,"--isolate")
                a,cls,stages,_=launch.call_args.args
                self.assertEqual((cls,a.ips),(flow.Expansion,[W]))
                self.assertIn("isolate",stages)
                self.assertIn(action,stages)
                self.assertNotIn("nfs",stages)
        with patch.object(rt,"launch") as launch:
            self.cli("add-worker","--ips",W,"--test-nfs")
            self.assertIn("nfs",launch.call_args.args[2])

    def test_archiver_allowlist(self):
        (self.root/"report.md").write_text("pass")
        (self.root/"identity").write_text("fake key")
        (self.root/"single").mkdir()
        (self.root/"single"/"state.json").write_text("{}")
        (self.root/"single"/"config").write_text("config")
        flow.bundle(self.root)
        with tarfile.open(self.root/"report.tar.gz") as t:
            self.assertEqual(t.getnames(),["report.md","single/state.json","SHA256SUMS"])
            self.assertIn(sha256(b"pass").hexdigest(),t.extractfile("SHA256SUMS").read().decode())

    def test_no_secret_in_archive(self):
        (self.root/"verify.log").write_text("-----BEGIN OPENSSH PRIVATE KEY-----")
        with self.assertRaises(RuntimeError):
            flow.bundle(self.root)
        self.assertFalse((self.root/"report.tar.gz.sha256").exists())

    def test_unsafe_child_path(self):
        for run in [self.root,self.root/".."/"elsewhere",self.root/"single/kit",self.root.parent/"outside"]:
            with self.assertRaises(RuntimeError):
                rt.subjob(Mock(root=self.root),argparse.Namespace(run_dir=run),Mock(),["cleanup"],"test")

    def test_boot_id_is_bounded(self):
        raw=(CID+"\n").encode()
        file=Mock()
        handle=io.BytesIO(raw)
        file.open.return_value=handle
        self.assertEqual(flow.boot_digest(file),sha256(CID.encode()).hexdigest())
        file.open.assert_called_once_with("rb",buffering=0)

    def test_join_hostname_only_removes_its_own_row(self):
        table = self.root/"hosts"
        table.write_text("127.0.0.1 localhost\n")
        who = {"ip": W, "name": "worker"}
        with patch.object(host, "KIT", Path("/var/tmp/sealos-join.1234567890")), \
                patch.object(os, "listxattr", return_value=[], create=True):
            host.join_hostname(who, True, table)
            self.assertIn(W+" worker # sealos-join.1234567890\n", table.read_text())
            with table.open("a") as f:
                f.write(M+" sealos.hub\n")
            host.join_hostname(who, False, table)
            self.assertEqual(table.read_text(), "127.0.0.1 localhost\n"+M+" sealos.hub\n")
            table.write_text(W+" worker # managed by ops\n")
            host.join_hostname(who, True, table)
            host.join_hostname(who, False, table)
            self.assertEqual(table.read_text(), W+" worker # managed by ops\n")

    def test_join_hostname_drift_is_not_overwritten(self):
        table = self.root/"hosts"
        table.write_text(M+" other # sealos-join.1234567890\n")
        who = {"ip": W, "name": "worker"}
        with patch.object(host, "KIT", Path("/var/tmp/sealos-join.1234567890")):
            for mode in [True,False]:
                with self.assertRaises(RuntimeError):
                    host.join_hostname(who,mode,table)
        self.assertEqual(table.read_text(),M+" other # sealos-join.1234567890\n")

    def test_control_plane_recreation_blocks_acceptance(self):
        nodes={M:dict(uid=WID,name="master",ready=True,role="master")}
        fake=Mock(return_value={"metadata":{"name":"master","uid":CID,"creationTimestamp":"date"},
                                "status":{"containerStatuses":[dict(ready=True,containerID="id",restartCount=0,
                                                                   state={"running":{"startedAt":"old"}})]}})
        def record(resource,*args):
            obj=fake()
            return dict(obj,metadata=dict(obj["metadata"],uid=WID if resource=="node" else CID))
        with patch.object(c,"guard",return_value=(CID,nodes)),patch.object(c,"get",side_effect=record), \
                patch.object(flow,"digest",return_value="stable"),patch.object(flow,"boot_digest",return_value="boot"):
            first=flow.snapshot(M,None,CID)
            self.assertEqual(len(first["proof"]),10)
            self.assertEqual(flow.snapshot(M,None,CID,first)["proof"],first["proof"])
            fake.return_value["status"]["containerStatuses"][0]["restartCount"]=1
            with self.assertRaisesRegex(RuntimeError,"容器状态"):
                flow.snapshot(M,None,CID,first)
            with self.assertRaisesRegex(RuntimeError,"UID"):
                flow.snapshot(M,None,WID)

    def test_live_sampling_never_replays_mutation(self):
        ref=dict(proof={"Master":{"uid":WID},"kube-system":{"uid":CID},
                        "kube-apiserver":{"name":"api","uid":"apiuid"}},nodes={M:dict(uid=WID)})
        def fetch(res,*args):
            return {"metadata":{"uid":CID if res=="ns" else "apiuid"}}
        with patch.object(c,"get",side_effect=fetch),patch.object(c,"inventory") as inv:
            inv.return_value={M:dict(uid=WID,ready=True)}
            audit=flow.Continuity(M,ref,self.root/"log")
            def mutation():
                inv.return_value[M]["uid"]="replaced"
            once=Mock(side_effect=mutation)
            with self.assertRaisesRegex(RuntimeError,"控制面"):
                audit.record(once)
            once.assert_called_once()
            once.reset_mock()
            with self.assertRaises(RuntimeError):
                audit.record(once)
            once.assert_not_called()
            self.assertEqual(len((self.root/"log").read_text().splitlines()),3)

    def test_inherited_guard_is_probed_not_overwritten(self):
        a=rt.arguments(LOCAL)
        job=rt.Workflow(a,rt.Report(self.root,a))
        parent=Mock(guards=[M])
        job.parent=parent
        job.guards=[M]
        job.guard(M,"on")
        job.guard(M,"probe")
        job.restore_guards()
        with self.assertRaises(RuntimeError):
            job.guard(W,"on")
        self.assertEqual(parent.guard.call_args_list,[call(M,"probe"),call(M,"probe")])

    def test_activation_failure_undoes_every_attempt_in_reverse(self):
        a=rt.arguments(LOCAL)
        a.action,a.ips,a.kit,a.test_nfs="add-worker",[W],self.root,True
        job=flow.Expansion(a,rt.Report(self.root,a,["isolate","cleanup"]))
        def guard(ip,op):
            if (ip,op)==(W,"on"):
                raise RuntimeError("refused")
        job.guard=Mock(side_effect=guard)
        with self.assertRaisesRegex(RuntimeError,"refused"):
            job.execute([job.isolate])
        self.assertEqual(job.guard.call_args_list[-2:],[call(W,"off"),call(M,"off")])
        self.assertEqual(json.loads((self.root/"state.json").read_bytes())["result"],"FAIL")

    def test_nfs_requires_actual_writer_reader_and_teardown(self):
        a=rt.arguments(LOCAL)
        a.action,a.ips,a.kit,a.test_nfs="add-worker",[W],self.root,True
        job=flow.Expansion(a,rt.Report(self.root,a))
        job.match=lambda:{M:dict(name="master"),W:dict(name="worker")}
        job.uid=CID
        job.prepare=lambda:{}
        end=" 随机标记一致 Succeeded exit=0 SHA256 "+"a"*64
        text=["NFS CSI Bound pvc-1","NFS CSI writer master"+end,
              "NFS CSI reader-0 worker"+end,"NFS backend empty","NFS fixture stopped, no mounts or listeners"]
        with patch.object(rt.Workflow,"nfs",return_value={}),patch.object(host,"run"),patch.object(flow.checks,"remote"):
            for i in range(len(text)):
                (self.root/"nfs.log").write_text("\n".join(text[:i]+text[i+1:]))
                with self.assertRaisesRegex(RuntimeError,"回收证明"):
                    job.nfs()
            for bad in [text[2].replace("exit=0","exit=1"), text[2][:-1]+"0"]:
                (self.root/"nfs.log").write_text("\n".join(text).replace(text[2],bad))
                with self.assertRaisesRegex(RuntimeError,"退出状态或标记"):
                    job.nfs()
            (self.root/"nfs.log").write_text("\n".join(text))
            job.nfs()
            self.assertTrue(json.loads((self.root/"nfs.json").read_text())["resources_reclaimed"])

    def test_standalone_nfs_verify_dispatch_without_mutation(self):
        with patch.object(host, "KIT", self.root / "kit"), \
                patch.object(rt, "launch") as launch, patch.object(c, "add") as add:
            self.cli("verify","--test-nfs","--worker-ip",W,"--run-dir",str(self.root/"job"))
            a, workflow, stages, _ = launch.call_args.args
            self.assertIs(workflow, flow.StorageVerification)
            self.assertEqual(stages, ["preflight","isolate","nfs","identity","cleanup"])
            self.assertTrue(a.isolate)
            self.assertEqual(a.ips, [W])
            add.assert_not_called()
        for extra in (["--test-nfs"], ["--worker-ip", W], ["--run-dir", str(self.root)],
                      ["--test-nfs","--worker-ip", W, "--nfs-server", W, "--nfs-share", "/export"]):
            with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                self.cli("verify", *extra)

    def test_prefer_bridge_for_recreated_master(self):
        job={"machine":"ab"*16,"expires":9999999999,"outside":"digest","retire":["original"]}
        with patch.object(rejoin,"location",return_value=self.root), patch.object(rejoin,"load",return_value=job), \
                patch.object(rejoin,"pair",return_value="new"),patch.object(rejoin,"read",return_value="256 new"), \
                patch.object(rejoin,"verify") as verify, patch.object(rejoin,"update") as change, \
                patch.object(rejoin,"inventory",return_value=dict(managed=["new"],outside="digest")), \
                patch.object(rejoin.shutil,"rmtree") as done:
            rejoin.consume(M,W,c.ssh)
            self.assertEqual([s.args[2] for s in verify.call_args_list],
                             [self.root/"identity", rejoin.KEY, rejoin.KEY])
            self.assertEqual([s.args[3] for s in change.call_args_list],["authorize", "prune"])
            done.assert_called_once_with(self.root)

    def test_recreated_master_requires_successful_login_before_pruning(self):
        job={"machine":"ab"*16,"expires":9999999999,"outside":"digest","retire":["original"]}
        with patch.object(rejoin,"location",return_value=self.root), patch.object(rejoin,"load",return_value=job), \
                patch.object(rejoin,"pair",return_value="new"),patch.object(rejoin,"read",return_value="256 new"), \
                patch.object(rejoin,"verify",side_effect=[None,RuntimeError("changed")]), \
                patch.object(rejoin,"update") as change, self.assertRaisesRegex(RuntimeError,"changed"):
            try:
                rejoin.consume(M,W,c.ssh)
            finally:
                self.assertEqual([s.args[3] for s in change.call_args_list],["authorize"])
                self.assertTrue(self.root.exists())

    def test_preview_cannot_reach_deletion(self):
        args=rt.arguments(LOCAL+["--plan"])
        job=flow.Rehearsal(args,rt.Report(self.root,args,["preflight","media","plan","cleanup"]))
        job.preflight,job.prepare_media,job.plan=Mock(return_value={}),Mock(return_value={}),Mock(return_value={})
        job.remove=Mock(side_effect=AssertionError)
        job.enable_guards=Mock(side_effect=AssertionError)
        job.run()
        job.remove.assert_not_called()
        job.enable_guards.assert_not_called()
        self.assertEqual(job.report.data["result"],"PASS")
        self.assertTrue((self.root/"report.tar.gz").exists())

    def test_failure_before_remove_does_not_run_reset(self):
        args=rt.arguments(LOCAL)
        with patch.object(rt,"launch") as launcher:
            flow.rehearse(args)
        job=flow.Rehearsal(args,rt.Report(self.root,args,launcher.call_args.args[2]))
        job.preflight=Mock(return_value={})
        job.prepare_media=Mock(side_effect=RuntimeError("bad checksum"))
        job.remove=Mock(side_effect=AssertionError)
        job.reset_master=Mock(side_effect=AssertionError)
        with self.assertRaisesRegex(RuntimeError,"bad checksum"):
            job.run()
        self.assertEqual(list(job.report.data["stages"]),["preflight","media","cleanup"])
        job.remove.assert_not_called()
        job.reset_master.assert_not_called()


class RealAuthorization(unittest.TestCase):
    """Run the exact embedded remote code, with disposable files and Ed25519-shaped public blobs."""
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.machine=self.root/"machine-id"
        self.machine.write_text("ab"*16)
        self.auth=self.root/"authorized_keys"
        self.code=rejoin.UPDATE.replace("/etc/machine-id",str(self.machine)).replace(
            "/root/.ssh/authorized_keys",str(self.auth)).replace("auth.stat().st_uid or","False or")
        def pub(i):
            raw=b"\x00\x00\x00\x0bssh-ed25519\x00\x00\x00\x20"+bytes([i])*32
            return "ssh-ed25519 "+base64.b64encode(raw).decode()+" sealos-default"
        prefix=f'from="{M}",no-agent-forwarding,no-X11-forwarding '
        self.old,self.stale,self.new=[prefix+pub(i) for i in (1,2,3)]
        self.bridge=f'from="{M}",restrict,expiry-time="20990101000000" '+pub(4)
        self.other="# retained\r\n"+pub(5)+"\n"+prefix.replace(M,W)+pub(6)+"\nssh-rsa OTHER cloud\n"
        self.auth.write_bytes((self.other+self.old+"\n"+self.stale+"\n").encode())
        self.auth.chmod(0o600)
        self.job=dict(ip=W,master=M,machine=self.machine.read_text(),retire=[])
    def op(self,mode,line=None,fail=False):
        run=sp.run([sys.executable,"-I","-B","-c",self.code],text=True,capture_output=True,
                   input=json.dumps(dict(self.job,mode=mode,line=line)))
        self.assertEqual(run.returncode!=0,fail,run.stderr)
        if not fail and mode=="inventory":
            return json.loads(run.stdout)
    def test_auto_rotation_matches_only_known_project_source(self):
        info=self.op("inventory")
        self.assertEqual(len(info["managed"]),2)
        self.assertEqual(info["outside"],sha256(self.other.encode()).hexdigest())
        self.job.update(retire=info["managed"],outside=info["outside"],bridge=self.bridge)
        self.op("stage",self.bridge)
        self.op("prune",self.new,True)
        self.op("authorize",self.new)
        self.op("prune",self.new)
        self.op("prune",self.new)
        self.assertEqual(self.auth.read_bytes(),(self.other+self.new+"\n").encode())
        self.assertEqual(len(self.op("inventory")["managed"]),1)
    def test_duplicate_matching_key_is_ambiguous(self):
        with self.auth.open("a") as f:f.write(self.old+"\n")
        self.op("inventory",fail=True)
    def test_account_changes_fail_closed(self):
        info=self.op("inventory")
        self.job.update(retire=info["managed"],outside=info["outside"],bridge=self.bridge)
        self.op("stage",self.bridge)
        self.op("authorize",self.new)
        with self.auth.open("a") as f:f.write("ssh-rsa OTHER-2 cloud-2\n")
        saved=self.auth.read_bytes()
        self.op("prune",self.new,True)
        self.assertEqual(self.auth.read_bytes(),saved)
    def test_failure_to_verify_new_key_preserves_bridge_and_old_keys(self):
        with patch.object(rejoin,"location",return_value=self.root),patch.object(rejoin,"load",return_value={
                "machine":"ab"*16,"expires":9999999999}),patch.object(rejoin,"pair",return_value="x"),\
             patch.object(rejoin,"verify",side_effect=[sp.CalledProcessError(255,[]),None,RuntimeError("failed")]),\
             patch.object(rejoin,"update") as change:
            with self.assertRaisesRegex(RuntimeError,"failed"):
                rejoin.consume(M,W,c.ssh)
            self.assertEqual([s.args[3] for s in change.call_args_list],["authorize"])
            self.assertTrue(self.root.exists())


if __name__=="__main__":
    unittest.main()
