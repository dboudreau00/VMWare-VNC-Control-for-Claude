#!/usr/bin/env python3
"""Validate mkmedia.py's images with independent Linux tools (CI, or WSL).

Builds an ISO, a cloud-init seed and a floppy, then checks them with isoinfo
(genisoimage), blkid, fsck.fat (dosfstools) and mtools, and compares file
contents byte for byte. A reader written by the same hand as the writer can
agree with it about a wrong format; these tools cannot.

    sudo apt-get install -y genisoimage mtools dosfstools
    python3 tools/check_media.py
"""

import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MKMEDIA = os.path.join(ROOT, "skills", "vmware-create-vm", "mkmedia.py")


def run(argv, **kw):
    proc = subprocess.run(argv, capture_output=True, **kw)
    if proc.returncode != 0:
        raise SystemExit("FAIL: %s\n%s%s" % (" ".join(argv), proc.stdout.decode(errors="replace"),
                                            proc.stderr.decode(errors="replace")))
    return proc.stdout


def main():
    env = dict(os.environ, MTOOLS_SKIP_CHECK="1")
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src")
        os.makedirs(os.path.join(src, "deep", "dir"))
        blob = os.urandom(70000)
        with open(os.path.join(src, "deep", "dir", "blob.bin"), "wb") as fh:
            fh.write(blob)
        with open(os.path.join(src, "user-data"), "w") as fh:
            fh.write("#cloud-config\nhostname: ci\n")
        with open(os.path.join(src, "Autounattend.xml"), "w") as fh:
            fh.write('<?xml version="1.0"?>\n<unattend/>\n')
        iso, seed, flp = (os.path.join(tmp, n) for n in ("p.iso", "seed.iso", "a.flp"))
        py = [sys.executable, MKMEDIA]
        run(py + ["iso", iso, "--label", "PAYLOAD", "--dir", src,
                  "--file", "Long Name With Spaces.txt=" + os.path.join(src, "user-data")])
        run(py + ["seed", seed, "--user-data", os.path.join(src, "user-data"),
                  "--instance-id", "iid-ci"])
        run(py + ["floppy", flp, "--label", "UNATTEND",
                  "--file", "Autounattend.xml=" + os.path.join(src, "Autounattend.xml"),
                  "--file", "scripts/blob.bin=" + os.path.join(src, "deep", "dir", "blob.bin")])

        info = run(["isoinfo", "-d", "-i", seed]).decode()
        assert "Volume id: CIDATA" in info, info
        assert "Joliet" in info, info
        listing = run(["isoinfo", "-J", "-l", "-i", iso]).decode()
        for name in ("Autounattend.xml", "Long Name With Spaces.txt", "blob.bin", "user-data"):
            assert name in listing, (name, listing)
        assert run(["isoinfo", "-J", "-i", iso, "-x", "/deep/dir/blob.bin"]) == blob
        assert run(["isoinfo", "-J", "-i", seed, "-x", "/meta-data"]).startswith(b"instance-id: iid-ci")
        label = run(["blkid", "-p", "-s", "LABEL", "-o", "value", seed]).decode().strip()
        assert label.lower() == "cidata", label
        run(["fsck.fat", "-n", flp])
        mdir = run(["mdir", "-i", flp, "::/"], env=env).decode()
        assert "Autounattend.xml" in mdir, mdir
        assert run(["mtype", "-i", flp, "::/scripts/blob.bin"], env=env) == blob
        print("ok   media     isoinfo, blkid, fsck.fat and mtools agree with mkmedia.py")


if __name__ == "__main__":
    main()
