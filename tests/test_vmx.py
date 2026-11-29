import os
import unittest

from helpers import Sandbox, run_main

import vmx

SAMPLE = ('.encoding = "UTF-8"\r\n'
          'config.version = "8"\r\n'
          'displayName = "test vm"\r\n'
          'guestOS = "ubuntu-64"\r\n'
          '# a comment VMware keeps\r\n'
          'RemoteDisplay.vnc.enabled = "FALSE"\r\n'
          'annotation = "line1|0Aline2 |22quoted|22"\r\n')


class Parsing(unittest.TestCase):
    def test_untouched_file_renders_byte_identical(self):
        with Sandbox() as sb:
            path = sb.write("a.vmx", SAMPLE)
            self.assertEqual(vmx.VmxFile(path).render(), SAMPLE.encode())

    def test_values_are_unescaped(self):
        with Sandbox() as sb:
            v = vmx.VmxFile(sb.write("a.vmx", SAMPLE))
            self.assertEqual(v.get("annotation"), 'line1\nline2 "quoted"')
            self.assertEqual(v.get("DISPLAYNAME"), "test vm")

    def test_set_replaces_any_case_and_drops_duplicates(self):
        with Sandbox() as sb:
            path = sb.write("a.vmx", SAMPLE + 'remotedisplay.vnc.ENABLED = "TRUE"\r\n')
            v = vmx.VmxFile(path)
            v.set("RemoteDisplay.vnc.enabled", "TRUE")
            v.save()
            text = sb.read("a.vmx").decode()
            self.assertEqual(text.lower().count("remotedisplay.vnc.enabled"), 1)
            self.assertIn('RemoteDisplay.vnc.enabled = "TRUE"\r\n', text)
            self.assertNotIn("\n\n", text.replace("\r\n", "\n").rstrip("\n"))

    def test_appended_line_uses_the_file_line_ending(self):
        with Sandbox() as sb:
            path = sb.write("a.vmx", SAMPLE.replace("\r\n", "\n"))
            v = vmx.VmxFile(path)
            v.set("memsize", "2048")
            v.save()
            data = sb.read("a.vmx")
            self.assertNotIn(b"\r", data)
            self.assertTrue(data.endswith(b'memsize = "2048"\n'))

    def test_special_characters_are_escaped_and_round_trip(self):
        with Sandbox() as sb:
            path = sb.write("a.vmx", SAMPLE)
            v = vmx.VmxFile(path)
            v.set("annotation", 'a "b" | c\nd')
            v.save()
            line = [l for l in sb.read("a.vmx").decode().splitlines()
                    if l.startswith("annotation")][0]
            self.assertEqual(line, 'annotation = "a |22b|22 |7C c|0Ad"')
            self.assertEqual(vmx.VmxFile(path).get("annotation"), 'a "b" | c\nd')

    def test_windows_paths_are_literal(self):
        with Sandbox() as sb:
            path = sb.write("a.vmx", SAMPLE)
            v = vmx.VmxFile(path)
            v.set("serial0.fileName", "\\\\.\\pipe\\vmlab")
            v.save()
            self.assertIn(b'serial0.fileName = "\\\\.\\pipe\\vmlab"', sb.read("a.vmx"))

    def test_cp1252_bytes_survive_an_edit(self):
        with Sandbox() as sb:
            raw = ('.encoding = "windows-1252"\r\nannotation = "caf\xe9"\r\n').encode("cp1252")
            path = sb.write("a.vmx", raw)
            v = vmx.VmxFile(path)
            v.set("memsize", "1024")
            v.save()
            self.assertIn(b'annotation = "caf\xe9"', sb.read("a.vmx"))

    def test_utf8_bom_is_kept(self):
        with Sandbox() as sb:
            path = sb.write("a.vmx", b"\xef\xbb\xbf" + SAMPLE.encode())
            v = vmx.VmxFile(path)
            v.set("memsize", "1024")
            v.save()
            self.assertTrue(sb.read("a.vmx").startswith(b"\xef\xbb\xbf.encoding"))

    def test_unset_with_prefix(self):
        with Sandbox() as sb:
            path = sb.write("a.vmx", SAMPLE + 'RemoteDisplay.vnc.port = "5951"\r\n')
            v = vmx.VmxFile(path)
            self.assertEqual(v.unset("remotedisplay.vnc.*"), 2)
            self.assertIsNone(v.get("RemoteDisplay.vnc.port"))

    def test_mixed_line_endings_are_flagged_then_normalized(self):
        with Sandbox() as sb:
            path = sb.write("a.vmx", SAMPLE + 'memsize = "512"\n')
            v = vmx.VmxFile(path)
            self.assertTrue(any("mixed" in m for _lvl, m in vmx.check_vmx(v)))
            v.set("numvcpus", "2")
            v.save()
            data = sb.read("a.vmx")
            self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))


