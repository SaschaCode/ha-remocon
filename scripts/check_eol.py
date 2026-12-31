#!/usr/bin/env python3
"""pre-commit hook: fail when a staged change would flip a file's line-ending
style vs HEAD (e.g. CRLF -> LF), which shows up as a whole-file phantom diff
(happened once, 2026-12-31 retro). Compares blob endings (HEAD vs staged), so
it is independent of core.autocrlf / worktree conversion.
"""
import subprocess
import sys


def blob_eol(data: bytes) -> str:
    crlf = data.count(b"\r\n")
    lf = data.count(b"\n") - crlf
    if crlf and not lf:
        return "crlf"
    if lf and not crlf:
        return "lf"
    if crlf and lf:
        return "mixed"
    return "none"


def git(*args: str) -> bytes:
    return subprocess.run(["git", *args], capture_output=True, check=True).stdout


files = [f for f in sys.argv[1:] if not f.startswith("-")]
bad = []
for path in files:
    try:
        head = git("show", f"HEAD:{path}")
    except subprocess.CalledProcessError:
        continue  # new file: nothing to flip against
    staged = git("show", f":{path}")
    head_eol, staged_eol = blob_eol(head), blob_eol(staged)
    if head_eol != staged_eol and staged_eol != "none":
        bad.append(f"{path} (HEAD {head_eol} -> staged {staged_eol})")
if bad:
    print("Line-ending style would change vs HEAD: " + "; ".join(bad))
    sys.exit(1)
