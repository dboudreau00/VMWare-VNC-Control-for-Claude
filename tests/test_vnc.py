import os
import socket
import struct
import threading
import time
import unittest
import zlib

from helpers import Sandbox, run_main

import vnc
from fake_rfb import FakeRfbServer


def rev_bits(b):
    return int("{:08b}".format(b)[::-1], 2)


def png_with_filters(width, height, rows, filters):
    """Encode RGB rows with the given per-row filter types (1-4), for read_png."""
    def paeth(a, b, c):
        p = a + b - c
        pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
        return a if pa <= pb and pa <= pc else (b if pb <= pc else c)
    raw, prev = b"", bytes(width * 3)
    for row, f in zip(rows, filters):
        out = bytearray()
        for i, value in enumerate(row):
            a = row[i - 3] if i >= 3 else 0
            b = prev[i]
            c = prev[i - 3] if i >= 3 else 0
            pred = {0: 0, 1: a, 2: b, 3: (a + b) >> 1, 4: paeth(a, b, c)}[f]
            out.append((value - pred) & 0xFF)
        raw += bytes([f]) + bytes(out)
        prev = row

    def chunk(tag, data):
        c = tag + data
        return struct.pack(">I", len(data)) + c + struct.pack(">I", zlib.crc32(c) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n"
            + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b""))


class Crypto(unittest.TestCase):
    def test_des_known_answer_vector(self):
        # FIPS-style vector: key 133457799BBCDFF1, plain 0123456789ABCDEF.
        # _vnc_des bit-reverses each key byte first, so pre-reverse it.
        key = bytes(rev_bits(b) for b in bytes.fromhex("133457799BBCDFF1"))
        self.assertEqual(vnc._vnc_des(key, bytes.fromhex("0123456789ABCDEF")),
                         bytes.fromhex("85E813540F0AB405"))


class Handshake(unittest.TestCase):
    def check(self, version, password):
        server = FakeRfbServer(version=version, password=password)
        try:
            client = vnc.Vnc(port=server.port, password=password, timeout=5)
            self.assertEqual((client.width, client.height), (64, 48))
            self.assertEqual(client.name, "fake vmware")
            client.close()
        finally:
            server.close()

    def test_every_version_with_and_without_auth(self):
        for version in (b"RFB 003.003\n", b"RFB 003.007\n", b"RFB 003.008\n"):
            for password in (None, "secret12"):
                with self.subTest(version=version, password=password):
                    self.check(version, password)

    def test_wrong_password_is_a_vnc_error(self):
        server = FakeRfbServer(password="right")
        try:
            with self.assertRaises(vnc.VncError) as ctx:
                vnc.Vnc(port=server.port, password="wrong", timeout=5)
            self.assertIn("authentication failed", str(ctx.exception))
            self.assertEqual(server.auth_failures, 1)
        finally:
            server.close()

    def test_missing_password_is_explained(self):
        server = FakeRfbServer(password="right")
        try:
            with self.assertRaises(vnc.VncError) as ctx:
                vnc.Vnc(port=server.port, password=None, timeout=5)
            self.assertIn("no password", str(ctx.exception))
        finally:
            server.close()

    def test_client_asks_for_standard_pixels_and_desktop_size(self):
        server = FakeRfbServer(native_format=(16, 16, 1, 1, 31, 63, 31, 11, 5, 0))
        try:
            client = vnc.Vnc(port=server.port, timeout=5)
            client.framebuffer()
            self.assertEqual(server.pixel_formats[-1], (32, 24, 0, 1, 255, 255, 255, 16, 8, 0))
            self.assertIn(-223, server.encodings)
            self.assertEqual(client.server_format[0], 16)
            client.close()
        finally:
            server.close()


