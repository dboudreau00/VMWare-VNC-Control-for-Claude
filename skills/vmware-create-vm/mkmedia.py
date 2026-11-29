#!/usr/bin/env python3
r"""Build ISO 9660 + Joliet images and FAT12 floppy images, standard library only.

WHY THIS EXISTS
    Feeding files to a VM that has no network and no guest tools yet means
    removable media: a cloud-init NoCloud seed (volume label CIDATA holding
    user-data and meta-data), a Windows Setup answer file, a bootstrap
    script. The usual tools (genisoimage, xorriso, mkfs.fat, mtools) are
    Linux packages; this builds the same images on any host with Python.

WHICH MEDIUM
    ISO: any size, read-only, Joliet long names. A cloud-init seed, a payload.
    Floppy: 1.44 MB, read-write FAT12 with long names. Windows Setup searches
    removable read/write media (a floppy) for Autounattend.xml BEFORE
    read-only media (CDs), and CDs in drive-letter order, so an install ISO
    that carries its own autounattend.xml beats an answer CD but never beats
    a floppy. The boot sector runs INT 18h, so a BIOS that tries the floppy
    first moves on to the next device instead of stopping at "insert a
    bootable disk".

USAGE
    mkmedia.py seed seed.iso --user-data user-data.yaml --hostname vmlab
    mkmedia.py seed seed.flp --user-data user-data.yaml --meta-data meta.yaml
    mkmedia.py iso payload.iso --label PAYLOAD --dir ./payload
    mkmedia.py iso answer.iso --label UNATTEND --file Autounattend.xml=./answer.xml
    mkmedia.py floppy unattend.flp --label UNATTEND --file Autounattend.xml=./answer.xml
    mkmedia.py list seed.iso
    mkmedia.py extract seed.iso user-data -

    SOURCE_DATE_EPOCH fixes every timestamp, for byte-identical rebuilds.

EXIT CODES
    0 ok, 2 usage or I/O error (content too large, bad name, output exists).
"""

import argparse
import datetime
import hashlib
import os
import re
import struct
import sys
import uuid

__version__ = "2.0.0"

EXIT_OK, EXIT_FAIL, EXIT_USAGE = 0, 1, 2

SECTOR = 2048


def build_time():
    if os.environ.get("SOURCE_DATE_EPOCH"):
        return datetime.datetime.fromtimestamp(int(os.environ["SOURCE_DATE_EPOCH"]),
                                               datetime.timezone.utc)
    return datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0)


class Entry:
    """A file (data is a path or bytes) or a directory in the image tree."""

    def __init__(self, name, is_dir, source=None):
        self.name, self.is_dir, self.source = name, is_dir, source
        self.children = {}

    def size(self):
        if isinstance(self.source, bytes):
            return len(self.source)
        return os.path.getsize(self.source)

    def chunks(self):
        if isinstance(self.source, bytes):
            yield self.source
            return
        with open(self.source, "rb") as fh:
            for block in iter(lambda: fh.read(1 << 20), b""):
                yield block


def build_tree(items):
    """items: [(image path with / separators, source)] -> root Entry."""
    root = Entry("", True)
    for path, source in items:
        parts = [p for p in path.replace("\\", "/").split("/") if p]
        if not parts:
            raise ValueError("empty name for %r" % (source,))
        node = root
        for part in parts[:-1]:
            child = node.children.get(part.lower())
            if child is None:
                child = node.children[part.lower()] = Entry(part, True)
            elif not child.is_dir:
                raise ValueError("%s is both a file and a folder" % part)
            node = child
        if parts[-1].lower() in node.children:
            raise ValueError("%s is added twice" % path)
        node.children[parts[-1].lower()] = Entry(parts[-1], False, source)
    return root


def walk_dirs(root):
    """Directories breadth-first: (entry, parent entry, depth)."""
    out, queue = [], [(root, None, 1)]
    while queue:
        entry, parent, depth = queue.pop(0)
        out.append((entry, parent, depth))
        for child in sorted(entry.children.values(), key=lambda c: c.name.lower()):
            if child.is_dir:
                queue.append((child, entry, depth + 1))
    return out


