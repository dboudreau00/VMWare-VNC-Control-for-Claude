# Contributing

## The gate

```bash
python tools/check.py
```

It runs the unit tests and the static checks (ASCII, LF, no em or en dashes in
prose, portable SKILL.md frontmatter, resolving paths and links, shared code
blocks in sync, versions in agreement, executable scripts, README images) and
`claude plugin validate --strict` when the `claude` CLI is installed. CI runs
it on Linux, Windows and macOS with Python 3.10 and the newest 3.x, and runs
`tools/check_media.py` on Linux.

## Rules

- **Standard library only.** Each tool is one file a user can copy and run.
- **Python 3.10 or later.**
- **Keep the shared blocks identical.** The code between
  `# ---- shared: NAME` and `# ---- end shared: NAME ----` is copied into
  several tools so each runs alone; edit every copy (the gate compares them).
- **Prove VMware behaviour on VMware.** The fakes in `tests/fakes` reproduce
  what was measured; when a change depends on how VMware behaves, run it
  against a real VM and say in the skill what was measured, on what version.
- **Docs**: ASCII, no em or en dashes; a full stop, comma, colon or
  parentheses does the job. Keep each SKILL.md under 500 lines and its
  frontmatter to `name`, `description`, `license`, `compatibility`, `metadata`
  and `allowed-tools`, which is what claude.ai accepts.
- **Secrets** never in output, logs, tests or commits.
- **Commits**: conventional commits (`feat(vnc): ...`), one logical change
  each, the body saying why.