class Screen(unittest.TestCase):
    def setUp(self):
        self.server = FakeRfbServer(password="pw")
        self.server.pattern()
        self.sb = Sandbox().__enter__()

    def tearDown(self):
        self.server.close()
        self.sb.__exit__(None, None, None)

    def cli(self, *argv):
        return run_main(vnc, ["--port", str(self.server.port), "--password", "pw"] + list(argv))

    def test_screenshot_is_pixel_exact_and_prints_the_digest(self):
        out_png = self.sb.path("shot.png")
        code, out, err = self.cli("screenshot", out_png)
        self.assertEqual(code, 0, err)
        w, h, rows = vnc.read_png(out_png)
        self.assertEqual((w, h), (64, 48))
        self.assertEqual(rows, self.server.rows())
        self.assertEqual(out.strip(), "%s 64x48 digest=%08x"
                         % (out_png, vnc.digest_rows(self.server.rows())))

    def test_region_and_max_width(self):
        out_png = self.sb.path("crop.png")
        code, out, _ = self.cli("screenshot", out_png, "--region", "8,4,40,20",
                                "--max-width", "20")
        self.assertEqual(code, 0)
        w, h, rows = vnc.read_png(out_png)
        self.assertEqual((w, h), (20, 10))
        crop = vnc.crop_rows(self.server.rows(), (8, 4, 40, 20))
        self.assertIn("digest=%08x" % vnc.digest_rows(crop), out)
        self.assertEqual(rows[1][3:6], crop[2][6:9])

    def test_repeated_frames_on_a_static_screen_do_not_hang(self):
        # VMware answers a second full-frame request only after a change; a
        # client that waits for it hangs (seen live on Workstation 26).
        client = vnc.Vnc(port=self.server.port, password="pw", timeout=3)
        try:
            start = time.time()
            for _ in range(4):
                _w, _h, rows = client.framebuffer()
            self.assertLess(time.time() - start, 2.5)
            self.assertEqual(rows, self.server.rows())
            self.server.fill((7, 7, 7))
            self.assertEqual(client.framebuffer(wait=2)[2][0][:3], bytes((7, 7, 7)))
        finally:
            client.close()

    def test_desktop_size_change_is_followed(self):
        client = vnc.Vnc(port=self.server.port, password="pw", timeout=5)
        try:
            self.assertEqual(client.framebuffer()[:2], (64, 48))
            self.server.resize(32, 24)
            self.server.fill((9, 8, 7))
            w, h, rows = client.framebuffer()
            self.assertEqual((w, h), (32, 24))
            self.assertEqual(rows[0][:3], bytes((9, 8, 7)))
        finally:
            client.close()

    def test_wait_change_succeeds_and_times_out(self):
        threading.Timer(0.6, self.server.fill, args=((255, 0, 0),)).start()
        code, out, _ = self.cli("wait-change", "--timeout", "5", "--interval", "0.2")
        self.assertEqual(code, 0, out)
        self.assertIn("changed after", out)
        code, out, _ = self.cli("wait-change", "--timeout", "0.6", "--interval", "0.2")
        self.assertEqual(code, 1)
        self.assertIn("no change", out)

    def test_wait_change_region_ignores_changes_elsewhere(self):
        threading.Timer(0.3, self.server.rect, args=(0, 0, 4, 4, (1, 2, 3))).start()
        code, _out, _ = self.cli("wait-change", "--region", "32,24,16,16",
                                 "--timeout", "1", "--interval", "0.2")
        self.assertEqual(code, 1)

    def test_wait_stable(self):
        stop = time.time() + 0.8

        def churn():
            shade = 0
            while time.time() < stop:
                shade = (shade + 40) % 256
                self.server.fill((shade, 0, 0))
                time.sleep(0.1)
        t = threading.Thread(target=churn)
        t.start()
        start = time.time()
        code, out, _ = self.cli("wait-stable", "--quiet", "0.6", "--interval", "0.15",
                                "--timeout", "6")
        t.join()
        self.assertEqual(code, 0, out)
        self.assertGreaterEqual(time.time() - start, 1.2)
        code, out, _ = self.cli("wait-stable", "--quiet", "5", "--timeout", "0.5",
                                "--interval", "0.1")
        self.assertEqual(code, 1)
        self.assertIn("not quiet", out)

    def test_wait_match_and_absent(self):
        self.server.fill((0, 0, 0))
        self.server.rect(10, 10, 12, 8, (200, 50, 50))
        ref = self.sb.path("button.png")
        self.assertEqual(self.cli("screenshot", ref, "--region", "8,8,16,12")[0], 0)
        self.server.fill((0, 0, 0))
        threading.Timer(0.5, self.server.rect, args=(10, 10, 12, 8, (205, 48, 52))).start()
        code, out, _ = self.cli("wait-match", ref, "--at", "8,8", "--timeout", "5",
                                "--interval", "0.2")
        self.assertEqual(code, 0, out)
        self.assertIn("matched", out)
        threading.Timer(0.4, self.server.fill, args=((0, 0, 0),)).start()
        code, out, _ = self.cli("wait-match", ref, "--at", "8,8", "--absent",
                                "--timeout", "5", "--interval", "0.2")
        self.assertEqual(code, 0, out)
        self.assertIn("gone", out)
        code, out, _ = self.cli("wait-match", ref, "--at", "8,8", "--timeout", "0.5",
                                "--interval", "0.2")
        self.assertEqual(code, 1)

    def test_record_keeps_only_changed_frames(self):
        frames = self.sb.path("frames")
        threading.Timer(0.5, self.server.fill, args=((10, 20, 30),)).start()
        code, out, _ = self.cli("record", frames, "--interval", "0.2", "--duration", "1.2")
        self.assertEqual(code, 0)
        with open(os.path.join(frames, "index.tsv")) as fh:
            lines = fh.read().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(os.path.exists(os.path.join(frames, l.split("\t")[1])) for l in lines))