def collect_items(files, dirs):
    items = []
    for spec in files or []:
        name, sep, src = spec.partition("=")
        if not sep or not name or not src:
            raise ValueError("--file wants NAME=SOURCE, got %r" % spec)
        if not os.path.isfile(src):
            raise ValueError("%s is not a file" % src)
        items.append((name, src))
    for folder in dirs or []:
        if not os.path.isdir(folder):
            raise ValueError("%s is not a folder" % folder)
        for base, subdirs, names in os.walk(folder):
            subdirs.sort()
            for name in sorted(names):
                full = os.path.join(base, name)
                rel = os.path.relpath(full, folder).replace(os.sep, "/")
                items.append((rel, full))
    if not items:
        raise ValueError("nothing to add: give --file NAME=SOURCE or --dir FOLDER")
    return items


# ---------------------------------------------------------------- ISO 9660

def both16(v):
    return struct.pack("<H", v) + struct.pack(">H", v)


def both32(v):
    return struct.pack("<I", v) + struct.pack(">I", v)


def dir_date(t):
    return struct.pack("7B", t.year - 1900, t.month, t.day, t.hour, t.minute, t.second, 0)


def vol_date(t):
    return t.strftime("%Y%m%d%H%M%S").encode("ascii") + b"00\x00"


D_CHARS = re.compile(r"[^A-Z0-9_]")
JOLIET_BAD = set('*/:;?\\')


def iso_names(children):
    """{id(child): level-1 identifier} unique within one directory."""
    names, used = {}, set()
    for child in sorted(children, key=lambda c: c.name.lower()):
        stem, _dot, ext = child.name.rpartition(".") if not child.is_dir else (child.name, "", "")
        if not stem:
            stem, ext = ext, ""
        stem = D_CHARS.sub("_", stem.upper()) or "_"
        ext = D_CHARS.sub("_", ext.upper())[:3]
        n = 0
        while True:
            base = stem[:8] if n == 0 else stem[:8 - len("~%d" % n)] + "~%d" % n
            ident = base if child.is_dir else base + ("." + ext if ext else ".") + ";1"
            if ident not in used:
                break
            n += 1
        used.add(ident)
        names[id(child)] = ident.encode("ascii")
    return names


def joliet_name(child):
    if len(child.name) > 64:
        raise ValueError("%s is longer than Joliet's 64 characters" % child.name)
    if any(ch in JOLIET_BAD or ord(ch) < 0x20 or ord(ch) > 0xFFFF for ch in child.name):
        raise ValueError("%s has a character Joliet cannot store (* / : ; ? \\)" % child.name)
    return child.name.encode("utf-16-be")


def iso_sort_key(ident, joliet):
    if joliet:
        return ident
    text = ident.decode("ascii")
    name, _sep, rest = text.partition(".")
    ext, _sep, ver = rest.partition(";")
    return (name.ljust(8).encode(), ext.ljust(3).encode(), -int(ver or 0))


def dir_record(ident, extent, length, is_dir, when):
    pad = b"\x00" if len(ident) % 2 == 0 else b""
    size = 33 + len(ident) + len(pad)
    return (struct.pack("BB", size, 0) + both32(extent) + both32(length) + dir_date(when)
            + struct.pack("BBB", 2 if is_dir else 0, 0, 0) + both16(1)
            + struct.pack("B", len(ident)) + ident + pad)


def pack_records(records):
    """Join records so none crosses a sector boundary; returns padded bytes."""
    out = bytearray()
    for rec in records:
        room = SECTOR - len(out) % SECTOR
        if len(rec) > room:
            out += b"\x00" * room
        out += rec
    if len(out) % SECTOR:
        out += b"\x00" * (SECTOR - len(out) % SECTOR)
    return bytes(out)