class Check(unittest.TestCase):
    def findings(self, sb, text):
        return vmx.check_vmx(vmx.VmxFile(sb.write("c.vmx", text)))

    def test_duplicate_key_is_an_error(self):
        with Sandbox() as sb:
            f = self.findings(sb, SAMPLE + 'remoteDisplay.vnc.enabled = "TRUE"\r\n')
            self.assertTrue(any(l == "ERROR" and "duplicate" in m for l, m in f))

    def test_e1000e_needs_pcie_root_ports(self):
        nic = ('ethernet0.present = "TRUE"\r\nethernet0.virtualDev = "e1000e"\r\n')
        with Sandbox() as sb:
            self.assertTrue(any(l == "ERROR" and "PCIe" in m
                                for l, m in self.findings(sb, SAMPLE + nic)))
            bridges = ('pciBridge4.present = "TRUE"\r\n'
                       'pciBridge4.virtualDev = "pcieRootPort"\r\n')
            self.assertFalse(any(l == "ERROR" for l, m
                                 in self.findings(sb, SAMPLE + nic + bridges)))

    def test_vnc_warnings(self):
        vnc = ('RemoteDisplay.vnc.enabled = "TRUE"\r\n'
               'RemoteDisplay.vnc.port = "5951"\r\n'
               'RemoteDisplay.vnc.password = "much-too-long"\r\n')
        with Sandbox() as sb:
            text = SAMPLE.replace('RemoteDisplay.vnc.enabled = "FALSE"\r\n', "") + vnc
            messages = " ".join(m for _l, m in self.findings(sb, text))
            self.assertIn("first 8", messages)
            self.assertIn("unencrypted", messages)

    def test_missing_iso_warns(self):
        cd = ('sata0.present = "TRUE"\r\nsata0:1.present = "TRUE"\r\n'
              'sata0:1.deviceType = "cdrom-image"\r\nsata0:1.fileName = "gone.iso"\r\n')
        with Sandbox() as sb:
            self.assertTrue(any("gone.iso" in m for _l, m in self.findings(sb, SAMPLE + cd)))

    def test_unbalanced_quote_is_an_error(self):
        with Sandbox() as sb:
            f = self.findings(sb, SAMPLE + 'displayName = "broken\r\n')
            self.assertTrue(any(l == "ERROR" and "quote" in m for l, m in f))

    def test_clean_file_passes(self):
        with Sandbox() as sb:
            code, out, _ = run_main(vmx, ["check", sb.write("ok.vmx", SAMPLE)])
            self.assertEqual(code, 0, out)