class Input(unittest.TestCase):
    def setUp(self):
        self.server = FakeRfbServer()
        self.sb = Sandbox().__enter__()

    def tearDown(self):
        self.server.close()
        self.sb.__exit__(None, None, None)

    def cli(self, *argv):
        code = run_main(vnc, ["--port", str(self.server.port)] + list(argv))
        time.sleep(0.2)
        return code

    def test_type_handles_shift_and_newline(self):
        self.assertEqual(self.cli("type", "aB!\n")[0], 0)
        K = vnc.KEYSYMS
        self.assertEqual(self.server.keys(), [
            ("key", True, ord("a")), ("key", False, ord("a")),
            ("key", True, K["Shift_L"]), ("key", True, ord("B")),
            ("key", False, ord("B")), ("key", False, K["Shift_L"]),
            ("key", True, K["Shift_L"]), ("key", True, ord("!")),
            ("key", False, ord("!")), ("key", False, K["Shift_L"]),
            ("key", True, K["Return"]), ("key", False, K["Return"])])

    def test_type_from_file_never_echoes(self):
        secret = self.sb.write("pass.txt", "Hunter2!\r\n")
        code, out, err = self.cli("type", "--file", secret, "--enter")
        self.assertEqual(code, 0)
        self.assertNotIn("Hunter2", out + err)
        self.assertIn("not shown", out)
        typed = [sym for kind, down, sym in self.server.keys()
                 if down and sym not in (vnc.KEYSYMS["Shift_L"], vnc.KEYSYMS["Return"])]
        self.assertEqual("".join(chr(s) for s in typed), "Hunter2!")

    def test_chord_presses_in_order_and_releases_in_reverse(self):
        self.assertEqual(self.cli("key", "Control_L+Alt_L+Delete", "--hold", "0")[0], 0)
        K = vnc.KEYSYMS
        self.assertEqual(self.server.keys(), [
            ("key", True, K["Control_L"]), ("key", True, K["Alt_L"]),
            ("key", True, K["Delete"]), ("key", False, K["Delete"]),
            ("key", False, K["Alt_L"]), ("key", False, K["Control_L"])])

    def test_aliases_and_raw_keysyms(self):
        self.assertEqual(self.cli("key", "ctrl+esc", "0xff0d", "plus")[0], 0)
        downs = [sym for _k, down, sym in self.server.keys() if down]
        self.assertEqual(downs, [0xFFE3, 0xFF1B, 0xFF0D, ord("+")])

    def test_repeat_sends_the_list_again(self):
        code, out, _ = self.cli("key", "space", "--repeat", "3")
        self.assertEqual(code, 0)
        self.assertIn("sent 3 key(s)", out)
        self.assertEqual([s for _k, d, s in self.server.keys() if d], [0x20] * 3)

    def test_unknown_key_fails_before_connecting(self):
        code, _out, err = run_main(vnc, ["--port", str(self.server.port), "key", "NoSuchKey"])
        self.assertEqual(code, 2)
        self.assertIn("unknown key", err)
        self.assertEqual(self.server.connections, 0)

    def test_click_presses_with_motion(self):
        # Every press must move the pointer (see Vnc.SETTLE): approach from
        # one pixel right, then press on the target.
        self.assertEqual(self.cli("click", "10", "20", "--button", "right")[0], 0)
        self.assertEqual(self.server.pointers(), [
            ("pointer", 0, 11, 20), ("pointer", 4, 10, 20), ("pointer", 0, 10, 20)])
        self.server.events.clear()
        self.assertEqual(self.cli("click", "10", "20", "--double")[0], 0)
        presses = [(x, y) for _k, m, x, y in self.server.pointers() if m == 1]
        self.assertEqual(presses, [(10, 20), (11, 20)])

    def test_drag_and_scroll(self):
        self.assertEqual(self.cli("drag", "1", "1", "13", "25")[0], 0)
        p = self.server.pointers()
        self.assertEqual(p[0], ("pointer", 0, 2, 1))
        self.assertEqual(p[1], ("pointer", 1, 1, 1))
        self.assertEqual(p[-2], ("pointer", 1, 13, 25))
        self.assertEqual(p[-1], ("pointer", 0, 13, 25))
        self.server.events.clear()
        self.assertEqual(self.cli("scroll", "5", "5", "--clicks", "2", "--down")[0], 0)
        self.assertEqual([(m, x) for _k, m, x, _y in self.server.pointers()],
                         [(0, 6), (16, 5), (0, 5), (16, 6), (0, 6)])

    def test_pointer_is_clamped_to_the_screen(self):
        self.assertEqual(self.cli("move", "9999", "9999")[0], 0)
        self.assertEqual(self.server.pointers(), [("pointer", 0, 63, 47)])


