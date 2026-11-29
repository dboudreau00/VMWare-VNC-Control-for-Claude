#!/usr/bin/env python3
"""The repository gate: run it before every commit; CI runs it on every push.

    python tools/check.py               everything
    python tools/check.py --no-tests    static checks only

Each rule here is a rule with a check behind it, so it cannot quietly lapse:

    tests        the unit tests pass
    compile      every .py compiles
    text         text files are ASCII, LF-terminated, end with a newline
    prose        no em or en dashes in shipped prose (ASCII covers it; named here)
    skills       SKILL.md frontmatter uses only portable keys, the name matches
                 its folder, the description fits, paths and links resolve
    shared       the code blocks marked "shared" are identical in every copy
    versions     plugin.json, the CHANGELOG and every script agree
    modes        scripts with a shebang are executable in git's index
    readme       every image the README shows exists, and none is unused
    plugin       `claude plugin validate --strict` passes (skipped without claude)
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TEXT_EXT = {".py", ".md", ".json", ".yml", ".yaml", ".ps1", ".sh", ".txt", ".xml", ""}
CRLF_OK = {".cmd", ".bat"}
SKIP_DIRS = {".git", "__pycache__", "graphify-out", "out", ".test-artifacts"}
PORTABLE_KEYS = {"name", "description", "license", "compatibility", "metadata", "allowed-tools"}
DASHES = {chr(0x2014): "em dash", chr(0x2013): "en dash"}
SHARED = {
    "protected VMs": ["skills/vmware-vnc/vnc.py", "skills/vmware-vmx/vmx.py",
                      "skills/vmware-vmrun/vmctl.py"],
    "VMware tools": ["skills/vmware-vmx/vmx.py", "skills/vmware-vmrun/vmctl.py"],
}
SCRIPTS = ["skills/vmware-vnc/vnc.py", "skills/vmware-vmx/vmx.py",
           "skills/vmware-vmrun/vmctl.py", "skills/vmware-serial-console/vmserial.py",
           "skills/vmware-create-vm/mkvm.py", "skills/vmware-create-vm/mkmedia.py"]


class Report:
    def __init__(self):
        self.failures = 0

    def result(self, name, problems, note=None):
        if problems:
            self.failures += 1
            print("FAIL %-9s %d problem(s)" % (name, len(problems)))
            for p in problems[:40]:
                print("     " + p)
        else:
            print("ok   %-9s%s" % (name, " (%s)" % note if note else ""))


def rel(path):
    return os.path.relpath(path, ROOT).replace(os.sep, "/")


def files():
    for base, dirs, names in os.walk(ROOT):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for name in names:
            yield os.path.join(base, name)


def is_text(path):
    ext = os.path.splitext(path)[1].lower()
    if ext in CRLF_OK:
        return True
    name = os.path.basename(path)
    return ext in TEXT_EXT and (ext or name in ("LICENSE", ".gitattributes", ".gitignore"))


def check_tests():
    proc = subprocess.run([sys.executable, "-W", "error::ResourceWarning", "-m", "unittest",
                           "discover", "-s", "tests"], cwd=ROOT, capture_output=True,
                          text=True, errors="replace")
    tail = (proc.stderr or proc.stdout).strip().splitlines()[-3:]
    summary = " ".join(line for line in tail if line.startswith(("Ran", "OK", "FAILED")))
    if proc.returncode != 0:
        return [l for l in (proc.stderr or proc.stdout).splitlines()
                if l.startswith(("FAIL:", "ERROR:"))] or tail, summary
    return [], summary


def check_compile():
    problems = []
    for path in files():
        if path.endswith(".py"):
            try:
                with open(path, encoding="utf-8") as fh:
                    compile(fh.read(), path, "exec")
            except (SyntaxError, UnicodeDecodeError) as exc:
                problems.append("%s: %s" % (rel(path), exc))
    return problems


def check_text():
    text_problems, prose_problems = [], []
    for path in files():
        if not is_text(path):
            continue
        with open(path, "rb") as fh:
            data = fh.read()
        ext = os.path.splitext(path)[1].lower()
        if ext not in CRLF_OK and b"\r" in data:
            text_problems.append("%s: CR line endings (the repo is LF)" % rel(path))
        if data and not data.endswith(b"\n"):
            text_problems.append("%s: no newline at the end" % rel(path))
        text = data.decode("utf-8", "replace")
        for n, line in enumerate(text.splitlines(), 1):
            for ch in line:
                if ord(ch) > 127:
                    if ch in DASHES:
                        prose_problems.append("%s:%d: %s; use a full stop, comma, colon or "
                                              "parentheses" % (rel(path), n, DASHES[ch]))
                    else:
                        text_problems.append("%s:%d: non-ASCII character U+%04X"
                                             % (rel(path), n, ord(ch)))
                    break
    return text_problems, prose_problems


def frontmatter(text):
    lines = text.split("\n")
    if not lines or lines[0] != "---":
        return None, "the first line is not ---"
    meta = {}
    for i, line in enumerate(lines[1:], 1):
        if line == "---":
            return meta, i
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if not m:
            return None, "line %d of the frontmatter is not key: value" % (i + 1)
        meta[m.group(1)] = m.group(2)
    return None, "the frontmatter never closes"


def check_skills():
    problems = []
    skills_dir = os.path.join(ROOT, "skills")
    for name in sorted(os.listdir(skills_dir)):
        folder = os.path.join(skills_dir, name)
        if not os.path.isdir(folder):
            continue
        path = os.path.join(folder, "SKILL.md")
        if not os.path.isfile(path):
            problems.append("skills/%s has no SKILL.md" % name)
            continue
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        meta, end = frontmatter(text)
        if meta is None:
            problems.append("%s: %s" % (rel(path), end))
            continue
        extra = set(meta) - PORTABLE_KEYS
        if extra:
            problems.append("%s: keys %s are not portable (claude.ai accepts only %s)"
                            % (rel(path), sorted(extra), sorted(PORTABLE_KEYS)))
        if meta.get("name") != name:
            problems.append("%s: name %r does not match the folder" % (rel(path), meta.get("name")))
        if not re.match(r"^[a-z0-9]+(-[a-z0-9]+)*$", name) or len(name) > 64:
            problems.append("%s: the name must be lower-case words joined by hyphens, "
                            "64 characters at most" % rel(path))
        description = meta.get("description", "")
        if not 40 <= len(description) <= 1024:
            problems.append("%s: description is %d characters (40 to 1024)"
                            % (rel(path), len(description)))
        if len(meta.get("compatibility", "")) > 500:
            problems.append("%s: compatibility is over 500 characters" % rel(path))
        body_lines = text.count("\n") - end
        if body_lines > 500:
            problems.append("%s: %d lines; keep SKILL.md under 500 and move detail to "
                            "reference files" % (rel(path), body_lines))
        for target in re.findall(r"\$\{CLAUDE_SKILL_DIR\}/([^\s\"'`)]+)", text):
            if not os.path.exists(os.path.normpath(os.path.join(folder, target))):
                problems.append("%s: ${CLAUDE_SKILL_DIR}/%s does not exist" % (rel(path), target))
        for target in re.findall(r"\]\(([^)#\s]+)\)", text):
            if "://" in target:
                continue
            if not os.path.exists(os.path.normpath(os.path.join(folder, target))):
                problems.append("%s: link %s does not resolve" % (rel(path), target))
    return problems


def shared_block(path, label):
    with open(os.path.join(ROOT, path), encoding="utf-8") as fh:
        text = fh.read()
    m = re.search(r"^# ---- shared: %s .*?^# ---- end shared: %s ----$" % (
        re.escape(label), re.escape(label)), text, re.M | re.S)
    return m.group(0) if m else None


def check_shared():
    problems = []
    for label, paths in SHARED.items():
        blocks = {p: shared_block(p, label) for p in paths}
        for p, block in blocks.items():
            if block is None:
                problems.append("%s: no shared block %r" % (p, label))
        present = {p: b for p, b in blocks.items() if b}
        if len(set(present.values())) > 1:
            problems.append("shared block %r differs between %s" % (label, ", ".join(present)))
    return problems


def check_versions():
    problems = []
    with open(os.path.join(ROOT, ".claude-plugin", "plugin.json"), encoding="utf-8") as fh:
        plugin = json.load(fh)
    with open(os.path.join(ROOT, ".claude-plugin", "marketplace.json"), encoding="utf-8") as fh:
        market = json.load(fh)
    version = plugin.get("version")
    names = [p.get("name") for p in market.get("plugins", [])]
    if plugin.get("name") not in names:
        problems.append("marketplace.json does not list the plugin %r" % plugin.get("name"))
    with open(os.path.join(ROOT, "CHANGELOG.md"), encoding="utf-8") as fh:
        m = re.search(r"^## \[([^\]]+)\]", fh.read(), re.M)
    if not m or m.group(1) != version:
        problems.append("CHANGELOG's latest entry is %s, plugin.json says %s"
                        % (m.group(1) if m else "missing", version))
    for script in SCRIPTS:
        with open(os.path.join(ROOT, script), encoding="utf-8") as fh:
            sm = re.search(r'^__version__ = "([^"]+)"', fh.read(), re.M)
        if not sm or sm.group(1) != version:
            problems.append("%s: __version__ is %s, plugin.json says %s"
                            % (script, sm.group(1) if sm else "missing", version))
    return problems, version


def check_modes():
    if not shutil.which("git") or not os.path.isdir(os.path.join(ROOT, ".git")):
        return [], "skipped: not a git checkout"
    out = subprocess.run(["git", "ls-files", "-s"], cwd=ROOT, capture_output=True,
                         text=True).stdout
    modes = {}
    for line in out.splitlines():
        info, _tab, path = line.partition("\t")
        modes[path] = info.split()[0]
    problems = []
    for path, mode in modes.items():
        full = os.path.join(ROOT, path)
        if not os.path.isfile(full):
            continue
        with open(full, "rb") as fh:
            shebang = fh.read(2) == b"#!"
        if shebang and mode != "100755":
            problems.append("%s has a shebang but mode %s (git update-index --chmod=+x)"
                            % (path, mode))
    return problems, "%d tracked file(s)" % len(modes)


def check_readme():
    problems = []
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as fh:
        text = fh.read()
    used = set()
    for target in re.findall(r"!\[[^\]]*\]\(([^)\s]+)\)", text):
        used.add(os.path.normpath(target))
        if not os.path.exists(os.path.join(ROOT, target)):
            problems.append("README shows %s, which does not exist" % target)
    shots = os.path.join(ROOT, "docs", "screenshots")
    if os.path.isdir(shots):
        for name in sorted(os.listdir(shots)):
            if os.path.normpath("docs/screenshots/" + name) not in used:
                problems.append("docs/screenshots/%s is not used in the README" % name)
    return problems


def find_claude():
    found = shutil.which("claude")
    if found:
        return found
    for candidate in (os.path.expanduser("~/.local/bin/claude.exe"),
                      os.path.expanduser("~/.local/bin/claude")):
        if os.path.isfile(candidate):
            return candidate
    return None


def check_plugin():
    claude = find_claude()
    if not claude:
        return [], "skipped: claude CLI not found"
    proc = subprocess.run([claude, "plugin", "validate", "--strict", ROOT],
                          capture_output=True, text=True, errors="replace", timeout=300)
    if proc.returncode != 0:
        return [l for l in ((proc.stdout or "") + (proc.stderr or "")).splitlines()
                if l.strip()][-15:], None
    return [], "claude plugin validate --strict"


def main(argv=None):
    ap = argparse.ArgumentParser(description="Repository gate")
    ap.add_argument("--no-tests", action="store_true")
    ap.add_argument("--no-plugin", action="store_true", help="skip claude plugin validate")
    a = ap.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    report = Report()
    if not a.no_tests:
        problems, summary = check_tests()
        report.result("tests", problems, summary)
    report.result("compile", check_compile())
    text_problems, prose_problems = check_text()
    report.result("text", text_problems)
    report.result("prose", prose_problems)
    report.result("skills", check_skills(), "%d skills" % len(
        [d for d in os.listdir(os.path.join(ROOT, "skills"))
         if os.path.isdir(os.path.join(ROOT, "skills", d))]))
    report.result("shared", check_shared())
    problems, version = check_versions()
    report.result("versions", problems, version)
    problems, note = check_modes()
    report.result("modes", problems, note)
    report.result("readme", check_readme())
    if not a.no_plugin:
        problems, note = check_plugin()
        report.result("plugin", problems, note)
    print("gate: %s" % ("FAILED (%d check(s))" % report.failures if report.failures else "passed"))
    return 1 if report.failures else 0


if __name__ == "__main__":
    sys.exit(main())
