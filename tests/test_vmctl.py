import base64
import os
import unittest

from helpers import Sandbox, run_main

import vmctl

LINUX = '.encoding = "UTF-8"\nguestOS = "ubuntu-64"\nRemoteDisplay.vnc.enabled = "TRUE"\n' \
        'RemoteDisplay.vnc.port = "5951"\nRemoteDisplay.vnc.ip = "127.0.0.1"\n' \
        'serial0.present = "TRUE"\nserial0.fileName = "serial.log"\n'
WINDOWS = '.encoding = "UTF-8"\nguestOS = "windows9-64"\n'
PASSWORD = "Gu3st-Pa55word"


class VmctlCase(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox().__enter__()

    def tearDown(self):
        self.sb.__exit__(None, None, None)

    def vm(self, text=LINUX, name="vm1", running=True, creds=True):
        vmx = self.sb.write("%s/%s.vmx" % (name, name), text)
        if creds:
            self.sb.write("%s/guest-user.txt" % name, "lab\n")
            self.sb.write("%s/guest-password.txt" % name, PASSWORD + "\n")
        state = self.sb.state()
        if running:
            state.setdefault("running", []).append(vmx)
        state["credentials"] = ["lab", PASSWORD]
        self.sb.set_state(**state)
        return vmx

    def cli(self, *argv):
        return run_main(vmctl, list(argv))

    def runs(self):
        return self.sb.state().get("runs", [])


class Basics(VmctlCase):
    def test_doctor_lists_tools(self):
        code, out, _ = self.cli("doctor")
        self.assertEqual(code, 0)
        self.assertIn("fake_vmrun.py", out)
        self.assertIn("protected", out)

    def test_list_and_status(self):
        vmx = self.vm()
        self.sb.set_state(ip="192.168.102.20")
        code, out, _ = self.cli("list")
        self.assertIn("Total running VMs: 1", out)
        code, out, err = self.cli("status", vmx, "--json")
        self.assertEqual(code, 0, err)
        self.assertIn('"running": true', out)
        self.assertIn('"ip": "192.168.102.20"', out)
        self.assertIn("127.0.0.1:5951", out)

    def test_vm_folder_resolves_to_its_vmx(self):
        vmx = self.vm()
        code, out, _ = self.cli("status", os.path.dirname(vmx))
        self.assertEqual(code, 0)
        self.assertIn("vm1.vmx", out)

    def test_start_is_synchronous_and_idempotent(self):
        vmx = self.vm(running=False)
        self.assertEqual(self.cli("start", vmx)[0], 0)
        self.assertEqual(self.sb.calls()[-1][-2:], [vmx, "nogui"])
        code, out, _ = self.cli("start", vmx)
        self.assertIn("already running", out)

    def test_every_call_has_a_timeout(self):
        os.environ["FAKE_VMRUN_SLEEP"] = "5"
        code, _out, err = self.cli("--call-timeout", "1", "list")
        self.assertEqual(code, 2)
        self.assertIn("did not answer", err)

    def test_global_options_after_the_subcommand(self):
        os.environ["FAKE_VMRUN_SLEEP"] = "5"
        code, _out, err = self.cli("list", "--call-timeout", "1")
        self.assertEqual(code, 2)
        self.assertIn("did not answer within 1 s", err)
        del os.environ["FAKE_VMRUN_SLEEP"]
        vmx = self.vm()
        code, _o, err = self.cli("--call-timeout", "77", "status", vmx)
        self.assertEqual(code, 0, err)


class GuestRun(VmctlCase):
    def test_linux_bash_output_and_exit_code(self):
        vmx = self.vm()
        code, out, err = self.cli("run", vmx, "--", "echo hello\r\nexit 3")
        self.assertEqual(code, 3, err)
        self.assertEqual(out.strip(), "hello")
        self.assertIn("guest exit 3", err)
        interpreter, line = self.runs()[-1]
        self.assertEqual(interpreter, "/bin/bash")
        self.assertRegex(line, r"^bash /tmp/vmctl/\S+\.sh > /tmp/vmctl/\S+\.log 2>&1; rc=\$\?")
        deletes = [c for c in self.sb.calls() if "deleteFileInGuest" in c]
        self.assertEqual(len(deletes), 3)
        self.assertNotIn(PASSWORD, out + err)

    def test_script_is_pushed_with_unix_line_endings(self):
        vmx = self.vm()
        self.assertEqual(self.cli("run", vmx, "--keep", "--", "echo a\r\necho b")[0], 0)
        pushes = [c for c in self.sb.calls() if "CopyFileFromHostToGuest" in c]
        guest_path = pushes[-1][-1]
        with open(self.sb.guest_file(guest_path), "rb") as fh:
            self.assertEqual(fh.read(), b"echo a\necho b")

    def test_windows_powershell_goes_in_encoded(self):
        vmx = self.vm(WINDOWS, name="win")
        code, out, err = self.cli("run", vmx, "--keep", "--", "Write-Output hi")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.strip(), "hi")
        run = self.runs()[-1]
        self.assertEqual(run[0], vmctl.POWERSHELL)
        wrapper = base64.b64decode(run[run.index("-EncodedCommand") + 1]).decode("utf-16-le")
        self.assertIn("*> 'C:\\Windows\\Temp\\vmctl\\", wrapper)
        self.assertIn("Set-Content -LiteralPath", wrapper)
        pushed = [c for c in self.sb.calls() if "CopyFileFromHostToGuest" in c][-1][-1]
        with open(self.sb.guest_file(pushed), "rb") as fh:
            self.assertTrue(fh.read().startswith(b"\xef\xbb\xbfWrite-Output hi"))

    def test_options_after_the_vm_path_are_not_swallowed(self):
        vmx = self.vm(WINDOWS, name="win")
        code, _out, err = self.cli("run", vmx, "--shell", "cmd", "--timeout", "60",
                                   "--", "echo x")
        self.assertEqual(code, 0, err)
        pushed = [c for c in self.sb.calls() if "CopyFileFromHostToGuest" in c][-1][-1]
        self.assertTrue(pushed.endswith(".cmd"))

    def test_script_file_and_failure_exit(self):
        vmx = self.vm()
        script = self.sb.write("job.sh", "echo working\nexit 7\n")
        code, out, _ = self.cli("run", vmx, "--script-file", script)
        self.assertEqual((code, out.strip()), (7, "working"))

    def test_detach_uses_setsid_and_keeps_files(self):
        vmx = self.vm()
        code, out, _ = self.cli("run", vmx, "--detach", "--", "sleep 600")
        self.assertEqual(code, 0)
        self.assertIn("background", out)
        self.assertIn("setsid nohup", self.runs()[-1][1])
        self.assertFalse([c for c in self.sb.calls() if "deleteFileInGuest" in c])

    def test_sudo(self):
        vmx = self.vm()
        self.assertEqual(self.cli("run", vmx, "--sudo", "--", "id")[0], 0)
        self.assertTrue(self.runs()[-1][1].startswith("sudo -n bash "))

    def test_missing_credentials_exit_125(self):
        vmx = self.vm(creds=False)
        code, _out, err = self.cli("run", vmx, "--", "id")
        self.assertEqual(code, 125)
        self.assertIn("guest-password.txt", err)

    def test_tools_down_exit_125(self):
        vmx = self.vm()
        self.sb.set_state(tools="unknown")
        code, _out, err = self.cli("run", vmx, "--", "id")
        self.assertEqual(code, 125)
        self.assertIn("Tools", err)

    def test_password_is_scrubbed_from_vmrun_output(self):
        vmx = self.vm()
        os.environ["FAKE_VMRUN_LEAK"] = "1"
        try:
            self.sb.set_state(tools="unknown")
            code, out, err = self.cli("run", vmx, "--", "id")
        finally:
            del os.environ["FAKE_VMRUN_LEAK"]
        self.assertEqual(code, 125)
        self.assertNotIn(PASSWORD, out + err)
        self.assertIn("***", err)

    def test_output_the_console_cannot_encode_does_not_crash(self):
        import io
        import sys
        vmx = self.vm()
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="cp1252")
        saved = sys.stdout
        sys.stdout = stream
        try:
            code = vmctl.main(["run", vmx, "--", "echo check " + chr(0x2713) + " done"])
            stream.flush()
        finally:
            sys.stdout = saved
        self.assertEqual(code, 0)
        self.assertIn(b"check ? done", raw.getvalue())

    def test_evidence_folder(self):
        vmx = self.vm()
        ev = self.sb.path("evidence")
        self.assertEqual(self.cli("run", vmx, "--evidence", ev, "--", "echo e")[0], 0)
        names = sorted(os.listdir(ev))
        self.assertEqual(len(names), 3)
        self.assertTrue(any(n.endswith(".exit.txt") for n in names))


