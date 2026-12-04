#!/usr/bin/env python3
"""Build a GitHub review payload whose inline comments all land on the PR diff.

GitHub rejects a whole review when one comment is off the diff, and accepts a
comment pinned to a stale SHA only to show it as outdated. This checks every
anchor against the live diff's RIGHT-side hunks, pins the head SHA, flags
wording the review conventions rule out, and prints the review as it will read.

usage: review_payload.py --pr N --spec SPEC.json --out PAYLOAD.json [--repo OWNER/NAME]
                         [--diff FILE --head SHA]
       review_payload.py --self-test

SPEC.json: {"event": "COMMENT", "body": "...",
            "comments": [{"path": "...", "line": 12, "start_line": 10, "body": "..."}]}
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
STYLE_RULES = [
    ("—", "em dash"),
    (r"(?i)^\s*(thanks|thank you)\b", "thank-you opener"),
    (r"(?i)\bhappy to help\b", "'happy to help' sign-off"),
    (
        r"(?i)\bI (tested|verified|checked) (it|this|that|everything)\b",
        "what-I-tested preamble",
    ),
]


def right_side_hunks(diff: str) -> dict[str, list[set[int]]]:
    """Per file, the RIGHT-side line numbers of each hunk (added and context lines).

    Hunk bodies are consumed by the line counts in their ``@@`` header, so an
    added line whose text begins ``++ `` is never mistaken for a file header.
    """
    files: dict[str, list[set[int]]] = {}
    path: str | None = None
    line = old_left = new_left = 0
    for raw in diff.splitlines():
        if old_left > 0 or new_left > 0:
            if raw.startswith("\\"):
                continue
            if path is not None and raw[:1] in ("+", " "):
                files[path][-1].add(line)
            if raw[:1] in ("+", " "):
                line += 1
                new_left -= 1
            if raw[:1] in ("-", " "):
                old_left -= 1
            continue
        if raw.startswith("+++ "):
            target = raw[4:].strip()
            path = None if target == "/dev/null" else target.removeprefix("b/")
            if path is not None:
                files.setdefault(path, [])
            continue
        match = HUNK.match(raw)
        if match:
            old_left = int(match.group(1) or 1)
            line = int(match.group(2))
            new_left = int(match.group(3) or 1)
            if path is not None:
                files[path].append(set())
    return files


def check_comment(comment: dict, hunks: dict[str, list[set[int]]]) -> str | None:
    path, line = comment.get("path"), comment.get("line")
    start = comment.get("start_line", line)
    if path not in hunks:
        return f"{path}: not in the PR diff"
    if not isinstance(line, int) or not isinstance(start, int) or start > line:
        return f"{path}: bad line range {start}-{line}"
    if not any(set(range(start, line + 1)) <= hunk for hunk in hunks[path]):
        return f"{path}:{start}-{line}: not inside one RIGHT-side hunk"
    return None


def style_problems(text: str, where: str) -> list[str]:
    return [
        f"{where}: {label}"
        for pattern, label in STYLE_RULES
        if re.search(pattern, text, flags=re.MULTILINE)
    ]


def build(spec: dict, diff: str, head: str) -> tuple[dict, list[str], list[str]]:
    hunks = right_side_hunks(diff)
    errors: list[str] = []
    warnings = style_problems(spec.get("body", ""), "body")
    comments = []
    for comment in spec.get("comments", []):
        problem = check_comment(comment, hunks)
        if problem:
            errors.append(problem)
        warnings += style_problems(
            comment.get("body", ""), f"{comment.get('path')}:{comment.get('line')}"
        )
        out = {
            "path": comment["path"],
            "line": comment["line"],
            "side": "RIGHT",
            "body": comment["body"],
        }
        start = comment.get("start_line")
        if start is not None and start != comment["line"]:
            out |= {"start_line": start, "start_side": "RIGHT"}
        comments.append(out)
    payload = {
        "commit_id": head,
        "event": spec.get("event", "COMMENT"),
        "body": spec.get("body", ""),
        "comments": comments,
    }
    if payload["event"] not in ("COMMENT", "REQUEST_CHANGES", "APPROVE"):
        errors.append(f"unknown event {payload['event']!r}")
    return payload, errors, warnings


def render(payload: dict) -> str:
    parts = [
        f"EVENT: {payload['event']}  (commit {payload['commit_id'][:9]})",
        "",
        payload["body"],
        "",
    ]
    for c in payload["comments"]:
        span = f"{c['start_line']}-{c['line']}" if "start_line" in c else str(c["line"])
        parts += [f"--- {c['path']}:{span}", c["body"], ""]
    return "\n".join(parts)


def gh(*args: str) -> str:
    return subprocess.run(
        ["gh", *args], check=True, capture_output=True, text=True
    ).stdout


def self_test() -> int:
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1,3 +1,4 @@\n ctx\n+new\n ctx2\n ctx3\n"
        "@@ -20,2 +21,2 @@\n-old\n+new2\n ctx4\n"
    )
    hunks = right_side_hunks(diff)
    tricky = (
        "diff --git a/a.md b/a.md\n--- a/a.md\n+++ b/a.md\n"
        "@@ -1 +1,3 @@\n ctx\n+++ looks like a header\n+tail\n"
    )
    cases = [
        (right_side_hunks(tricky) == {"a.md": [{1, 2, 3}]}, "'+++' body line kept"),
        (hunks == {"a.py": [{1, 2, 3, 4}, {21, 22}]}, "hunk lines parsed"),
        (
            check_comment({"path": "a.py", "line": 2}, hunks) is None,
            "added line accepted",
        ),
        (
            check_comment({"path": "a.py", "line": 4, "start_line": 1}, hunks) is None,
            "range in one hunk",
        ),
        (
            check_comment({"path": "a.py", "line": 21, "start_line": 4}, hunks)
            is not None,
            "range across hunks refused",
        ),
        (
            check_comment({"path": "a.py", "line": 10}, hunks) is not None,
            "line outside hunks refused",
        ),
        (
            check_comment({"path": "b.py", "line": 1}, hunks) is not None,
            "file outside diff refused",
        ),
        (bool(style_problems("Thanks for this — nice", "b")), "style rules fire"),
        (not style_problems("Could we decide this once?", "b"), "plain text passes"),
    ]
    payload, errors, _ = build(
        {
            "body": "x",
            "comments": [{"path": "a.py", "line": 3, "start_line": 3, "body": "y"}],
        },
        diff,
        "abc123",
    )
    cases.append(
        (
            not errors and "start_line" not in payload["comments"][0],
            "single-line range collapsed",
        )
    )
    failed = [name for ok, name in cases if not ok]
    for ok, name in cases:
        print(f"  {'ok  ' if ok else 'FAIL'}  {name}")
    print("review_payload.py self-test", "FAILED" if failed else "OK")
    return 1 if failed else 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--pr", type=int)
    parser.add_argument("--spec", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--repo", default="seqeralabs/nf-metro")
    parser.add_argument(
        "--diff", type=Path, help="use this diff instead of fetching it"
    )
    parser.add_argument("--head", help="head SHA to pin when --diff is given")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not (args.pr and args.spec and args.out):
        parser.error("--pr, --spec and --out are required")
    spec = json.loads(args.spec.read_text())
    if args.diff:
        if not args.head:
            parser.error("--head is required with --diff")
        diff, head = args.diff.read_text(), args.head
    else:
        diff = gh("pr", "diff", str(args.pr), "--repo", args.repo)
        head = gh(
            "pr",
            "view",
            str(args.pr),
            "--repo",
            args.repo,
            "--json",
            "headRefOid",
            "--jq",
            ".headRefOid",
        ).strip()
    payload, errors, warnings = build(spec, diff, head)
    print(render(payload))
    for w in warnings:
        print(f"STYLE: {w}", file=sys.stderr)
    if errors:
        for e in errors:
            print(f"ANCHOR: {e}", file=sys.stderr)
        print("payload NOT written: fix the anchors above", file=sys.stderr)
        return 1
    args.out.write_text(json.dumps(payload, indent=1) + "\n")
    print(
        f"wrote {args.out} ({len(payload['comments'])} inline comments,"
        f" head {head[:9]})",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
