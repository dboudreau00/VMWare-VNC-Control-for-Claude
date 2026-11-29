import os
import socket
import tempfile
import threading
import time
import unittest
import uuid

from helpers import Sandbox, run_main

import vmserial


def append_later(path, text, delay):
    def go():
        time.sleep(delay)
        with open(path, "ab") as fh:
            fh.write(text.encode())
    t = threading.Thread(target=go)
    t.start()
    return t


class Cleaning(unittest.TestCase):
    def test_escapes_and_carriage_returns(self):
        raw = "\x1b[0;32m[  OK  ]\x1b[0m Started\r\nprogress 10%\rprogress 90%\x1b]0;title\x07\n"
        self.assertEqual(vmserial.clean(raw),
                         "[  OK  ] Started\nprogress 10%\nprogress 90%\n")

    def test_unescape(self):
        self.assertEqual(vmserial.unescape(r"a\r\n\t\x03\\z\q"), "a\r\n\t\x03\\z\\q")


class Waiting(unittest.TestCase):
    def setUp(self):
        self.sb = Sandbox().__enter__()
        self.log = self.sb.write("serial.log", "old boot\nBOOTSTRAP DONE\n")

    def tearDown(self):
        self.sb.__exit__(None, None, None)

    def wait(self, *extra):
        return run_main(vmserial, ["wait", self.log, "--interval", "0.05"] + list(extra))

    def test_a_marker_from_an_earlier_boot_does_not_count(self):
        code, out, _ = self.wait("--pattern", "BOOTSTRAP DONE", "--timeout", "0.5")
        self.assertEqual(code, 1)
        self.assertIn("no line matched", out)

    def test_new_output_matches(self):
        t = append_later(self.log, "booting\nBOOTSTRAP DONE again\n", 0.3)
        code, out, err = self.wait("--pattern", "BOOTSTRAP DONE", "--timeout", "5")
        t.join()
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "BOOTSTRAP DONE again")
        self.assertIn("offset=", err)

    def test_since_start_reads_old_output(self):
        code, out, _ = self.wait("--pattern", "DONE", "--since", "start", "--timeout", "1")
        self.assertEqual((code, out.strip()), (0, "BOOTSTRAP DONE"))

    def test_mark_then_wait_from_the_offset(self):
        _c, out, _ = run_main(vmserial, ["mark", self.log])
        offset = out.strip()
        with open(self.log, "ab") as fh:
            fh.write(b"stage two complete\n")
        code, out, _ = self.wait("--pattern", "stage two", "--since", offset, "--timeout", "1")
        self.assertEqual(code, 0)

    def test_truncation_restarts_from_zero(self):
        def rewrite():
            time.sleep(0.3)
            with open(self.log, "wb") as fh:
                fh.write(b"NEW BOOT\n")
        t = threading.Thread(target=rewrite)
        t.start()
        code, out, _ = self.wait("--pattern", "NEW BOOT", "--timeout", "5")
        t.join()
        self.assertEqual(code, 0)

    def test_a_prompt_without_newline_matches(self):
        t = append_later(self.log, "\x1b[1mvmlab login: ", 0.2)
        code, out, _ = self.wait("--pattern", r"login:\s*$", "--timeout", "5")
        t.join()
        self.assertEqual(code, 0)
        self.assertEqual(out.strip(), "vmlab login:")

    def test_missing_file_is_waited_for(self):
        path = self.sb.path("later.log")
        t = append_later(path, "hello\n", 0.3)
        code, _out, _ = run_main(vmserial, ["wait", path, "--pattern", "hello",
                                            "--timeout", "5", "--interval", "0.05"])
        t.join()
        self.assertEqual(code, 0)

    def test_tail(self):
        code, out, _ = run_main(vmserial, ["tail", self.log, "-n", "2"])
        self.assertEqual(code, 0)
        self.assertIn("BOOTSTRAP DONE", out)


