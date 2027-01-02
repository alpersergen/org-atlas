#!/usr/bin/env python3
"""Helper script to bump VERSION, refresh uv.lock, commit, tag, and push releases."""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
_VERSION_FILE = _REPO_ROOT / "VERSION"
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")


def compute_next_version(current: str, target: str) -> str:
    """Resolve 'current', 'patch', 'minor', 'major', or explicit X.Y.Z."""
    cur = current.strip()
    match = _SEMVER_RE.match(cur)
    if not match:
        raise ValueError(f"Invalid current VERSION {cur!r}; expected X.Y.Z.")
    major, minor, patch = (int(part) for part in match.groups())

    key = target.strip().lower()
    if key == "current":
        return cur
    if key == "patch":
        return f"{major}.{minor}.{patch + 1}"
    if key == "minor":
        return f"{major}.{minor + 1}.0"
    if key == "major":
        return f"{major + 1}.0.0"
    if _SEMVER_RE.match(key):
        return key
    raise ValueError(
        f"Invalid target {target!r}; choose current, patch, minor, major, or X.Y.Z."
    )


def _run(cmd: list[str], *, capture: bool = False) -> str:
    proc = subprocess.run(
        cmd,
        cwd=str(_REPO_ROOT),
        check=True,
        capture_output=capture,
        text=True,
    )
    return proc.stdout.strip() if capture else ""


def _tag_exists(tag: str) -> bool:
    proc = subprocess.run(
        ["git", "show-ref", "--verify", "--quiet", f"refs/tags/{tag}"],
        cwd=str(_REPO_ROOT),
        check=False,
    )
    return proc.returncode == 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Tag and push the current VERSION, or bump VERSION first."
    )
    parser.add_argument(
        "bump",
        nargs="?",
        default="current",
        help="current (default), patch, minor, major, or explicit X.Y.Z.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print planned actions without changing files or git state.",
    )
    parser.add_argument(
        "--no-push",
        action="store_true",
        help="Commit (if bumped) and create tag locally without pushing.",
    )
    parser.add_argument(
        "--remote",
        default="origin",
        help="Git remote to push to (default: origin).",
    )
    args = parser.parse_args()

    if not _VERSION_FILE.is_file():
        print(f"ERROR: {_VERSION_FILE} not found.", file=sys.stderr)
        return 1

    current = _VERSION_FILE.read_text(encoding="utf-8").strip()
    try:
        new_version = compute_next_version(current, args.bump)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    tag = f"v{new_version}"
    bumped = new_version != current

    dirty = _run(["git", "status", "--porcelain"], capture=True)
    tag_present = _tag_exists(tag)

    if dirty:
        if args.dry_run:
            print("WARNING: working tree is not clean (real run would abort).")
        else:
            print("ERROR: working tree is not clean. Commit or stash changes first.", file=sys.stderr)
            return 1

    if tag_present:
        if args.dry_run:
            print(f"WARNING: tag {tag} already exists (real run would abort).")
        else:
            print(f"ERROR: tag {tag} already exists.", file=sys.stderr)
            return 1

    if args.dry_run:
        print(f"[dry-run] current={current} target={args.bump} -> version={new_version} tag={tag}")
        if bumped:
            print(f"[dry-run] write {new_version} to VERSION")
            print("[dry-run] run: uv lock")
            print("[dry-run] run: git add VERSION uv.lock")
            print(f'[dry-run] run: git commit -m "chore: release {tag}"')
        print(f'[dry-run] run: git tag -a {tag} -m "Release {tag}"')
        if not args.no_push:
            push_refs = ["HEAD", tag] if bumped else [tag]
            print(f"[dry-run] run: git push {args.remote} {' '.join(push_refs)}")
        return 0

    if bumped:
        _VERSION_FILE.write_text(f"{new_version}\n", encoding="utf-8", newline="\n")
        _run(["uv", "lock"])
        _run(["git", "add", "VERSION", "uv.lock"])
        _run(["git", "commit", "-m", f"chore: release {tag}"])

    _run(["git", "tag", "-a", tag, "-m", f"Release {tag}"])

    if not args.no_push:
        push_cmd = ["git", "push", args.remote]
        if bumped:
            push_cmd.append("HEAD")
        push_cmd.append(tag)
        _run(push_cmd)

    action = "created locally" if args.no_push else f"pushed to {args.remote}"
    print(f"Release {tag} {action}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