class Targeting(unittest.TestCase):
    def vmx_text(self, port, enabled="TRUE"):
        return ('.encoding = "UTF-8"\n'
                'RemoteDisplay.vnc.enabled = "%s"\n'
                'RemoteDisplay.vnc.port = "%d"\n'
                'RemoteDisplay.vnc.password = "fromvmx"\n'
                'RemoteDisplay.vnc.ip = "127.0.0.1"\n' % (enabled, port))

    def test_vmx_supplies_port_and_password(self):
        server = FakeRfbServer(password="fromvmx")
        try:
            with Sandbox() as sb:
                path = sb.write("vm/a.vmx", self.vmx_text(server.port))
                code, out, err = run_main(vnc, ["--vmx", path, "info"])
                self.assertEqual(code, 0, err)
                self.assertIn("64x48", out)
        finally:
            server.close()

    def test_vmx_without_vnc_is_explained(self):
        with Sandbox() as sb:
            path = sb.write("vm/a.vmx", self.vmx_text(5999, enabled="FALSE"))
            code, _out, err = run_main(vnc, ["--vmx", path, "info"])
            self.assertEqual(code, 2)
            self.assertIn("not enabled", err)

    def test_protected_vmx_and_its_port_are_refused(self):
        server = FakeRfbServer(password="fromvmx")
        try:
            with Sandbox() as sb:
                path = sb.write("mine/a.vmx", self.vmx_text(server.port))
                sb.protect(sb.path("mine"))
                code, _o, err = run_main(vnc, ["--vmx", path, "screenshot", sb.path("x.png")])
                self.assertEqual(code, 3)
                code, _o, err = run_main(vnc, ["--port", str(server.port), "--password",
                                               "fromvmx", "key", "Return"])
                self.assertEqual(code, 3)
                self.assertIn("protected", err)
                self.assertEqual(server.connections, 0)
        finally:
            server.close()

    def test_global_options_work_after_the_subcommand(self):
        server = FakeRfbServer(password="fromvmx")
        try:
            with Sandbox() as sb:
                path = sb.write("vm/a.vmx", self.vmx_text(server.port))
                code, out, err = run_main(vnc, ["info", "--vmx", path, "--timeout", "5"])
                self.assertEqual(code, 0, err)
                code, out, err = run_main(vnc, ["--timeout", "5", "info", "--vmx", path])
                self.assertEqual(code, 0, err)
        finally:
            server.close()

    def test_password_file_and_env_file(self):
        server = FakeRfbServer(password="filepw")
        try:
            with Sandbox() as sb:
                pw = sb.write("pw.txt", "filepw\n")
                self.assertEqual(run_main(vnc, ["--port", str(server.port),
                                                "--password-file", pw, "info"])[0], 0)
                os.environ["VNC_PASSWORD_FILE"] = pw
                self.assertEqual(run_main(vnc, ["--port", str(server.port), "info"])[0], 0)
        finally:
            server.close()

    def test_connect_wait_retries_until_the_server_listens(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        holder = {}
        threading.Timer(1.0, lambda: holder.update(s=FakeRfbServer(port=port))).start()
        try:
            with Sandbox():
                code, out, err = run_main(vnc, ["--port", str(port), "--connect-wait", "8",
                                                "info"])
            self.assertEqual(code, 0, err)
        finally:
            time.sleep(0.1)
            if "s" in holder:
                holder["s"].close()

    def test_connection_refused_exits_2(self):
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
        probe.close()
        with Sandbox():
            code, _o, err = run_main(vnc, ["--port", str(port), "info"])
        self.assertEqual(code, 2)
        self.assertIn("cannot connect", err)


class Images(unittest.TestCase):
    def test_read_png_handles_every_filter(self):
        rows = [bytes((x * 9 + y * 3) % 256 for x in range(24)) for y in range(5)]
        with Sandbox() as sb:
            path = sb.write("f.png", png_with_filters(8, 5, rows, [0, 1, 2, 3, 4]))
            self.assertEqual(vnc.read_png(path), (8, 5, rows))

    def test_write_then_read_round_trip(self):
        rows = [bytes(range(y, y + 30)) for y in range(4)]
        with Sandbox() as sb:
            vnc.write_png(sb.path("r.png"), 10, 4, rows)
            self.assertEqual(vnc.read_png(sb.path("r.png")), (10, 4, rows))

    def test_generic_pixel_path_rgb565_big_endian(self):
        client = vnc.Vnc.__new__(vnc.Vnc)
        client.width, client.height = 2, 1
        client.bpp, client.big_endian, client.true_colour = 16, 1, 1
        client.rmax, client.gmax, client.bmax = 31, 63, 31
        client.rshift, client.gshift, client.bshift = 11, 5, 0
        client._new_framebuffer()
        pixels = struct.pack(">HH", (31 << 11), (63 << 5) | 31)
        client._apply_raw(0, 0, 2, 1, pixels)
        self.assertEqual(bytes(client.fb[0]), bytes((255, 0, 0, 0, 255, 255)))

    def test_diff_fraction(self):
        a = [bytes((10, 10, 10)) * 4]
        b = [bytes((10, 10, 10)) * 3 + bytes((200, 10, 10))]
        self.assertAlmostEqual(vnc.diff_fraction(a, b), 0.25)
        self.assertEqual(vnc.diff_fraction(a, a), 0.0)


class Compatibility(unittest.TestCase):
    def test_lab_scripts_api_still_works(self):
        # cdboot.py and vnckeys.py: Vnc(port=, password=, timeout=), tap, key,
        # screenshot(path) -> (w, h, int digest), KEYSYMS["Return"].
        server = FakeRfbServer(password="pw")
        try:
            with Sandbox() as sb:
                v = vnc.Vnc(port=server.port, password="pw", timeout=5)
                v.tap(vnc.KEYSYMS["space"] if "space" in vnc.KEYSYMS else ord(" "))
                v.key(vnc.KEYSYMS["Super_L"], True)
                v.key(vnc.KEYSYMS["Super_L"], False)
                w, h, digest = v.screenshot(sb.path("s.png"))
                v.close()
                self.assertEqual((w, h), (64, 48))
                self.assertIsInstance(digest, int)
        finally:
            server.close()


if __name__ == "__main__":
    unittest.main()
