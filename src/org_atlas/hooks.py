"""Optional git pre-commit / pre-push hook helpers for Org Atlas."""

from __future__ import annotations

import hashlib
import os
import shlex
import stat
import subprocess
from pathlib import Path
from typing import Any

import httpx

from org_atlas.models import RelationType, SubjectType

MANAGED_MARKER = "# org-atlas-managed-hook"
SUPPORTED_HOOKS = ("pre-commit", "pre-push")


def _run_git(repo_dir: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_dir),
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0:
            return ""
        return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _resolve_hooks_dir(repo_dir: Path) -> Path:
    raw = _run_git(repo_dir, "rev-parse", "--git-path", "hooks")
    if raw:
        candidate = Path(raw)
        return candidate if candidate.is_absolute() else (repo_dir / candidate)
    return repo_dir / ".git" / "hooks"


def detect_git_context(repo_dir: Path, *, staged: bool = False) -> dict[str, Any]:
    """Collect lightweight, secret-free git metadata (never reads file contents)."""
    toplevel = _run_git(repo_dir, "rev-parse", "--show-toplevel")
    repo_name = Path(toplevel).name if toplevel else repo_dir.resolve().name
    branch = _run_git(repo_dir, "rev-parse", "--abbrev-ref", "HEAD") or "detached"
    head_sha = _run_git(repo_dir, "rev-parse", "--short", "HEAD")
    commit_subject = "" if staged else _run_git(repo_dir, "log", "-1", "--pretty=%s")

    if staged:
        raw_files = _run_git(repo_dir, "diff", "--cached", "--name-only")
    else:
        raw_files = _run_git(repo_dir, "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD")
    files = [line.strip() for line in raw_files.splitlines() if line.strip()]

    return {
        "repo_name": repo_name,
        "branch": branch,
        "head_sha": head_sha,
        "commit_subject": commit_subject,
        "files": files,
    }


def _summarize_areas(files: list[str]) -> str:
    if not files:
        return ""
    areas: list[str] = []
    for path in files:
        parts = path.replace("\\", "/").split("/")
        area = "/".join(parts[:2]) if len(parts) > 1 else parts[0]
        if area not in areas:
            areas.append(area)
    shown = ", ".join(areas[:4])
    if len(areas) > 4:
        shown += f", +{len(areas) - 4} more"
    return shown


def build_git_summary(ctx: dict[str, Any], *, staged: bool = False) -> str:
    """Build a concise, secret-free 1-sentence summary from git metadata."""
    files: list[str] = list(ctx.get("files") or [])
    branch = ctx.get("branch") or "HEAD"
    subject = (ctx.get("commit_subject") or "").strip()
    areas = _summarize_areas(files)

    if staged:
        if areas:
            text = f"Staged {len(files)} file(s) on {branch} touching {areas}."
        else:
            text = f"Staged changes on {branch} in {ctx.get('repo_name', 'repo')}."
    else:
        if subject and areas:
            text = f"{subject} ({len(files)} file(s) touching {areas})."
        elif subject:
            text = f"{subject} (on {branch})."
        elif areas:
            text = f"Updated {len(files)} file(s) on {branch} touching {areas}."
        else:
            text = f"Updated {ctx.get('repo_name', 'repo')} on branch {branch}."
    return text[:240]


def _default_reference_ref(ctx: dict[str, Any], *, staged: bool) -> str:
    repo = ctx.get("repo_name") or "repo"
    branch = ctx.get("branch") or "HEAD"
    sha = ctx.get("head_sha") or ""
    files = "\n".join(sorted(ctx.get("files") or []))
    digest_input = f"{repo}|{branch}|{sha if not staged else ''}|{files}".encode("utf-8")
    digest = hashlib.sha256(digest_input).hexdigest()[:12]
    kind = "staged" if staged else (sha or "head")
    return f"git:{repo}:{branch}:{kind}:{digest}"