def build_iso(items, label, out_path, application="mkmedia.py (vmware-vnc-control)"):
    when = build_time()
    root = build_tree(items)
    dirs = walk_dirs(root)
    files = []

    def gather(entry):
        for child in sorted(entry.children.values(), key=lambda c: c.name.lower()):
            if child.is_dir:
                gather(child)
            else:
                if child.size() > 0xFFFFFFFF:
                    raise ValueError("%s is over 4 GiB, which one ISO extent cannot hold"
                                     % child.name)
                files.append(child)
    gather(root)

    trees = {}
    for joliet in (False, True):
        names = {}
        for entry, _parent, _depth in dirs:
            if joliet:
                names.update({id(c): joliet_name(c) for c in entry.children.values()})
            else:
                names.update(iso_names(entry.children.values()))
        names[id(root)] = b"\x00"
        # Path-table order: by depth, then parent number, then identifier.
        ordered = sorted(dirs, key=lambda d: d[2])
        number, final = {}, []
        for depth in sorted({d[2] for d in ordered}):
            level = [d for d in ordered if d[2] == depth]
            level.sort(key=lambda d: (number.get(id(d[1]), 1) if d[1] else 0,
                                      iso_sort_key(names[id(d[0])], joliet)))
            for d in level:
                final.append(d)
                number[id(d[0])] = len(final)
        trees[joliet] = {"names": names, "dirs": final, "number": number}

    # Directory extent sizes depend only on names, so lay out first.
    def dir_size(entry, names, joliet):
        recs = [dir_record(b"\x00", 0, 0, True, when), dir_record(b"\x01", 0, 0, True, when)]
        for child in sorted(entry.children.values(),
                            key=lambda c: iso_sort_key(names[id(c)], joliet)):
            recs.append(dir_record(names[id(child)], 0, 0, child.is_dir, when))
        return len(pack_records(recs))

    def path_table_size(tree):
        return sum(8 + len(tree["names"][id(e)]) + (len(tree["names"][id(e)]) % 2)
                   for e, _p, _d in tree["dirs"])

    sector = 19
    layout = {}
    for joliet in (False, True):
        size = path_table_size(trees[joliet])
        nsec = -(-size // SECTOR)
        layout[joliet] = {"pt_size": size, "l_table": sector, "m_table": sector + nsec}
        sector += 2 * nsec
    extents = {}
    for joliet in (False, True):
        tree = trees[joliet]
        for entry, _p, _d in tree["dirs"]:
            size = dir_size(entry, tree["names"], joliet)
            extents[(joliet, id(entry))] = (sector, size)
            sector += size // SECTOR
    file_extent = {}
    for f in files:
        size = f.size()
        file_extent[id(f)] = (sector if size else 0, size)
        sector += -(-size // SECTOR)
    total = sector

    def directory_bytes(entry, parent, joliet):
        tree = trees[joliet]
        here = extents[(joliet, id(entry))]
        up = extents[(joliet, id(parent))] if parent else here
        recs = [dir_record(b"\x00", here[0], here[1], True, when),
                dir_record(b"\x01", up[0], up[1], True, when)]
        for child in sorted(entry.children.values(),
                            key=lambda c: iso_sort_key(tree["names"][id(c)], joliet)):
            loc, size = (extents[(joliet, id(child))] if child.is_dir
                         else file_extent[id(child)])
            recs.append(dir_record(tree["names"][id(child)], loc, size, child.is_dir, when))
        return pack_records(recs)

    def path_table(joliet, big):
        tree = trees[joliet]
        fmt = ">" if big else "<"
        out = bytearray()
        for entry, parent, _d in tree["dirs"]:
            ident = tree["names"][id(entry)]
            parent_no = tree["number"][id(parent)] if parent else 1
            out += struct.pack(fmt + "BBIH", len(ident), 0, extents[(joliet, id(entry))][0],
                               parent_no) + ident + (b"\x00" if len(ident) % 2 else b"")
        out += b"\x00" * (-len(out) % SECTOR)
        return bytes(out)

    def text_field(text, length, joliet):
        if joliet:
            data = text.encode("utf-16-be")[:length]
            return data + b"\x00\x20" * ((length - len(data)) // 2) + b"\x20" * ((length - len(data)) % 2)
        return text.encode("ascii", "replace")[:length].ljust(length, b" ")

    def descriptor(joliet):
        tree, lay = trees[joliet], layout[joliet]
        root_loc, root_size = extents[(joliet, id(root))]
        vol_label = label if joliet else D_CHARS.sub("_", label.upper())
        d = bytearray(SECTOR)
        d[0:7] = struct.pack("B", 2 if joliet else 1) + b"CD001\x01"
        d[8:40] = text_field("", 32, joliet)
        d[40:72] = text_field(vol_label, 32, joliet)
        d[80:88] = both32(total)
        if joliet:
            d[88:91] = b"%/E"
        d[120:124] = both16(1)
        d[124:128] = both16(1)
        d[128:132] = both16(SECTOR)
        d[132:140] = both32(lay["pt_size"])
        d[140:144] = struct.pack("<I", lay["l_table"])
        d[148:152] = struct.pack(">I", lay["m_table"])
        d[156:190] = dir_record(b"\x00", root_loc, root_size, True, when)
        d[190:318] = text_field("", 128, joliet)
        d[318:446] = text_field("", 128, joliet)
        d[446:574] = text_field("", 128, joliet)
        d[574:702] = text_field(application if joliet else application.upper(), 128, joliet)
        d[702:813] = text_field("", 111, joliet)
        d[813:830] = vol_date(when)
        d[830:847] = vol_date(when)
        d[847:864] = b"0000000000000000\x00"
        d[864:881] = vol_date(when)
        d[881] = 1
        return bytes(d)

    with open(out_path, "wb") as fh:
        fh.write(b"\x00" * SECTOR * 16)
        fh.write(descriptor(False))
        fh.write(descriptor(True))
        terminator = bytearray(SECTOR)
        terminator[0:7] = b"\xffCD001\x01"
        fh.write(bytes(terminator))
        for joliet in (False, True):
            fh.write(path_table(joliet, big=False))
            fh.write(path_table(joliet, big=True))
        for joliet in (False, True):
            for entry, parent, _d in trees[joliet]["dirs"]:
                fh.write(directory_bytes(entry, parent, joliet))
        for f in files:
            written = 0
            for block in f.chunks():
                fh.write(block)
                written += len(block)
            fh.write(b"\x00" * (-written % SECTOR))
        if fh.tell() != total * SECTOR:
            raise RuntimeError("layout error: wrote %d bytes, planned %d" % (fh.tell(), total * SECTOR))
    return total * SECTOR


def read_iso(path):
    """{path: (offset, size)} using Joliet names when present."""
    with open(path, "rb") as fh:
        def read(sector, count=1):
            fh.seek(sector * SECTOR)
            return fh.read(count * SECTOR)
        primary = joliet = None
        n = 16
        while True:
            d = read(n)
            if len(d) < SECTOR or d[1:6] != b"CD001":
                raise ValueError("%s is not an ISO 9660 image" % path)
            if d[0] == 1:
                primary = d
            elif d[0] == 2 and d[88:91] in (b"%/@", b"%/C", b"%/E"):
                joliet = d
            elif d[0] == 255:
                break
            n += 1
        desc = joliet or primary
        label_raw = desc[40:72]
        label = (label_raw.decode("utf-16-be") if joliet else label_raw.decode("ascii")).strip()
        files = {}

        def walk(extent, size, prefix):
            data = read(extent, -(-size // SECTOR))[:size]
            pos = 0
            while pos < len(data):
                length = data[pos]
                if length == 0:
                    pos = (pos // SECTOR + 1) * SECTOR
                    continue
                rec = data[pos:pos + length]
                loc = struct.unpack("<I", rec[2:6])[0]
                dlen = struct.unpack("<I", rec[10:14])[0]
                flags = rec[25]
                ident = rec[33:33 + rec[32]]
                pos += length
                if ident in (b"\x00", b"\x01"):
                    continue
                name = ident.decode("utf-16-be") if joliet else ident.decode("ascii")
                name = name.split(";")[0]
                if not joliet and name.endswith("."):
                    name = name[:-1]
                if flags & 2:
                    walk(loc, dlen, prefix + name + "/")
                else:
                    files[prefix + name] = (loc * SECTOR, dlen)

        root = desc[156:190]
        walk(struct.unpack("<I", root[2:6])[0], struct.unpack("<I", root[10:14])[0], "")
    return label, files


# ---------------------------------------------------------------- FAT12

FLOPPY_BYTES = 1474560
BPS, SPC, RESERVED, NFATS, ROOT_ENTRIES, TOTAL, SPF = 512, 1, 1, 2, 224, 2880, 9
ROOT_START = RESERVED + NFATS * SPF                     # sector 19
DATA_START = ROOT_START + ROOT_ENTRIES * 32 // BPS      # sector 33
CLUSTERS = TOTAL - DATA_START                           # 2847, clusters 2..2848
SHORT_OK = re.compile(r"^[A-Z0-9_$~!#%&'(){}^`@-]{1,8}(\.[A-Z0-9_$~!#%&'(){}^`@-]{1,3})?$")
SHORT_BAD = re.compile(r"[^A-Z0-9_$~!#%&'(){}^`@-]")


def fat_time(t):
    return ((t.hour << 11) | (t.minute << 5) | (t.second // 2),
            ((t.year - 1980) << 9) | (t.month << 5) | t.day)


def lfn_checksum(short11):
    total = 0
    for byte in short11:
        total = (((total & 1) << 7) + (total >> 1) + byte) & 0xFF
    return total


def short_names(children):
    """{id(child): (11-byte short name, needs an LFN entry)}."""
    out, used = {}, set()
    for child in sorted(children, key=lambda c: c.name.lower()):
        name = child.name
        if SHORT_OK.match(name.upper()):
            stem, _dot, ext = name.upper().partition(".")
            short = stem.ljust(8).encode() + ext.ljust(3).encode()
            if short not in used:
                used.add(short)
                out[id(child)] = (short, name != name.upper())
                continue
        stem, dot, ext = name.rpartition(".")
        if not dot or not stem:
            stem, ext = name, ""
        stem = SHORT_BAD.sub("", stem.upper().replace(" ", "")) or "_"
        ext = SHORT_BAD.sub("", ext.upper().replace(" ", ""))[:3]
        n = 1
        while True:
            tail = "~%d" % n
            short = (stem[:8 - len(tail)] + tail).ljust(8).encode() + ext.ljust(3).encode()
            if short not in used:
                break
            n += 1
        used.add(short)
        out[id(child)] = (short, True)
    return out


def lfn_entries(name, checksum):
    units = name.encode("utf-16-le")
    chars = [units[i:i + 2] for i in range(0, len(units), 2)]
    if len(chars) > 255:
        raise ValueError("%s is longer than 255 characters" % name)
    if len(chars) % 13:
        chars.append(b"\x00\x00")
    while len(chars) % 13:
        chars.append(b"\xff\xff")
    pieces = [chars[i:i + 13] for i in range(0, len(chars), 13)]
    entries = []
    for seq, piece in enumerate(pieces, 1):
        order = seq | (0x40 if seq == len(pieces) else 0)
        e = (bytes([order]) + b"".join(piece[0:5]) + bytes([0x0F, 0, checksum])
             + b"".join(piece[5:11]) + b"\x00\x00" + b"".join(piece[11:13]))
        entries.append(e)
    return list(reversed(entries))


def dir_entry(short11, attr, cluster, size, when):
    tm, dt = fat_time(when)
    return (short11 + struct.pack("<BBBHHHHHHHI", attr, 0, 0, tm, dt, dt, 0, tm, dt,
                                  cluster, size))


def fat12_set(fat, n, value):
    off = n * 3 // 2
    if n % 2 == 0:
        fat[off] = value & 0xFF
        fat[off + 1] = (fat[off + 1] & 0xF0) | ((value >> 8) & 0x0F)
    else:
        fat[off] = (fat[off] & 0x0F) | ((value << 4) & 0xF0)
        fat[off + 1] = (value >> 4) & 0xFF


def fat12_get(fat, n):
    off = n * 3 // 2
    v = fat[off] | (fat[off + 1] << 8)
    return v >> 4 if n % 2 else v & 0xFFF


def build_floppy(items, label, out_path):
    when = build_time()
    root = build_tree(items)
    image = bytearray(FLOPPY_BYTES)
    fat = bytearray(SPF * BPS)
    fat12_set(fat, 0, 0xFF0)
    fat12_set(fat, 1, 0xFFF)
    next_cluster = [2]

    def allocate(nbytes):
        count = max(1, -(-nbytes // (BPS * SPC)))
        first = next_cluster[0]
        if first + count - 1 > CLUSTERS + 1:
            raise ValueError("the content does not fit on a 1.44 MB floppy; use an ISO")
        for c in range(first, first + count):
            fat12_set(fat, c, c + 1 if c < first + count - 1 else 0xFFF)
        next_cluster[0] += count
        return first, count

    def cluster_offset(c):
        return (DATA_START + (c - 2) * SPC) * BPS

    def entries_for(entry, self_cluster, parent_cluster):
        names = short_names(entry.children.values())
        records = []
        if self_cluster is not None:
            records.append(dir_entry(b".          ", 0x10, self_cluster, 0, when))
            records.append(dir_entry(b"..         ", 0x10, parent_cluster or 0, 0, when))
        placed = []
        for child in sorted(entry.children.values(), key=lambda c: c.name.lower()):
            short, needs_lfn = names[id(child)]
            lfn = lfn_entries(child.name, lfn_checksum(short)) if needs_lfn else []
            placed.append((child, short, lfn))
        return records, placed

    def write_dir(entry, region_offset, capacity, self_cluster, parent_cluster, volume_label):
        records, placed = entries_for(entry, self_cluster, parent_cluster)
        if volume_label:
            vol = D_CHARS.sub("_", volume_label.upper())[:11].ljust(11).encode()
            records.insert(0, dir_entry(vol, 0x08, 0, 0, when))
        for child, short, lfn in placed:
            if child.is_dir:
                needed = (2 + sum(1 + len(l) for l in lfn_list(child))) * 32
                first, count = allocate(needed)
                write_dir(child, cluster_offset(first), count * BPS * SPC, first,
                          self_cluster, None)
                records.extend(lfn)
                records.append(dir_entry(short, 0x10, first, 0, when))
            else:
                size = child.size()
                first = 0
                if size:
                    first, _count = allocate(size)
                    data = b"".join(child.chunks())
                    offset = cluster_offset(first)
                    image[offset:offset + len(data)] = data
                records.extend(lfn)
                records.append(dir_entry(short, 0x20, first, size, when))
        blob = b"".join(records)
        if len(blob) > capacity:
            raise ValueError("too many names in one folder for a FAT12 floppy")
        image[region_offset:region_offset + len(blob)] = blob

    def lfn_list(entry):
        names = short_names(entry.children.values())
        return [lfn_entries(c.name, lfn_checksum(names[id(c)][0])) if names[id(c)][1] else []
                for c in entry.children.values()]

    write_dir(root, ROOT_START * BPS, ROOT_ENTRIES * 32, None, None, label)

    serial = int.from_bytes(hashlib.sha256(when.isoformat().encode() + label.encode()).digest()[:4],
                            "little") if os.environ.get("SOURCE_DATE_EPOCH") else \
        int.from_bytes(uuid.uuid4().bytes[:4], "little")
    boot = bytearray(BPS)
    boot[0:3] = b"\xeb\x3c\x90"
    boot[3:11] = b"MKMEDIA "
    boot[11:36] = struct.pack("<HBHBHHBHHHII", BPS, SPC, RESERVED, NFATS, ROOT_ENTRIES,
                              TOTAL, 0xF0, SPF, 18, 2, 0, 0)
    boot[36:62] = (struct.pack("<BBBI", 0, 0, 0x29, serial)
                   + D_CHARS.sub("_", label.upper())[:11].ljust(11).encode() + b"FAT12   ")
    boot[62:66] = b"\xcd\x18\xeb\xfe"          # INT 18h: try the next boot device
    boot[510:512] = b"\x55\xaa"
    image[0:BPS] = boot
    for n in range(NFATS):
        start = (RESERVED + n * SPF) * BPS
        image[start:start + len(fat)] = fat
    with open(out_path, "wb") as fh:
        fh.write(image)
    return FLOPPY_BYTES


def read_floppy(path):
    """(label, {path: data}) from a FAT12 image."""
    with open(path, "rb") as fh:
        image = fh.read()
    if len(image) < 512 or image[510:512] != b"\x55\xaa":
        raise ValueError("%s has no boot sector signature" % path)
    bps, spc, reserved, nfats, root_entries, total, _media, spf = struct.unpack(
        "<HBHBHHBH", image[11:24])
    fat = image[reserved * bps:(reserved + spf) * bps]
    root_start = (reserved + nfats * spf) * bps
    data_start = root_start + root_entries * 32
    label = image[43:54].decode("ascii", "replace").strip()
    files = {}

    def chain(first):
        c, out = first, []
        while 2 <= c < 0xFF8 and len(out) < 4096:
            out.append(c)
            c = fat12_get(fat, c)
        return out

    def read_chain(first, size=None):
        data = b"".join(image[data_start + (c - 2) * spc * bps:
                              data_start + (c - 1) * spc * bps] for c in chain(first))
        return data if size is None else data[:size]

    def walk(blob, prefix):
        lfn_parts = []
        for i in range(0, len(blob), 32):
            e = blob[i:i + 32]
            if e[0] == 0:
                break
            if e[0] == 0xE5:
                lfn_parts = []
                continue
            if e[11] == 0x0F:
                part = e[1:11] + e[14:26] + e[28:32]
                lfn_parts.insert(0, part.decode("utf-16-le").split("\x00")[0].replace(chr(0xFFFF), ""))
                continue
            attr = e[11]
            short = e[0:8].decode("ascii", "replace").rstrip()
            ext = e[8:11].decode("ascii", "replace").rstrip()
            name = "".join(lfn_parts) or (short + ("." + ext if ext else ""))
            lfn_parts = []
            if attr & 0x08 or short in (".", ".."):
                continue
            cluster, size = struct.unpack("<HI", e[26:32])
            if attr & 0x10:
                walk(read_chain(cluster), prefix + name + "/")
            else:
                files[prefix + name] = read_chain(cluster, size) if size else b""

    walk(image[root_start:data_start], "")
    return label, files


# ---------------------------------------------------------------- commands

def guard_output(path, force):
    if os.path.exists(path) and not force:
        raise ValueError("%s exists; pass --force to replace it" % path)


def report(path, size, label, items):
    print("%s: %d bytes, label %s, %d file(s)" % (path, size, label, len(items)))
    for name, _src in items:
        print("  " + name)


def cmd_iso(a):
    items = collect_items(a.file, a.dir)
    guard_output(a.out, a.force)
    report(a.out, build_iso(items, a.label, a.out), a.label, items)
    return EXIT_OK


def cmd_floppy(a):
    items = collect_items(a.file, a.dir)
    guard_output(a.out, a.force)
    report(a.out, build_floppy(items, a.label, a.out), a.label, items)
    return EXIT_OK


def cmd_seed(a):
    with open(a.user_data, "rb") as fh:
        user_data = fh.read()
    if a.meta_data:
        with open(a.meta_data, "rb") as fh:
            meta_data = fh.read()
    else:
        meta_data = ("instance-id: %s\nlocal-hostname: %s\n" % (
            a.instance_id or "iid-" + uuid.uuid4().hex[:12], a.hostname)).encode()
    if not re.search(rb"(?m)^\s*instance-id\s*:", meta_data):
        raise ValueError("meta-data must contain an instance-id (cloud-init uses it to "
                         "decide whether this is a first boot)")
    items = [("user-data", user_data), ("meta-data", meta_data)]
    if a.network_config:
        with open(a.network_config, "rb") as fh:
            items.append(("network-config", fh.read()))
    guard_output(a.out, a.force)
    fmt = a.format or ("floppy" if a.out.lower().endswith((".flp", ".img", ".vfd")) else "iso")
    build = build_floppy if fmt == "floppy" else build_iso
    report(a.out, build(items, "cidata", a.out), "cidata", items)
    return EXIT_OK


def detect(path):
    size = os.path.getsize(path)
    with open(path, "rb") as fh:
        head = fh.read(512)
        fh.seek(16 * SECTOR + 1)
        iso_magic = fh.read(5)
    if iso_magic == b"CD001":
        return "iso"
    if head[510:512] == b"\x55\xaa" and b"FAT1" in head[54:62] and size == FLOPPY_BYTES:
        return "floppy"
    raise ValueError("%s is neither an ISO 9660 image nor a FAT12 floppy" % path)


def cmd_list(a):
    if detect(a.image) == "iso":
        label, files = read_iso(a.image)
        print("ISO 9660, label %s" % label)
        for name, (_off, size) in sorted(files.items()):
            print("%10d  %s" % (size, name))
    else:
        label, files = read_floppy(a.image)
        print("FAT12 floppy, label %s" % label)
        for name, data in sorted(files.items()):
            print("%10d  %s" % (len(data), name))
    return EXIT_OK


def cmd_extract(a):
    if detect(a.image) == "iso":
        _label, files = read_iso(a.image)
        if a.name not in files:
            raise ValueError("%s is not in %s" % (a.name, a.image))
        offset, size = files[a.name]
        with open(a.image, "rb") as fh:
            fh.seek(offset)
            data = fh.read(size)
    else:
        _label, files = read_floppy(a.image)
        if a.name not in files:
            raise ValueError("%s is not in %s" % (a.name, a.image))
        data = files[a.name]
    if a.out in (None, "-"):
        sys.stdout.buffer.write(data)
        sys.stdout.flush()
    else:
        with open(a.out, "wb") as fh:
            fh.write(data)
        print("%s: %d bytes" % (a.out, len(data)))
    return EXIT_OK


def build_parser():
    ap = argparse.ArgumentParser(description="Build ISO and FAT12 floppy images for VMs")
    ap.add_argument("--version", action="version", version="mkmedia.py " + __version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def content(p, default_label):
        p.add_argument("out")
        p.add_argument("--label", default=default_label)
        p.add_argument("--file", action="append", metavar="NAME=SOURCE",
                       help="add one file at NAME (folders with /)")
        p.add_argument("--dir", action="append", metavar="FOLDER",
                       help="add a folder's contents at the root")
        p.add_argument("--force", action="store_true", help="replace an existing image")

    p = sub.add_parser("iso", help="ISO 9660 + Joliet image")
    content(p, "PAYLOAD")
    p.set_defaults(func=cmd_iso)
    p = sub.add_parser("floppy", help="1.44 MB FAT12 image with long names")
    content(p, "FLOPPY")
    p.set_defaults(func=cmd_floppy)

    p = sub.add_parser("seed", help="cloud-init NoCloud seed (label cidata)")
    p.add_argument("out", help="seed.iso, or seed.flp for a FAT floppy")
    p.add_argument("--user-data", required=True)
    p.add_argument("--meta-data")
    p.add_argument("--network-config")
    p.add_argument("--instance-id")
    p.add_argument("--hostname", default="vmlab")
    p.add_argument("--format", choices=("iso", "floppy"))
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_seed)

    p = sub.add_parser("list", help="list an image's files")
    p.add_argument("image")
    p.set_defaults(func=cmd_list)
    p = sub.add_parser("extract", help="copy one file out of an image")
    p.add_argument("image")
    p.add_argument("name")
    p.add_argument("out", nargs="?")
    p.set_defaults(func=cmd_extract)
    return ap


def safe_streams():
    """File names can hold characters the host console cannot encode."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass


def main(argv=None):
    safe_streams()
    a = build_parser().parse_args(argv)
    try:
        return a.func(a)
    except (OSError, ValueError) as exc:
        print("mkmedia: %s" % exc, file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
