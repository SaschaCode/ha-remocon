#!/usr/bin/env python3
"""pre-commit hook: fail when a staged change would flip a file's line-ending
style relative to the index (e.g. CRLF -> LF), which shows up as a whole-file
phantom diff (happened once, 2026-12-31 retro). Uses `git ls-files --eol`.
"""
import subprocess
import sys

files = [f for f in sys.argv[1:] if not f.startswith("-")]
if not files:
    sys.exit(0)
out = subprocess.run(
    ["git", "ls-files", "--eol", "--", *files],
    capture_output=True, text=True, check=True,
).stdout
bad = []
for line in out.splitlines():
    # format: "i/<index-eol> w/<worktree-eol> <attr>\t<path>"
    meta, _, path = line.partition("\t")
    parts = meta.split()
    if len(parts) >= 2 and parts[0].startswith("i/") and parts[1].startswith("w/"):
        if parts[0][2:] != parts[1][2:] and parts[1][2:] != "none":
            bad.append(f"{path} (index {parts[0][2:]} -> worktree {parts[1][2:]})")
if bad:
    print("Line-ending style would change vs index: " + "; ".join(bad))
    sys.exit(1)
