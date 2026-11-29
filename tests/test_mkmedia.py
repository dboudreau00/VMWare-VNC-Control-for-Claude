import os
import struct
import unittest

from helpers import Sandbox, run_main

import mkmedia

SECTOR = 2048


class Iso(unittest.TestCase):
    def build(self, sb, items, label="CIDATA"):
        path = sb.path("out.iso")
        mkmedia.build_iso(items, label, path)
        return path

    def test_round_trip_with_long_names_and_folders(self):
        with Sandbox() as sb:
            big = os.urandom(5000)
            items = [("user-data", b"#cloud-config\n"), ("meta-data", b"instance-id: x\n"),
                     ("scripts/Setup Script.ps1", b"Write-Output hi\r\n"),
                     ("scripts/deep/blob.bin", big), ("empty.txt", b"")]
            path = self.build(sb, items, "cidata")
            label, files = mkmedia.read_iso(path)
            self.assertEqual(label, "cidata")
            self.assertEqual(sorted(files), sorted(n for n, _d in items))
            with open(path, "rb") as fh:
                for name, data in items:
                    offset, size = files[name]
                    fh.seek(offset)
                    self.assertEqual(fh.read(size), data, name)

    def test_descriptors_and_sizes(self):
        with Sandbox() as sb:
            path = self.build(sb, [("a.txt", b"x" * 3000)])
            with open(path, "rb") as fh:
                data = fh.read()
            self.assertEqual(len(data) % SECTOR, 0)
            pvd, svd, term = (data[16 * SECTOR:17 * SECTOR], data[17 * SECTOR:18 * SECTOR],
                              data[18 * SECTOR:19 * SECTOR])
            self.assertEqual(pvd[0:7], b"\x01CD001\x01")
            self.assertEqual(svd[0:7], b"\x02CD001\x01")
            self.assertEqual(svd[88:91], b"%/E")
            self.assertEqual(term[0:7], b"\xffCD001\x01")
            self.assertEqual(struct.unpack("<I", pvd[80:84])[0] * SECTOR, len(data))
            self.assertEqual(pvd[80:84], pvd[84:88][::-1])
            self.assertEqual(pvd[40:72].rstrip(), b"CIDATA")

    def test_primary_names_are_level_1(self):
        with Sandbox() as sb:
            path = self.build(sb, [("user-data", b"1"), ("user-data.yaml", b"2"),
                                   ("a.longextension", b"3")])
            with open(path, "rb") as fh:
                data = fh.read()
            pvd = data[16 * SECTOR:17 * SECTOR]
            root = struct.unpack("<I", pvd[158:162])[0]
            block = data[root * SECTOR:(root + 1) * SECTOR]
            names, pos = [], 0
            while block[pos]:
                length = block[pos]
                names.append(block[pos + 33:pos + 33 + block[pos + 32]])
                pos += length
            idents = names[2:]
            for ident in idents:
                stem = ident.split(b".")[0]
                self.assertLessEqual(len(stem), 8, ident)
                self.assertRegex(ident.decode(), r"^[A-Z0-9_~]+\.[A-Z0-9_]{0,3};1$")
            self.assertEqual(len(set(idents)), 3)

    def test_records_never_cross_a_sector(self):
        with Sandbox() as sb:
            items = [("file-with-a-long-name-%03d.txt" % n, b"%d" % n) for n in range(60)]
            path = self.build(sb, items)
            label, files = mkmedia.read_iso(path)
            self.assertEqual(len(files), 60)

    def test_reproducible_with_source_date_epoch(self):
        with Sandbox() as sb:
            os.environ["SOURCE_DATE_EPOCH"] = "1700000000"
            try:
                a, b = sb.path("a.iso"), sb.path("b.iso")
                mkmedia.build_iso([("x", b"1")], "L", a)
                mkmedia.build_iso([("x", b"1")], "L", b)
                self.assertEqual(sb.read("a.iso"), sb.read("b.iso"))
            finally:
                del os.environ["SOURCE_DATE_EPOCH"]

    def test_bad_joliet_name_is_refused(self):
        with Sandbox() as sb:
            with self.assertRaises(ValueError):
                self.build(sb, [("what?.txt", b"1")])


