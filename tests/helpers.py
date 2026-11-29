"""Shared test plumbing: import paths, a hermetic sandbox, and a main() runner."""

import contextlib
import io
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SKILLS = os.path.join(ROOT, "skills")
FAKES = os.path.join(ROOT, "tests", "fakes")

for _skill in ("vmware-vnc", "vmware-vmx", "vmware-vmrun", "vmware-serial-console",
               "vmware-create-vm"):
    _path = os.path.join(SKILLS, _skill)
    if _path not in sys.path:
        sys.path.insert(0, _path)
if FAKES not in sys.path:
    sys.path.insert(0, FAKES)


class Sandbox:
    """A temp folder plus an environment that cannot reach real VMware.

    vmrun, vmcli and vmware-vdiskmanager point at fakes, and the protected-VM
    list lives in the sandbox, so a developer's own list never leaks in.
    """

    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="vmlab-test-")
        self.state_dir = os.path.join(self.dir, "fake-state")
        os.makedirs(os.path.join(self.state_dir, "guestfs"))
        self.protect_file = os.path.join(self.dir, "protected-vms.txt")
        self._saved = {}

    def __enter__(self):
        env = {
            "VMRUN": os.path.join(FAKES, "fake_vmrun.py"),
            "VMCLI": os.path.join(FAKES, "fake_vmrun.py"),
            "VDISKMANAGER": os.path.join(FAKES, "fake_vdiskmanager.py"),
            "VMSS2CORE": os.path.join(FAKES, "fake_vdiskmanager.py"),
            "FAKE_VMRUN_STATE": self.state_dir,
            "VMRUN_HOST_TYPE": "ws",
            "VMWARE_PROTECTED_VMS": "",
            "VMWARE_PROTECTED_VMS_FILE": self.protect_file,
        }
        for key, value in env.items():
            self._saved[key] = os.environ.get(key)
            os.environ[key] = value
        for key in ("VNC_PASSWORD", "VNC_PASSWORD_FILE", "VEILMINT_VNC_PASSWORD",
                    "VMCTL_GUEST_USER", "VMCTL_GUEST_PASSWORD",
                    "VMCTL_GUEST_PASSWORD_FILE", "FAKE_GUEST_EXIT", "FAKE_VMRUN_SLEEP"):
            self._saved.setdefault(key, os.environ.get(key))
            os.environ.pop(key, None)
        return self

    def __exit__(self, *exc):
        for key, value in self._saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.dir, ignore_errors=True)

    def path(self, *parts):
        return os.path.join(self.dir, *parts)

    def write(self, rel, data):
        path = self.path(rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as fh:
            fh.write(data.encode("utf-8") if isinstance(data, str) else data)
        return path

    def read(self, rel):
        with open(self.path(rel), "rb") as fh:
            return fh.read()

    def protect(self, *paths):
        with open(self.protect_file, "w", encoding="utf-8") as fh:
            fh.write("# test list\n" + "\n".join(paths) + "\n")

    def state(self):
        try:
            with open(os.path.join(self.state_dir, "state.json"), encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return {}

    def set_state(self, **values):
        state = self.state()
        state.update(values)
        with open(os.path.join(self.state_dir, "state.json"), "w", encoding="utf-8") as fh:
            json.dump(state, fh)

    def calls(self):
        try:
            with open(os.path.join(self.state_dir, "calls.jsonl"), encoding="utf-8") as fh:
                return [json.loads(line) for line in fh]
        except FileNotFoundError:
            return []

    def guest_file(self, guest_path):
        import fake_vmrun
        old = fake_vmrun.GUESTFS
        fake_vmrun.GUESTFS = os.path.join(self.state_dir, "guestfs")
        try:
            return fake_vmrun.guest_local(guest_path)
        finally:
            fake_vmrun.GUESTFS = old


def run_main(module, argv):
    """Run module.main(argv); return (exit code, stdout, stderr)."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        try:
            code = module.main(argv)
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 2
    return code, out.getvalue(), err.getvalue()
