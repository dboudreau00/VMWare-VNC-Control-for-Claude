#!/usr/bin/env python3
"""Stand-in for vmware-vdiskmanager and vmss2core in tests.

vdiskmanager: -c ... DISK creates a small descriptor file at DISK,
-r SRC -t N DST copies SRC to DST, -x SIZE DISK records the size.
vmss2core: -W*/-M/-N... writes memory.dmp or vmss.core in the current folder.
Every call is appended to $FAKE_VMRUN_STATE/vdisk-calls.jsonl.
"""

import json
import os
import shutil
import sys


def main(argv):
    state_dir = os.environ.get("FAKE_VMRUN_STATE", ".")
    with open(os.path.join(state_dir, "vdisk-calls.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(argv) + "\n")
    if not argv:
        print("usage (fake)")
        return 1
    if argv[0] == "-c":
        with open(argv[-1], "w", encoding="ascii") as fh:
            fh.write('# Disk DescriptorFile (fake)\nversion=1\n')
        print("Virtual disk creation successful.")
        return 0
    if argv[0] == "-r":
        shutil.copyfile(argv[1], argv[-1])
        print("Virtual disk conversion successful.")
        return 0
    if argv[0] == "-x":
        print("Disk expansion completed successfully.")
        return 0
    if argv[0].startswith("-W"):
        with open("memory.dmp", "wb") as fh:
            fh.write(b"PAGEDU64fake")
        print("Finished writing core file memory.dmp.")
        return 0
    if argv[0] in ("-M", "-N", "-N4", "-N6"):
        with open("vmss.core", "wb") as fh:
            fh.write(b"\x7fELFfake")
        print("Finished writing core file vmss.core.")
        return 0
    print("unknown option %s" % argv[0])
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