class FakeGetty:
    """A serial login prompt on a named pipe (Windows) or socket (POSIX)."""

    def __init__(self, password, echo_password=False):
        self.password = password
        self.echo_password = echo_password
        self.received = []
        self.name = "vmlab-test-" + uuid.uuid4().hex[:8]
        self.ready = threading.Event()
        if os.name != "nt":
            self.path = os.path.join(tempfile.gettempdir(), self.name)
            self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.server.bind(self.path)
            self.server.listen(1)
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.ready.wait(5)

    @property
    def target(self):
        return self.name if os.name == "nt" else self.path

    def _run(self):
        if os.name == "nt":
            import _winapi
            handle = _winapi.CreateNamedPipe(
                "\\\\.\\pipe\\" + self.name, _winapi.PIPE_ACCESS_DUPLEX,
                _winapi.PIPE_WAIT, 1, 65536, 65536, 0, _winapi.NULL)
            self.ready.set()
            _winapi.ConnectNamedPipe(handle, False)
            send = lambda data: _winapi.WriteFile(handle, data)
            recv = lambda: _winapi.ReadFile(handle, 1)[0]
            close = lambda: _winapi.CloseHandle(handle)
        else:
            self.ready.set()
            conn, _ = self.server.accept()
            send = conn.sendall
            recv = lambda: conn.recv(1)
            close = conn.close
        try:
            def read_line():
                buf = b""
                while not buf.endswith(b"\r"):
                    ch = recv()
                    if not ch:
                        raise OSError("closed")
                    buf += ch
                line = buf[:-1].decode()
                self.received.append(line)
                return line
            read_line()
            send(b"\r\n\x1b[1mvmlab login: ")
            user = read_line()
            send(b"\r\nPassword: ")
            secret = read_line()
            if self.echo_password:
                send(secret.encode() + b"\r\n")
            if user != "lab" or secret != self.password:
                send(b"\r\nLogin incorrect\r\nvmlab login: ")
                return
            send(b"\r\nlab@vmlab:~$ ")
            if read_line() == "uname -a":
                send(b"\r\nLinux vmlab 6.8.0-139-generic x86_64 GNU/Linux\r\nlab@vmlab:~$ ")
            time.sleep(0.5)
        except OSError:
            pass
        finally:
            close()
            if os.name != "nt":
                self.server.close()
                try:
                    os.remove(self.path)
                except OSError:
                    pass


class ConsoleSession(unittest.TestCase):
    def login(self, getty, sb, *extra):
        pw = sb.write("guest-password.txt", getty.password + "\n")
        return run_main(vmserial, [
            "console", getty.target, "--timeout", "5", "--connect-timeout", "5",
            "--line", "", "--expect", "login:", "--line", "lab",
            "--expect", "assword", "--send-file", pw, "--expect", r"\$ $"] + list(extra))

    def test_scripted_login_and_command(self):
        with Sandbox() as sb:
            getty = FakeGetty("S3rial!pw", echo_password=True)
            code, out, err = self.login(getty, sb, "--line", "uname -a", "--expect", r"\$ $")
            getty.thread.join(5)
            self.assertEqual(code, 0, err)
            self.assertIn("Linux vmlab 6.8.0", out)
            self.assertNotIn("S3rial!pw", out)
            self.assertIn("***", out)
            self.assertEqual(getty.received[1:3], ["lab", "S3rial!pw"])

    def test_expect_timeout_exits_1(self):
        with Sandbox() as sb:
            getty = FakeGetty("right")
            sb.write("wrong.txt", "wrong\n")
            code, out, err = run_main(vmserial, [
                "console", getty.target, "--timeout", "1", "--connect-timeout", "5",
                "--line", "", "--expect", "login:", "--line", "lab", "--expect", "assword",
                "--send-file", sb.path("wrong.txt"), "--expect", r"\$ $"])
            getty.thread.join(5)
            self.assertEqual(code, 1)
            self.assertRegex(err, "timed out|closed the connection")
            self.assertIn("Login incorrect", out)

    def test_no_steps_is_a_usage_error(self):
        self.assertEqual(run_main(vmserial, ["console", "nothing"])[0], 2)

    def test_missing_pipe_times_out(self):
        code, _out, err = run_main(vmserial, ["console", "vmlab-absent-" + uuid.uuid4().hex,
                                              "--connect-timeout", "1", "--line", ""])
        self.assertEqual(code, 2)
        self.assertIn("cannot open", err)


if __name__ == "__main__":
    unittest.main()