class Floppy(unittest.TestCase):
    def build(self, sb, items, label="UNATTEND"):
        path = sb.path("out.flp")
        mkmedia.build_floppy(items, label, path)
        return path

    def test_round_trip_with_long_names(self):
        with Sandbox() as sb:
            items = [("Autounattend.xml", b"<unattend/>\r\n"), ("BRUCELAB.TAG", b"tag"),
                     ("user-data", b"#cloud-config\n"),
                     ("scripts/bootstrap-with-a-very-long-name.ps1", os.urandom(1300)),
                     ("empty", b"")]
            path = self.build(sb, items)
            self.assertEqual(os.path.getsize(path), 1474560)
            label, files = mkmedia.read_floppy(path)
            self.assertEqual(label, "UNATTEND")
            self.assertEqual(files, dict(items))

    def test_boot_sector(self):
        with Sandbox() as sb:
            data = sb.read(os.path.basename(self.build(sb, [("a", b"1")])))
            self.assertEqual(data[510:512], b"\x55\xaa")
            self.assertEqual(data[0:3], b"\xeb\x3c\x90")
            self.assertEqual(data[62:64], b"\xcd\x18")
            self.assertEqual(data[54:62], b"FAT12   ")
            bps, spc, reserved, nfats, root, total, media, spf = struct.unpack(
                "<HBHBHHBH", data[11:24])
            self.assertEqual((bps, spc, reserved, nfats, root, total, media, spf),
                             (512, 1, 1, 2, 224, 2880, 0xF0, 9))
            self.assertEqual(data[512:512 + 9 * 512], data[512 + 9 * 512:512 + 18 * 512])

    def test_lfn_checksum_matches_the_short_entry(self):
        short = b"AUTOUN~1XML"
        self.assertEqual(mkmedia.lfn_checksum(short), mkmedia.lfn_checksum(bytes(short)))
        entries = mkmedia.lfn_entries("Autounattend.xml", mkmedia.lfn_checksum(short))
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0][0], 0x42)
        self.assertEqual(entries[1][0], 0x01)
        self.assertTrue(all(e[11] == 0x0F and len(e) == 32 for e in entries))

    def test_too_much_content_is_refused(self):
        with Sandbox() as sb:
            with self.assertRaises(ValueError) as ctx:
                self.build(sb, [("big.bin", b"\x00" * 1500000)])
            self.assertIn("ISO", str(ctx.exception))

    def test_fat12_packing(self):
        fat = bytearray(16)
        for n, v in ((2, 0x123), (3, 0x456), (4, 0xFFF), (5, 0x007)):
            mkmedia.fat12_set(fat, n, v)
        self.assertEqual([mkmedia.fat12_get(fat, n) for n in (2, 3, 4, 5)],
                         [0x123, 0x456, 0xFFF, 0x007])


class Commands(unittest.TestCase):
    def test_seed_iso_and_list(self):
        with Sandbox() as sb:
            ud = sb.write("ud.yaml", "#cloud-config\nhostname: t\n")
            out = sb.path("seed.iso")
            code, text, err = run_main(mkmedia, ["seed", out, "--user-data", ud,
                                                 "--hostname", "t1"])
            self.assertEqual(code, 0, err)
            code, text, _ = run_main(mkmedia, ["list", out])
            self.assertIn("label cidata", text)
            self.assertIn("user-data", text)
            self.assertIn("meta-data", text)
            meta = sb.path("meta.out")
            self.assertEqual(run_main(mkmedia, ["extract", out, "meta-data", meta])[0], 0)
            with open(meta) as fh:
                body = fh.read()
            self.assertIn("instance-id: iid-", body)
            self.assertIn("local-hostname: t1", body)

    def test_seed_floppy_by_extension(self):
        with Sandbox() as sb:
            ud = sb.write("ud.yaml", "#cloud-config\n")
            out = sb.path("seed.flp")
            self.assertEqual(run_main(mkmedia, ["seed", out, "--user-data", ud])[0], 0)
            label, files = mkmedia.read_floppy(out)
            self.assertEqual(label, "CIDATA")
            self.assertEqual(sorted(files), ["meta-data", "user-data"])

    def test_meta_data_without_instance_id_is_refused(self):
        with Sandbox() as sb:
            ud = sb.write("ud.yaml", "#cloud-config\n")
            md = sb.write("md.yaml", "local-hostname: x\n")
            code, _o, err = run_main(mkmedia, ["seed", sb.path("s.iso"), "--user-data", ud,
                                               "--meta-data", md])
            self.assertEqual(code, 2)
            self.assertIn("instance-id", err)

    def test_existing_output_needs_force(self):
        with Sandbox() as sb:
            src = sb.write("a.txt", "a")
            out = sb.write("x.iso", "old")
            self.assertEqual(run_main(mkmedia, ["iso", out, "--file", "a.txt=" + src])[0], 2)
            self.assertEqual(run_main(mkmedia, ["iso", out, "--file", "a.txt=" + src,
                                                "--force"])[0], 0)

    def test_dir_adds_a_tree(self):
        with Sandbox() as sb:
            sb.write("payload/one.txt", "1")
            sb.write("payload/sub/two.txt", "2")
            out = sb.path("p.iso")
            self.assertEqual(run_main(mkmedia, ["iso", out, "--dir", sb.path("payload")])[0], 0)
            self.assertEqual(sorted(mkmedia.read_iso(out)[1]), ["one.txt", "sub/two.txt"])


if __name__ == "__main__":
    unittest.main()
