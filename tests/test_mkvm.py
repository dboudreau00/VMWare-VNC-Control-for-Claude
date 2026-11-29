import base64
import gzip
import json
import os
import unittest
import xml.etree.ElementTree as ET

from helpers import Sandbox, run_main

import mkmedia
import mkvm
import vmx

NS = {"u": "urn:schemas-microsoft-com:unattend"}


class Create(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox().__enter__()
        self.iso = self.sb.write("isos/installer.iso", b"\x00" * 4096)
        self.image = self.sb.write("isos/cloudimg.vmdk", b"# Disk DescriptorFile\n")

    def tearDown(self):
        self.sb.__exit__(None, None, None)

    def create(self, *argv):
        return run_main(mkvm, ["create"] + list(argv))

    def secret(self, folder, name):
        with open(os.path.join(folder, name)) as fh:
            return fh.read()

    def test_windows_install_folder(self):
        folder = self.sb.path("vms", "win10")
        code, out, err = self.create(folder, "--os", "windows10", "--iso", self.iso,
                                     "--vnc-port", "5977")
        self.assertEqual(code, 0, err + out)
        for name in ("win10.vmx", "disk.vmdk", "unattend.flp", "payload.iso",
                     "guest-user.txt", "guest-password.txt", "vnc-password.txt", "vmlab.json"):
            self.assertTrue(os.path.exists(os.path.join(folder, name)), name)
        password = self.secret(folder, "guest-password.txt")
        vnc_password = self.secret(folder, "vnc-password.txt")
        self.assertEqual((len(password), len(vnc_password)), (16, 8))
        self.assertNotIn(password, out + err)
        self.assertNotIn(vnc_password, out + err)

        v = vmx.VmxFile(os.path.join(folder, "win10.vmx"))
        self.assertEqual(v.get("guestOS"), "windows9-64")
        self.assertEqual(v.get("firmware"), "bios")
        self.assertEqual(v.get("bios.bootOrder"), "hdd,cdrom")
        self.assertEqual(v.get("floppy0.fileName"), "unattend.flp")
        self.assertEqual(v.get("sata0:1.fileName"), os.path.abspath(self.iso))
        self.assertEqual(v.get("sata0:2.fileName"), "payload.iso")
        self.assertEqual(v.get("RemoteDisplay.vnc.port"), "5977")
        self.assertEqual(v.get("RemoteDisplay.vnc.ip"), "127.0.0.1")
        self.assertEqual(v.get("RemoteDisplay.vnc.password"), vnc_password)
        self.assertEqual(v.get("serial0.fileName"), "serial.log")
        self.assertEqual(v.get("pciBridge7.virtualDev"), "pcieRootPort")
        self.assertFalse([m for level, m in vmx.check_vmx(v) if level == "ERROR"])

        _label, files = mkmedia.read_floppy(os.path.join(folder, "unattend.flp"))
        root = ET.fromstring(files["Autounattend.xml"])
        values = [n.text for n in root.iter("{urn:schemas-microsoft-com:unattend}Value")]
        self.assertIn(password, values)
        commands = [n.text for n in root.iter("{urn:schemas-microsoft-com:unattend}CommandLine")]
        self.assertTrue(any("VMLAB.TAG" in c for c in commands))
        _label, payload = mkmedia.read_iso(os.path.join(folder, "payload.iso"))
        self.assertEqual(sorted(payload), ["VMLAB.TAG", "bootstrap.ps1", "vmlab.json"])
        with open(os.path.join(folder, "vmlab.json")) as fh:
            summary = json.load(fh)
        self.assertEqual(summary["done_marker"], "VMLAB BOOTSTRAP DONE")
        self.assertNotIn(password, json.dumps(summary))

    def test_ubuntu_cloud_image_uses_guestinfo(self):
        folder = self.sb.path("vms", "u24")
        code, out, err = self.create(folder, "--os", "ubuntu", "--disk-from", self.image,
                                     "--disk-gb", "30", "--hostname", "u24lab")
        self.assertEqual(code, 0, err + out)
        with open(os.path.join(self.sb.state_dir, "vdisk-calls.jsonl")) as fh:
            calls = [json.loads(l) for l in fh]
        self.assertEqual(calls[0][0], "-r")
        self.assertEqual(calls[1][:2], ["-x", "30GB"])
        v = vmx.VmxFile(os.path.join(folder, "u24.vmx"))
        self.assertEqual(v.get("guestinfo.userdata.encoding"), "base64")
        user = base64.b64decode(v.get("guestinfo.userdata")).decode()
        meta = json.loads(base64.b64decode(v.get("guestinfo.metadata")))
        self.assertTrue(user.startswith("#cloud-config\n"))
        config = json.loads(user.split("\n", 1)[1])
        password = self.secret(folder, "guest-password.txt")
        self.assertEqual(config["chpasswd"]["users"][0]["password"], password)
        self.assertEqual(config["hostname"], "u24lab")
        self.assertIn("VMLAB CLOUD-INIT DONE", json.dumps(config["runcmd"]))
        self.assertEqual(meta["local-hostname"], "u24lab")
        self.assertEqual(meta["cleanup-guestinfo"], ["userdata", "vendordata"])
        self.assertTrue(meta["instance-id"].startswith("iid-u24lab-"))
        self.assertEqual(v.get("ethernet0.virtualDev"), "vmxnet3")
        self.assertNotIn("bios.bootOrder", [k for k, _ in v.items()])

    def test_seed_iso_mode(self):
        folder = self.sb.path("vms", "seeded")
        code, _out, err = self.create(folder, "--os", "ubuntu", "--disk-from", self.image,
                                      "--cloud-init", "seed-iso", "--no-vnc")
        self.assertEqual(code, 0, err)
        v = vmx.VmxFile(os.path.join(folder, "seeded.vmx"))
        self.assertIsNone(v.get("guestinfo.userdata"))
        self.assertEqual(v.get("sata0:1.fileName"), "seed.iso")
        self.assertIsNone(v.get("RemoteDisplay.vnc.enabled"))
        label, files = mkmedia.read_iso(os.path.join(folder, "seed.iso"))
        self.assertEqual((label, sorted(files)), ("cidata", ["meta-data", "user-data"]))

    def test_qcow2_is_refused_with_advice(self):
        qcow = self.sb.write("isos/base.img", b"QFI\xfb\x00\x00\x00\x03")
        code, _out, err = self.create(self.sb.path("vms", "q"), "--os", "ubuntu",
                                      "--disk-from", qcow)
        self.assertEqual(code, 3)
        self.assertIn("qemu-img", err)

    def test_existing_folder_and_protected_parent_are_refused(self):
        busy = self.sb.write("vms/busy/keep.txt", "x")
        self.assertEqual(self.create(os.path.dirname(busy), "--os", "linux",
                                     "--iso", self.iso)[0], 3)
        self.sb.protect(self.sb.path("mine"))
        code, _o, err = self.create(self.sb.path("mine", "new"), "--os", "linux",
                                    "--iso", self.iso)
        self.assertEqual(code, 3)
        self.assertIn("protected", err)

    def test_dry_run_writes_nothing(self):
        folder = self.sb.path("vms", "dry")
        code, out, _ = self.create(folder, "--os", "windows11", "--iso", self.iso,
                                   "--dry-run", "--vnc-port", "5990")
        self.assertEqual(code, 0)
        self.assertIn('guestOS = "windows9-64"', out)
        self.assertFalse(os.path.exists(folder))

    def test_vnc_port_skips_ports_used_by_sibling_vms(self):
        self.sb.write("vms/other/other.vmx", 'RemoteDisplay.vnc.enabled = "TRUE"\n'
                                              'RemoteDisplay.vnc.port = "5951"\n')
        folder = self.sb.path("vms", "next")
        self.assertEqual(self.create(folder, "--os", "linux", "--iso", self.iso)[0], 0)
        port = vmx.VmxFile(os.path.join(folder, "next.vmx")).get("RemoteDisplay.vnc.port")
        self.assertNotEqual(port, "5951")

    def test_extra_keys_override(self):
        folder = self.sb.path("vms", "x")
        self.assertEqual(self.create(folder, "--os", "linux", "--iso", self.iso,
                                     "--extra", "memsize=777", "--extra", "foo.bar=baz")[0], 0)
        v = vmx.VmxFile(os.path.join(folder, "x.vmx"))
        self.assertEqual(v.get("memsize"), "777")
        self.assertEqual(v.get("foo.bar"), "baz")
        self.assertFalse([m for l, m in vmx.check_vmx(v) if "duplicate" in m])


class Content(unittest.TestCase):
    def test_efi_answer_file_layout(self):
        root = ET.fromstring(mkvm.answer_file("efi", password="x"))
        creates = root.findall(".//u:CreatePartition", NS)
        self.assertEqual([c.find("u:Type", NS).text for c in creates], ["EFI", "MSR", "Primary"])
        self.assertEqual(creates[0].find("u:Size", NS).text, "300")
        self.assertEqual(root.find(".//u:InstallTo/u:PartitionID", NS).text, "3")
        fmt = [m.find("u:Format", NS).text for m in root.findall(".//u:ModifyPartition", NS)]
        self.assertEqual(fmt, ["FAT32", "NTFS"])

    def test_bios_answer_file_layout(self):
        root = ET.fromstring(mkvm.answer_file("bios", password="x"))
        self.assertEqual(root.find(".//u:InstallTo/u:PartitionID", NS).text, "2")
        self.assertEqual(root.find(".//u:ModifyPartition/u:Active", NS).text, "true")

    def test_answer_file_escapes_markup(self):
        nasty = 'a<b>&c"d\'e'
        root = ET.fromstring(mkvm.answer_file(password=nasty, user="u&me",
                                              computer_name="PC<1>"))
        values = [n.text for n in root.iter("{urn:schemas-microsoft-com:unattend}Value")]
        self.assertIn(nasty, values)
        self.assertEqual(root.find(".//u:LocalAccount/u:Name", NS).text, "u&me")

    def test_bypass_keys_toggle(self):
        self.assertIn("BypassTPMCheck", mkvm.answer_file(password="x"))
        self.assertNotIn("BypassTPMCheck", mkvm.answer_file(password="x", bypass_checks=False))

    def test_user_data_is_json_bodied_cloud_config(self):
        text = mkvm.user_data("lab", "pw", "h1", ssh_key="ssh-ed25519 AAAA test\n",
                              bootstrap="#!/bin/sh\necho hi\n")
        self.assertTrue(text.startswith("#cloud-config\n"))
        config = json.loads(text.split("\n", 1)[1])
        self.assertEqual(config["users"][0]["ssh_authorized_keys"], ["ssh-ed25519 AAAA test"])
        script = base64.b64decode(config["write_files"][0]["content"]).decode()
        self.assertIn("echo hi", script)

    def test_cloud_init_on_an_existing_vm_with_gzip(self):
        with Sandbox() as sb:
            path = sb.write("vm/a.vmx", '.encoding = "UTF-8"\nguestOS = "ubuntu-64"\n')
            ud = sb.write("ud.yaml", "#cloud-config\nhostname: z\n")
            code, out, err = run_main(mkvm, ["cloud-init", path, "--user-data", ud, "--gzip",
                                             "--hostname", "z"])
            self.assertEqual(code, 0, err)
            v = vmx.VmxFile(path)
            self.assertEqual(v.get("guestinfo.userdata.encoding"), "gzip+base64")
            self.assertEqual(gzip.decompress(base64.b64decode(v.get("guestinfo.userdata"))),
                             b"#cloud-config\nhostname: z\n")


if __name__ == "__main__":
    unittest.main()