class Commands(unittest.TestCase):
    def test_vnc_generates_a_password_it_never_prints(self):
        with Sandbox() as sb:
            path = sb.write("v.vmx", SAMPLE)
            pw_file = sb.path("vnc-password.txt")
            code, out, err = run_main(vmx, ["vnc", path, "--port", "5951",
                                            "--generate-password", pw_file])
            self.assertEqual(code, 0, err)
            with open(pw_file) as fh:
                password = fh.read()
            self.assertEqual(len(password), 8)
            self.assertNotIn(password, out + err)
            v = vmx.VmxFile(path)
            self.assertEqual(v.get("RemoteDisplay.vnc.password"), password)
            self.assertEqual(v.get("RemoteDisplay.vnc.enabled"), "TRUE")
            self.assertEqual(v.get("RemoteDisplay.vnc.ip"), "127.0.0.1")
            text = sb.read("v.vmx").decode().lower()
            self.assertEqual(text.count("remotedisplay.vnc.enabled"), 1)
            self.assertFalse(any(l == "ERROR" for l, _m in vmx.check_vmx(v)))

    def test_vnc_refuses_a_password_vnc_would_truncate(self):
        with Sandbox() as sb:
            path = sb.write("v.vmx", SAMPLE)
            pw = sb.write("pw.txt", "123456789")
            code, _out, err = run_main(vmx, ["vnc", path, "--port", "5951",
                                             "--password-file", pw])
            self.assertEqual(code, 2)
            self.assertIn("8 bytes", err)
            self.assertEqual(sb.read("v.vmx"), SAMPLE.encode())

    def test_show_and_get_redact_secrets(self):
        with Sandbox() as sb:
            path = sb.write("s.vmx", SAMPLE + 'RemoteDisplay.vnc.password = "s3cret!x"\r\n')
            _code, out, _ = run_main(vmx, ["show", path])
            self.assertNotIn("s3cret!x", out)
            self.assertIn("<redacted>", out)
            _code, out, _ = run_main(vmx, ["get", path, "RemoteDisplay.vnc.password"])
            self.assertNotIn("s3cret!x", out)
            _code, out, _ = run_main(vmx, ["get", path, "RemoteDisplay.vnc.password",
                                           "--show-secrets"])
            self.assertIn("s3cret!x", out)

    def test_get_missing_key_exits_1(self):
        with Sandbox() as sb:
            code, _o, _e = run_main(vmx, ["get", sb.write("g.vmx", SAMPLE), "nope"])
            self.assertEqual(code, 1)

    def test_serial_file_then_pipe(self):
        with Sandbox() as sb:
            path = sb.write("s.vmx", SAMPLE)
            self.assertEqual(run_main(vmx, ["serial", path, "--file", "serial.log"])[0], 0)
            self.assertEqual(run_main(vmx, ["serial", path, "--pipe", "vmlab-com2"])[0], 0)
            v = vmx.VmxFile(path)
            self.assertEqual(v.get("serial0.fileType"), "file")
            self.assertEqual(v.get("serial1.fileType"), "pipe")
            self.assertEqual(v.get("serial1.pipe.endPoint"), "server")
            self.assertEqual(v.get("serial1.yieldOnMsrRead"), "TRUE")
            expected = "\\\\.\\pipe\\vmlab-com2" if os.name == "nt" else "/tmp/vmlab-com2"
            self.assertEqual(v.get("serial1.fileName"), expected)
            code, _o, err = run_main(vmx, ["serial", path, "--off"])
            self.assertEqual(code, 3)
            self.assertIn("--index", err)

    def test_cdrom_attach_uses_a_free_sata_slot(self):
        with Sandbox() as sb:
            path = sb.write("c.vmx", SAMPLE + 'sata0.present = "TRUE"\r\n'
                            'sata0:0.present = "TRUE"\r\nsata0:0.fileName = "disk.vmdk"\r\n')
            code, out, _ = run_main(vmx, ["cdrom", path, "--iso", "seed.iso"])
            self.assertEqual(code, 0)
            v = vmx.VmxFile(path)
            self.assertEqual(v.get("sata0:1.deviceType"), "cdrom-image")
            self.assertEqual(v.get("sata0:1.fileName"), "seed.iso")
            self.assertEqual(run_main(vmx, ["cdrom", path, "--eject"])[0], 0)
            self.assertEqual(vmx.VmxFile(path).get("sata0:1.present"), "FALSE")

    def test_isolate_with_no_network(self):
        with Sandbox() as sb:
            path = sb.write("i.vmx", SAMPLE + 'ethernet0.present = "TRUE"\r\n')
            self.assertEqual(run_main(vmx, ["isolate", path, "--no-network"])[0], 0)
            v = vmx.VmxFile(path)
            self.assertEqual(v.get("isolation.tools.copy.disable"), "TRUE")
            self.assertEqual(v.get("isolation.tools.hgfs.disable"), "TRUE")
            self.assertEqual(v.get("ethernet0.present"), "FALSE")

    def test_dry_run_writes_nothing(self):
        with Sandbox() as sb:
            path = sb.write("d.vmx", SAMPLE)
            code, out, _ = run_main(vmx, ["set", path, "memsize=4096", "--dry-run"])
            self.assertEqual(code, 0)
            self.assertIn("memsize", out)
            self.assertEqual(sb.read("d.vmx"), SAMPLE.encode())

    def test_set_rejects_a_bare_word(self):
        with Sandbox() as sb:
            code, _o, _e = run_main(vmx, ["set", sb.write("x.vmx", SAMPLE), "memsize"])
            self.assertEqual(code, 2)


class Guards(unittest.TestCase):
    def test_protected_vmx_is_refused_and_untouched(self):
        with Sandbox() as sb:
            path = sb.write("vm/p.vmx", SAMPLE)
            sb.protect(path)
            code, _o, err = run_main(vmx, ["set", path, "memsize=1"])
            self.assertEqual(code, 3)
            self.assertIn("protected", err)
            self.assertEqual(sb.read("vm/p.vmx"), SAMPLE.encode())

    def test_protected_folder_covers_the_vms_inside(self):
        with Sandbox() as sb:
            path = sb.write("mine/vm1/p.vmx", SAMPLE)
            sb.protect(sb.path("mine"))
            self.assertEqual(run_main(vmx, ["unset", path, "memsize"])[0], 3)

    def test_env_list_protects_too(self):
        with Sandbox() as sb:
            path = sb.write("e/p.vmx", SAMPLE)
            os.environ["VMWARE_PROTECTED_VMS"] = path
            self.assertEqual(run_main(vmx, ["set", path, "memsize=1"])[0], 3)

    def test_unreadable_protect_list_fails_closed(self):
        with Sandbox() as sb:
            path = sb.write("u/p.vmx", SAMPLE)
            os.makedirs(sb.protect_file)
            code, _o, err = run_main(vmx, ["set", path, "memsize=1"])
            self.assertEqual(code, 3)
            self.assertIn("cannot read", err)

    def test_lock_folder_needs_force(self):
        with Sandbox() as sb:
            path = sb.write("l/p.vmx", SAMPLE)
            os.makedirs(path + ".lck")
            self.assertEqual(run_main(vmx, ["set", path, "memsize=1"])[0], 3)
            self.assertEqual(run_main(vmx, ["set", path, "memsize=1", "--force"])[0], 0)

    def test_running_vm_is_refused_even_with_force(self):
        with Sandbox() as sb:
            path = sb.write("r/p.vmx", SAMPLE)
            sb.set_state(running=[path])
            code, _o, err = run_main(vmx, ["set", path, "memsize=1", "--force"])
            self.assertEqual(code, 3)
            self.assertIn("running", err)


if __name__ == "__main__":
    unittest.main()