def submit_hook_update(
    *,
    repo_dir: Path | None = None,
    url: str | None = None,
    token: str | None = None,
    subject_name: str | None = None,
    subject_type: SubjectType = SubjectType.REPO,
    relation: RelationType = RelationType.MAINTAINS,
    label: str | None = None,
    summary: str | None = None,
    reference_ref: str | None = None,
    person_handle: str | None = None,
    staged: bool = False,
    strict: bool = False,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send an inferred responsibility update from a git hook to Org Atlas."""
    resolved_dir = (repo_dir or Path.cwd()).resolve()
    resolved_url = (url or os.environ.get("ORG_ATLAS_URL") or "http://127.0.0.1:8765").rstrip("/")
    # Strip trailing /mcp if the user reused their MCP URL env var
    if resolved_url.endswith("/mcp"):
        resolved_url = resolved_url[:-4]
    elif resolved_url.endswith("/mcp/"):
        resolved_url = resolved_url[:-5]
    resolved_token = token or os.environ.get("ORG_ATLAS_TOKEN")

    if not resolved_token:
        msg = "ORG_ATLAS_TOKEN is not set; skipping Org Atlas hook submission."
        if strict:
            raise RuntimeError(msg)
        return {"sent": False, "skipped": True, "reason": msg}

    ctx = detect_git_context(resolved_dir, staged=staged)
    source = (label or ("git_hook:pre_commit" if staged else "git_hook:pre_push")).strip()
    final_subject = (subject_name or os.environ.get("ORG_ATLAS_SUBJECT") or ctx["repo_name"]).strip()
    final_summary = (
        summary
        or os.environ.get("ORG_ATLAS_SUMMARY")
        or build_git_summary(ctx, staged=staged)
    ).strip()
    final_ref = (reference_ref or _default_reference_ref(ctx, staged=staged)).strip()

    payload: dict[str, Any] = {
        "subject_name": final_subject,
        "subject_type": subject_type.value,
        "relation": relation.value,
        "summary": final_summary,
        "source": source,
        "reference_ref": final_ref,
        "deduplicate": True,
    }
    if person_handle:
        payload["person_handle"] = person_handle.strip().lower().lstrip("@")

    endpoint = f"{resolved_url}/api/responsibilities"
    headers = {"Authorization": f"Bearer {resolved_token}"}
    try:
        if http_client is not None:
            resp = http_client.post(endpoint, headers=headers, json=payload)
        else:
            with httpx.Client(timeout=10.0) as client:
                resp = client.post(endpoint, headers=headers, json=payload)
        resp.raise_for_status()
        body = resp.json()
        return {"sent": True, "skipped": False, "source": source, "status_code": resp.status_code, "response": body}
    except Exception as exc:
        if strict:
            raise RuntimeError(f"Failed to submit Org Atlas hook update: {exc}") from exc
        return {"sent": False, "skipped": True, "reason": str(exc)}


def install_git_hook(
    repo_dir: Path,
    *,
    hook_name: str = "pre-commit",
    label: str | None = None,
    force: bool = False,
) -> Path:
    """Install a managed Org Atlas git hook into ``.git/hooks/<hook_name>``."""
    if hook_name not in SUPPORTED_HOOKS:
        raise ValueError(f"Unsupported hook '{hook_name}'. Choose one of: {', '.join(SUPPORTED_HOOKS)}")

    hooks_dir = _resolve_hooks_dir(repo_dir)
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / hook_name

    if hook_path.exists():
        existing = hook_path.read_text(encoding="utf-8", errors="replace")
        if MANAGED_MARKER not in existing and not force:
            raise FileExistsError(
                f"Existing non-Org-Atlas hook found at {hook_path}. Pass --force to overwrite."
            )

    source_label = label or ("git_hook:pre_commit" if hook_name == "pre-commit" else "git_hook:pre_push")
    staged_flag = "--staged " if hook_name == "pre-commit" else ""
    script = (
        "#!/bin/sh\n"
        f"{MANAGED_MARKER}\n"
        "# Optional, fail-open Org Atlas responsibility update hook.\n"
        "# Set ORG_ATLAS_URL and ORG_ATLAS_TOKEN in your environment to enable.\n"
        'if [ "${ORG_ATLAS_SKIP_HOOK:-0}" = "1" ]; then exit 0; fi\n'
        "if command -v org-atlas >/dev/null 2>&1; then\n"
        f"  org-atlas hook submit {staged_flag}--label {shlex.quote(source_label)} || true\n"
        "fi\n"
        "exit 0\n"
    )
    hook_path.write_text(script, encoding="utf-8", newline="\n")
    try:
        mode = hook_path.stat().st_mode
        hook_path.chmod(mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    except OSError:
        pass
    return hook_path


def uninstall_git_hook(repo_dir: Path, *, hook_name: str = "pre-commit") -> bool:
    """Remove a managed Org Atlas git hook (refuses to delete third-party hooks)."""
    if hook_name not in SUPPORTED_HOOKS:
        raise ValueError(f"Unsupported hook '{hook_name}'. Choose one of: {', '.join(SUPPORTED_HOOKS)}")

    hook_path = _resolve_hooks_dir(repo_dir) / hook_name
    if not hook_path.exists():
        return False

    content = hook_path.read_text(encoding="utf-8", errors="replace")
    if MANAGED_MARKER not in content:
        raise ValueError(
            f"Refusing to remove {hook_path}: it does not appear to be managed by Org Atlas."
        )
    hook_path.unlink()
    return True
