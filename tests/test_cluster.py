import base64
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import cluster as c
import offline as h
import singlefile

ROOT = Path(__file__).resolve().parents[1]
IP = "192.168.7.10"
NODE = {"ip": IP, "machine": "1" * 32, "name": "master1", "role": "master", "ready": True}
HOSTS = """
spec:
  hosts:
  - ips:
    - 192.168.7.10:22
    roles:
    - master
    - amd64
  - ips:
    - 192.168.7.11:22
    - 192.168.7.12:22
    roles:
    - master
    - amd64
    ssh:
      user: root
  - ips:
    - 192.168.7.20:22
    roles:
    - node
    - amd64
  image:
  - """ + c.K8S_IMAGE + """
status:
  phase: ClusterSuccess
"""


class Safety(unittest.TestCase):
    def test_clusterfile(self):
        self.assertEqual(c.cluster_hosts(HOSTS),
                         {IP: "master", "192.168.7.11": "master",
                          "192.168.7.12": "master", "192.168.7.20": "worker"})
        for text in (HOSTS.replace("ClusterSuccess", "Failed"),
                     HOSTS.replace("192.168.7.12", IP), HOSTS.replace(":22", ":2022"),
                     HOSTS.replace("v1.33.6", "v1.34.0")):
            with self.assertRaises(RuntimeError):
                c.cluster_hosts(text)

    def test_guard_fails_before_mutation(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(c, "STATE", Path(temp)), \
             patch.object(c, "get", return_value={"metadata": {"uid": "another"}}), \
             patch.object(c, "run") as run:
            (Path(temp) / "cluster.uid").write_text("original")
            with self.assertRaisesRegex(RuntimeError, "UID"):
                c.guard(IP)
            run.assert_not_called()

    def test_ip_and_strict_ssh(self):
        self.assertIn("StrictHostKeyChecking=yes", c.ssh(IP, ["true"]))
        self.assertIn("IdentitiesOnly=yes", c.ssh(IP, ["true"]))
        for bad in ("1.1.1.1", "127.0.0.1", "100.64.0.1", "10.96.0.1", "::1",
                    "1.2.3.4;echo", "192.168.7.1,192.168.7.2"):
            with self.assertRaises((RuntimeError, ValueError)):
                h.ipv4(bad)

    def test_config_idempotence(self):
        base = "kind: KubeletConfiguration\n"
        enabled = base + "serverTLSBootstrap: true\n"
        self.assertEqual(h.bootstrap_yaml(base + 'tlsCertFile: ""\n'),
                         base + 'tlsCertFile: ""\nserverTLSBootstrap: true\n')
        for cfg in (base, enabled, base + "serverTLSBootstrap: false\n"):
            self.assertEqual(h.bootstrap_yaml(cfg), enabled)
        for cfg in (base + "tlsCertFile: /custom\n", enabled * 2, "kind: Other\n",
                    enabled + "serverTLSBootstrap: false\n"):
            with self.assertRaises(RuntimeError):
                h.bootstrap_yaml(cfg)

    def test_file_integrity(self):
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "packages").mkdir()
            (folder / "HOST-OS.txt").write_text("ubuntu\n22.04\nx86_64\n")
            package = folder / "packages/x.deb"
            package.write_bytes(b"one")
            files = ["HOST-OS.txt", "packages/x.deb"]
            manifest = folder / "SHA256SUMS"
            manifest.write_text("".join(f"{h.digest(folder / f)}  {f}\n" for f in files))
            self.assertEqual(h.verify_files(folder, host=True), files)
            unlisted = folder / "packages/other.deb"
            unlisted.touch()
            with self.assertRaises(RuntimeError):
                h.verify_files(folder, host=True)
            unlisted.unlink()
            package.write_bytes(b"two")
            with self.assertRaises(RuntimeError):
                h.verify_files(folder, host=True)
            manifest.write_text("0" * 64 + "  ../other\n")
            with self.assertRaises(RuntimeError):
                h.verify_files(folder, host=True)

    def test_restore_bootstrap_ports_after_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            ports = Path(tmp) / "ip_local_reserved_ports"
            for old in ["", "8000,10000-10010"]:
                ports.write_text(old + "\n")
                with patch.object(h, "Path", return_value=ports), self.assertRaisesRegex(ValueError, "test"):
                    with h.reserve_bootstrap_ports():
                        self.assertIn("10248-10250", ports.read_text())
                        self.assertIn(old, ports.read_text())
                        raise ValueError("test")
                self.assertEqual(ports.read_text(), old + "\n")

    def test_private_apt_cache_uses_deb_metadata_and_is_removed(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(h, "DEPS", Path(tmp)):
            deps = Path(tmp)
            (deps / "packages").mkdir()
            files = ["HOST-OS.txt", "packages/local.deb"]
            for name in files:
                (deps / name).write_bytes(b"verified")
            (deps / "SHA256SUMS").write_text("".join(
                f"{h.digest(deps / name)}  {name}\n" for name in files))
            caches = []
            def inspect(*cmd, env):
                self.assertIn("--install", cmd)
                config = Path(env["APT_CONFIG"]).read_text()
                cache = Path(config.split('"')[1])
                caches.append(cache)
                self.assertTrue((cache / "partial").is_dir())
                self.assertEqual((cache / "libnfsidmap1_1%3a2.6.1-1ubuntu1.2_amd64.deb").read_bytes(),
                                 b"verified")
                raise subprocess.CalledProcessError(1, cmd)
            tempdir = tempfile.TemporaryDirectory
            with patch.object(h.tempfile, "TemporaryDirectory", side_effect=lambda **kw: tempdir(dir=tmp)), \
                 patch.object(h, "read", return_value="libnfsidmap1_1:2.6.1-1ubuntu1.2_amd64"), \
                 patch.object(h, "run", side_effect=inspect) as run:
                with self.assertRaises(subprocess.CalledProcessError):
                    h.install_host_packages()
                self.assertFalse(caches[0].exists())
                (deps / files[1]).write_bytes(b"tampered")
                with self.assertRaisesRegex(RuntimeError, "摘要"):
                    h.install_host_packages()
                run.assert_called_once()

    def test_rpm_uses_checked_offline_transaction(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(h, "DEPS", Path(tmp)), \
             patch.object(h, "rpm_packages") as rpm:
            h.install_host_packages()
            rpm.assert_called_once_with(test=False)

    def test_pinned_v1_base_and_staged_script(self):
        source = ROOT / "scripts/check-single-node-host.sh"
        original = ROOT / "sealos-k8s-offline/SHA256SUMS"
        self.assertEqual(h.digest(original), h.MANIFEST)
        manifest, pins = singlefile.base_profile()
        self.assertIn(h.MANIFEST, pins)
        self.assertEqual(h.digest(source), manifest.split()[0])
        self.assertEqual(manifest.splitlines()[1:], original.read_text().splitlines()[1:])
        with patch.object(h, "CHECK", source):
            self.assertIn(c.CONTROLLER, h.image_refs())
        text = source.read_text()
        self.assertIn('--masters "$MASTER_IP"', text)
        self.assertNotIn("--single", text)

    def test_standalone_verify_uses_embedded_images_without_adjacent_scripts(self):
        checker = (ROOT / "scripts/check-single-node-host.sh").read_text()
        with tempfile.TemporaryDirectory() as tmp, patch.object(h, "CHECK", Path(tmp) / "absent"), \
                patch.object(h, "EMBEDDED", {"check-single-node-host.sh": checker}):
            self.assertIn(c.CONTROLLER, h.image_refs())
            self.assertEqual(len(h.image_refs(digests=True)), 3)
            h.CHECK.write_text("untrusted")
            self.assertEqual(len(h.image_refs()), 12)

    def test_cilium_import_uses_chart_repositories_and_checks_cri(self):
        with patch.object(h, "CHECK", ROOT / "scripts/check-single-node-host.sh"):
            refs = h.image_refs(digests=True)
            self.assertEqual(len(refs), 3)
            with patch.object(h, "read", side_effect=lambda *a, **kw: json.dumps(
                    {"status": {"repoDigests": [a[-1]]}})) as inspect, patch.object(h, "run") as run:
                h.import_cilium()
                self.assertEqual({x.args for x in inspect.call_args_list},
                                 {("crictl", "inspecti", ref) for ref in refs})
                self.assertEqual({x.args for x in run.call_args_list}, {
                    ("ctr", "-n", "k8s.io", "images", "import", "--base-name", repo, "--digests",
                     h.BUNDLE / "images" / (name + ".tar"))
                    for name, repo in h.CILIUM_REPOS.items()})
            tags = h.image_refs()
            self.assertEqual(len(tags), 12)
            with patch.object(h, "read", return_value="\n".join(tags)):
                with self.assertRaisesRegex(RuntimeError, "@sha256"):
                    h.check_images()
            with patch.object(h, "read", return_value="\n".join(tags | refs)):
                h.check_images()

    def test_runner_output_modes(self):
        self.assertEqual(h.read(sys.executable, "-c", "print(12)"), "12")
        h.run(sys.executable, "-c", "print(12)", stdout=subprocess.DEVNULL)

    def test_sealos_log_filter_and_exit_code(self):
        with io.StringIO() as log, redirect_stdout(log):
            with self.assertRaises(subprocess.CalledProcessError) as failure:
                h.run(sys.executable, "-c",
                      "import sys\nprint('started')\nprint('kubeadm join 192.168.7.10')\n"
                      "print('--token abcdef.1234567890abcdef',file=sys.stderr)\n"
                      "print('--certificate-key ' + 'a' * 64)\nprint('failed')\nsys.exit(23)",
                      sealos_log=True)
            self.assertEqual(failure.exception.returncode, 23)
            self.assertEqual(log.getvalue(), "started\nfailed\n")

    def test_smoke_cleans_up_on_failure(self):
        with patch.object(c, "kube", side_effect=["ok", RuntimeError("failed")]), \
             patch.object(c, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "failed"):
                c.smoke(IP, {IP: NODE}, IP)
            self.assertEqual(run.call_args.args[:3], ("kubectl", "delete", "namespace"))
            self.assertTrue(run.call_args.args[3].startswith("sealos-test-"))


class Certificate(unittest.TestCase):
    def setUp(self):
        self.spec = {"username": "system:node:master1", "groups": ["system:nodes", "system:authenticated"],
                     "usages": ["digital signature", "server auth"],
                     "signerName": "kubernetes.io/kubelet-serving",
                     "request": base64.b64encode(b"test").decode()}
        self.csr = {"metadata": {"uid": "abc", "resourceVersion": "42", "name": "csr-ok"},
                    "spec": self.spec}
        self.output = ("subject=CN=system:node:master1,O=system:nodes\nRequested Extensions:\n"
                       "   X509v3 Subject Alternative Name: \n    DNS:master1, IP Address:" + IP +
                       "\nSignature Algorithm: ecdsa-with-SHA256")

    def validate(self, output, signature=b"verify OK"):
        with patch.object(c.sp, "run", return_value=subprocess.CompletedProcess(
                [], 0, stdout=output.encode(), stderr=signature)):
            c.validate_csr(self.csr, NODE)

    def test_csr(self):
        self.validate(self.output)
        for bad in (self.output.replace(IP, IP + ", DNS:extra"),
                    self.output.replace("master1", "other"), self.output.replace(IP, "10.1.1.1"),
                    self.output.replace(IP, IP + "\n  X509v3 Basic Constraints: CA:TRUE")):
            with self.assertRaises(RuntimeError):
                self.validate(bad)
        with self.assertRaises(RuntimeError):
            self.validate(self.output, b"verify failure")
        for key, value in (("usages", ["client auth"]), ("signerName", "other"),
                           ("username", "system:node:boss"), ("groups", ["system:masters"])):
            with patch.dict(self.spec, {key: value}), self.assertRaises(RuntimeError):
                self.validate(self.output)
        self.csr["status"] = {"conditions": [{"type": "Denied"}]}
        with self.assertRaises(RuntimeError):
            self.validate(self.output)

    def test_approval_has_resource_version(self):
        with patch.object(c, "inventory", return_value={IP: NODE}), \
             patch.object(c, "tls_ready", side_effect=[False, True]), \
             patch.object(c, "validate_csr") as validate, \
             patch.object(c, "get", side_effect=[{"items": [self.csr]}, self.csr]), \
             patch.object(h.time, "sleep"), patch.object(c, "kube") as kube:
            c.serving(NODE)
            validate.assert_called_once()
            self.assertTrue(kube.call_args.args[2].endswith("/csr-ok/approval"))
            body = json.loads(kube.call_args.kwargs["input"])
            self.assertEqual(body["metadata"]["resourceVersion"], "42")
            self.assertEqual(body["status"]["conditions"][0]["type"], "Approved")

    def test_reject_ambiguous_csr(self):
        with patch.object(c, "inventory", return_value={IP: NODE}), \
             patch.object(c, "tls_ready", return_value=False), \
             patch.object(c, "get", return_value={"items": [self.csr, self.csr]}), \
             patch.object(c, "kube") as kube:
            with self.assertRaisesRegex(RuntimeError, "多个"):
                c.serving(NODE)
            kube.assert_not_called()


class Workflow(unittest.TestCase):
    def setUp(self):
        ctx = ExitStack()
        self.addCleanup(ctx.close)
        self.tmp = Path(ctx.enter_context(tempfile.TemporaryDirectory()))
        self.events = []
        ctx.enter_context(patch.object(h, "reserve_bootstrap_ports"))
        # Jammy has dpkg-query. A simulated install must not inspect the real
        # host's /root/.ssh, installed packages or kernel settings.
        self.baseline = ctx.enter_context(patch.object(c.reset, "baseline", return_value={"ip": IP}))
        key = self.tmp / "ssh"
        key.touch(mode=0o600)
        for name, val in {"STATE": self.tmp, "PENDING": self.tmp / "add.pending.json",
                          "KEY": key, "CLUSTER": self.tmp / "Clusterfile"}.items():
            ctx.enter_context(patch.object(c, name, val))
        c.CLUSTER.touch()
        self.probe = ctx.enter_context(patch.object(c, "check_host", side_effect=lambda *a, **kw:
                                                   self.events.append("host-check")))
        for module, funcs in ((h, ["clean_host", "files_to_send", "preflight", "prepare", "import_cilium"]),
                              (c, ["self_ssh", "install_helm", "ensure_bootstrap",
                                   "serving", "verify", "cleanup"])):
            for name in funcs:
                ctx.enter_context(patch.object(module, name, side_effect=lambda *a, n=name:
                                               self.events.append(n)))
        for action in ("preflight", "install"):
            ctx.enter_context(patch.object(c.k9s_tool, action, side_effect=lambda a=action:
                                           self.events.append("k9s-" + a)))
        for name, result in {"identity": NODE, "inventory": {IP: NODE},
                             "guard": ("uid1", {IP: NODE}),
                             "read": "SealosVersion:\n  gitVersion: " + h.sealos_version(),
                             "get": {"data": {"kubelet": "serverTLSBootstrap: true"}}}.items():
            ctx.enter_context(patch.object(c, name, return_value=result))
        ctx.enter_context(patch.object(c, "run", side_effect=lambda *a, **kw:
                                       self.events.append(a[2] if a[0] == "bash" else tuple(a))))
        ctx.enter_context(patch.object(c, "stage", side_effect=lambda m, n, f:
                                       n.update(name="node-" + n["ip"], machine="m-" + n["ip"])))
        ctx.enter_context(patch.object(c, "remote", side_effect=lambda n, m, act:
                                       self.events.append("remote-" + act)))

    def test_install_order(self):
        c.install(IP)
        self.baseline.assert_called_once_with(IP)
        self.assertEqual(json.loads((self.tmp / c.reset.ORIGIN.name).read_text()), {"ip": IP})
        self.assertEqual(self.events, ["host-check", "clean_host", "files_to_send", "k9s-preflight", "preflight", "prepare",
                         "self_ssh", "install-k8s", "install_helm", "k9s-install", "ensure_bootstrap",
                         "serving", "import_cilium", "install-addons", "verify"])
        self.assertFalse((self.tmp / "bootstrap.pending.json").exists())

    def test_check_no_writes(self):
        c.install(IP, check=True)
        self.baseline.assert_not_called()
        self.assertEqual(self.events, ["host-check", "clean_host", "files_to_send", "k9s-preflight", "preflight"])

    def test_missing_rocky_key_requires_pinned_profile_and_real_install_for_import(self):
        prefix = "host-profiles/rocky-9.0-x86_64/host-packages/SHA256SUMS"
        with patch.object(h, "ENTRY", self.tmp / "k8s.py"), \
                patch.object(c.official, "selected", return_value={"ref": c.K8S_IMAGE}), \
                patch.object(c.official, "addons", return_value={prefix: "pin"}), \
                patch.object(h, "digest", return_value="bad") as digest, \
                patch.object(h, "preflight", side_effect=h.MissingRockyKey("missing")), \
                patch("rocky.repair_key") as key, patch.object(h, "rpm_packages") as packages:
            with self.assertRaises(h.MissingRockyKey):
                c.install(IP)
            key.assert_not_called()
            digest.return_value = "pin"
            c.install(IP, check=True)
            key.assert_called_once_with(check_only=True)
            packages.assert_not_called()
            c.install(IP)
            key.assert_called_with(check_only=False)
            packages.assert_called_once_with(test=True)

    def test_unsuitable_host_cannot_install(self):
        self.probe.side_effect = RuntimeError("swap")
        with self.assertRaisesRegex(RuntimeError, "swap"):
            c.install(IP)
        self.assertEqual(self.events, [])

    def test_resume_existing_control_plane(self):
        (self.tmp / "bootstrap.pending.json").write_text(json.dumps(NODE))
        (self.tmp / "cluster.uid").write_text("uid1")
        c.install(IP, resume=True)
        self.assertNotIn("install-k8s", self.events)
        self.assertIn("install-addons", self.events)
        with self.assertRaises(RuntimeError):
            c.install(IP, resume=True)

    def test_reject_duplicate_and_reentered_join(self):
        for key in ("ip", "machine", "name"):
            who = {"ip": "192.168.7.11", "name": "second", "machine": "2" * 32}
            who[key] = NODE[key]
            with self.assertRaises(RuntimeError):
                c.validate_targets({IP: NODE}, [who], "worker")
        with self.assertRaises(RuntimeError):
            c.add(IP, [IP], "worker", False)
        c.PENDING.touch()
        with self.assertRaises(RuntimeError):
            c.add(IP, ["192.168.7.30"], "worker", False)
        self.assertEqual(self.events, [])

    def test_plan(self):
        c.add(IP, ["192.168.7.20"], "worker", True)
        self.assertNotIn("remote-prepare", self.events)
        self.assertIn("cleanup", self.events)
        self.assertFalse(c.PENDING.exists())

    def test_add_roles(self):
        with patch.object(c, "finish_add") as finish:
            for role, option, ips in (("master", "--masters", ["192.168.7.11", "192.168.7.12"]),
                                      ("worker", "--nodes", ["192.168.7.20"])):
                self.events.clear()
                c.add(IP, ips, role, False)
                self.assertEqual(self.events.count("remote-images"), len(ips))
                self.assertEqual(self.events.count("remote-prepare"), len(ips))
                cmd = next(e for e in self.events if isinstance(e, tuple) and e[:2] == ("sealos", "add"))
                self.assertEqual(cmd[4:6], (option, ",".join(ips)))
                self.assertNotIn("install-k8s", self.events)
                self.assertNotIn("install-addons", self.events)
                self.assertNotIn("k9s-install", self.events)
                self.assertEqual(json.loads(c.PENDING.read_text())["role"], role)
                c.PENDING.unlink()
            self.assertEqual(finish.call_count, 2)

    def test_temporary_image_error_retries_before_kubelet_without_replaying_sealos(self):
        def run_remote(node, master, action):
            self.events.append("remote-" + action)
            if action == "images" and self.events.count("remote-images") == 1:
                raise c.sp.CalledProcessError(75, "ssh")

        with patch.object(c, "remote", side_effect=run_remote), patch.object(c, "finish_add") as finish:
            c.add(IP, ["192.168.7.20"], "worker", False)
            finish.assert_called_once()
            self.assertEqual(self.events.count("remote-images"), 2)
            self.assertEqual(sum(isinstance(e, tuple) and e[:2] == ("sealos", "add")
                                 for e in self.events), 1)
            self.assertLess(self.events.index("remote-dns-start"), self.events.index("remote-images"))

    def test_other_image_errors_preserve_journal(self):
        def run_remote(node, master, action):
            if action == "images":
                raise c.sp.CalledProcessError(1, "ssh")

        with patch.object(c, "remote", side_effect=run_remote), patch.object(c, "finish_add") as finish:
            with self.assertRaises(c.sp.CalledProcessError):
                c.add(IP, ["192.168.7.20"], "worker", False)
            finish.assert_not_called()
            self.assertTrue(c.PENDING.is_file())

    def test_finish_requires_exact_node(self):
        job = {"uid": "uid1", "master": IP, "role": "worker", "targets": [NODE]}
        with self.assertRaises(RuntimeError):
            c.finish_add(IP, job, retry=True)
        self.assertEqual(self.events, [])


if __name__ == "__main__":
    unittest.main()