class Files(VmctlCase):
    def test_push_pull_round_trip_with_hash(self):
        vmx = self.vm()
        local = self.sb.write("payload.bin", b"\x00\x01payload")
        os.makedirs(self.sb.guest_file("/home/lab"))
        code, out, _ = self.cli("push", vmx, local, "/home/lab/payload.bin")
        self.assertEqual(code, 0)
        self.assertIn("sha256", out)
        back_dir = self.sb.path("back")
        os.makedirs(back_dir)
        code, out, _ = self.cli("pull", vmx, "/home/lab/payload.bin", back_dir)
        self.assertEqual(code, 0)
        with open(os.path.join(back_dir, "payload.bin"), "rb") as fh:
            self.assertEqual(fh.read(), b"\x00\x01payload")

    def test_exists(self):
        vmx = self.vm()
        os.makedirs(self.sb.guest_file("/etc"))
        self.assertEqual(self.cli("exists", vmx, "/etc")[1].strip(), "directory")
        self.assertEqual(self.cli("exists", vmx, "/nope")[0], 1)


class StateOps(VmctlCase):
    def test_wait_tools_needs_a_working_guest_operation(self):
        vmx = self.vm()
        self.assertEqual(self.cli("wait-tools", vmx, "--timeout", "1")[0], 0)
        self.sb.set_state(tools="unknown")
        code, out, _ = self.cli("wait-tools", vmx, "--timeout", "0.5", "--interval", "0.1")
        self.assertEqual(code, 1)
        self.assertIn("not ready", out)

    def test_snapshot_lifecycle(self):
        vmx = self.vm()
        self.assertEqual(self.cli("snapshot", vmx, "clean")[0], 0)
        self.assertIn("clean", self.cli("snapshots", vmx)[1])
        self.assertEqual(self.cli("revert", vmx, "clean")[0], 0)
        self.assertEqual(self.cli("delete-snapshot", vmx, "clean")[0], 0)
        self.assertEqual(self.cli("snapshot", vmx, "a/b")[0], 2)

    def test_guest_variables(self):
        vmx = self.vm()
        self.assertEqual(self.cli("var", "set", vmx, "stage", "ready")[0], 0)
        self.assertEqual(self.cli("var", "get", vmx, "stage")[1].strip(), "ready")

    def test_screenshot_prefers_vmcli_then_falls_back(self):
        vmx = self.vm()
        out_png = self.sb.path("s.png")
        code, out, _ = self.cli("screenshot", vmx, out_png)
        self.assertEqual(code, 0)
        self.assertIn("vmcli", out)
        os.remove(out_png)
        self.sb.set_state(vmcli_screenshot=False)
        code, out, _ = self.cli("screenshot", vmx, out_png)
        self.assertEqual(code, 0)
        self.assertIn("captureScreen", out)

    def test_memdump_suspends_converts_hashes_and_resumes(self):
        vmx = self.vm(WINDOWS, name="win")
        dumps = self.sb.path("dumps")
        code, out, err = self.cli("memdump", vmx, "--out", dumps, "--resume")
        self.assertEqual(code, 0, err)
        self.assertIn("memory.dmp", out)
        self.assertIn("sha256", out)
        self.assertIn("resumed", out)
        with open(os.path.join(self.sb.state_dir, "vdisk-calls.jsonl")) as fh:
            last = fh.read().splitlines()[-1]
        self.assertIn('"-W8"', last)
        self.assertIn(".vmem", last)

    def test_linked_clone_needs_a_snapshot(self):
        vmx = self.vm()
        code, _o, err = self.cli("clone", vmx, self.sb.path("c/c.vmx"), "linked")
        self.assertEqual(code, 2)
        self.assertIn("--snapshot", err)

    def test_clone_needs_the_source_off(self):
        vmx = self.vm()
        code, _o, err = self.cli("clone", vmx, self.sb.path("c/c.vmx"), "full")
        self.assertEqual(code, 2)
        self.assertIn("powered-off", err)
        self.cli("stop", vmx, "--hard")
        self.assertEqual(self.cli("clone", vmx, self.sb.path("c/c.vmx"), "full")[0], 0)


class Protection(VmctlCase):
    def test_protected_vm_is_refused_before_vmrun_runs(self):
        vmx = self.vm()
        self.sb.protect(os.path.dirname(vmx))
        before = len(self.sb.calls())
        for argv in (["status", vmx], ["start", vmx], ["stop", vmx, "--hard"],
                     ["run", vmx, "--", "id"], ["revert", vmx, "x"],
                     ["push", vmx, __file__, "/tmp/x"], ["memdump", vmx, "--out", "d"],
                     ["var", "get", vmx, "x"], ["screenshot", vmx, "x.png"]):
            with self.subTest(argv=argv):
                self.assertEqual(self.cli(*argv)[0], 3)
        self.assertEqual(len(self.sb.calls()), before)

    def test_double_dash_outside_run_is_rejected(self):
        self.assertEqual(self.cli("list", "--", "x")[0], 2)


if __name__ == "__main__":
    unittest.main()
