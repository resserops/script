#! /usr/bin/env python3
# -*- coding: utf-8 -*-
import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

COMMENT_MARKERS = ("#", "//", "/*", "<!--", "--", ";", "%", "(*")
CODETAGS = ("TODO", "FIXME", "XXX", "HACK")


def build_codetag_re(comment_markers, codetags):
    comment_markers = "|".join(re.escape(marker) for marker in sorted(comment_markers, key=len, reverse=True))
    codetags = "|".join(re.escape(tag) for tag in codetags)
    return re.compile(rf"(?:{comment_markers})\s*(?:{codetags})(?:\([^)]*\))?\s*:.*$", re.IGNORECASE)


CODETAG_RE = build_codetag_re(COMMENT_MARKERS, CODETAGS)


def git_ls_texts():
    try:
        res = subprocess.run(
            ("git", "grep", "-I", "--files-with-matches", "--null", "--untracked", "", "--"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        print("error: git command not found", file=sys.stderr)
        sys.exit(1)

    if res.returncode not in (0, 1):
        print(f"error: failed to list git files (code: {res.returncode})", file=sys.stderr)
        if res.stderr:
            print(f"stderr:\n{res.stderr.decode(errors='replace').strip()}", file=sys.stderr)
        sys.exit(1)

    return sorted(os.fsdecode(path) for path in res.stdout.split(b"\0") if path)


def scan(path):
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            lines = f.readlines()
    except OSError:
        return []

    hits = []
    for line_num, line in enumerate(lines, 1):
        match = CODETAG_RE.search(line.rstrip("\r\n"))
        if match:
            hits.append((f"{path}:{line_num}", match.group(0)))
    return hits


def parse_args():
    parser = argparse.ArgumentParser(description="scan repository comments for actionable codetags")
    parser.add_argument(
        "-r",
        "--repo",
        type=str,
        default=os.getcwd(),
        help="path to the git repository to scan (default: current working directory)",
    )
    return parser.parse_args()


def repo_root(path):
    try:
        res = subprocess.run(
            ("git", "-C", os.fspath(path), "rev-parse", "--show-toplevel"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except FileNotFoundError:
        print("error: git command not found", file=sys.stderr)
        sys.exit(1)

    if res.returncode != 0:
        print(f"error: failed to locate git repository for '{path}' (code: {res.returncode})", file=sys.stderr)
        if res.stderr:
            print(f"stderr:\n{res.stderr.decode(errors='replace').strip()}", file=sys.stderr)
        sys.exit(1)

    return Path(os.fsdecode(res.stdout.strip()))


def main():
    args = parse_args()
    os.chdir(repo_root(Path(args.repo).resolve()))

    hits = []
    for path in git_ls_texts():
        hits.extend(scan(path))

    if not hits:
        return

    width = max(len(loc) for loc, _ in hits)
    for loc, comment in hits:
        print(f"{loc:<{width}}  {comment}")


if __name__ == "__main__":
    main()
