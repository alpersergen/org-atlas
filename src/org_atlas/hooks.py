"""Optional git pre-commit / pre-push hook helpers for Org Atlas."""

from __future__ import annotations

import hashlib
import shlex
import stat
import subprocess
from pathlib import Path
from typing import Any

import httpx

from org_atlas.config import HookSettings
from org_atlas.models import RelationType, SubjectType
from org_atlas.repo_scan import has_repo_metadata, scan_repository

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


def sync_repo_metadata(
    *,
    repo_dir: Path,
    url: str,
    token: str,
    subject_name: str,
    subject_type: SubjectType = SubjectType.REPO,
    strict: bool = False,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Scan local ADRs and interactions and push them to Org Atlas."""
    resolved_url = url.rstrip("/").removesuffix("/mcp")
    headers = {"Authorization": f"Bearer {token}"}

    def _request(method: str, path: str, payload: dict[str, Any] | None = None) -> httpx.Response:
        full_url = f"{resolved_url}{path}"
        if http_client is not None:
            return http_client.request(method, full_url, headers=headers, json=payload)
        with httpx.Client(timeout=10.0) as client:
            return client.request(method, full_url, headers=headers, json=payload)

    known_subjects: set[str] | None = None
    has_dep_manifest = any(
        (repo_dir / f).is_file() for f in ("pyproject.toml", "package.json", "go.mod")
    ) or any(repo_dir.glob("*.csproj"))
    if has_dep_manifest:
        try:
            s_resp = _request("GET", "/api/subjects")
            if s_resp.status_code == 200:
                known_subjects = {
                    str(s.get("name") or "") for s in s_resp.json().get("subjects", []) if s.get("name")
                }
        except Exception:
            if strict:
                raise
            known_subjects = None

    decisions, interactions = scan_repository(
        repo_dir,
        subject_name=subject_name,
        subject_type=subject_type,
        known_subjects=known_subjects,
    )
    sent_decisions = 0
    sent_interactions = 0
    try:
        for dec in decisions:
            r = _request(
                "POST",
                "/api/decisions",
                {
                    "subject_name": dec.subject_name,
                    "subject_type": dec.subject_type.value,
                    "adr_key": dec.adr_key,
                    "title": dec.title,
                    "context": dec.context,
                    "decision": dec.decision,
                    "consequences": dec.consequences,
                    "status": dec.status.value,
                    "author_handle": dec.author_handle,
                    "source": "git_hook:adr",
                    "source_path": dec.source_path,
                    "source_url": dec.source_url,
                    "decided_at": dec.decided_at,
                },
            )
            r.raise_for_status()
            sent_decisions += 1
        for inter in interactions:
            r = _request(
                "POST",
                "/api/interactions",
                {
                    "source_subject_name": inter.source_subject_name,
                    "source_subject_type": inter.source_subject_type.value,
                    "target_subject_name": inter.target_subject_name,
                    "target_subject_type": inter.target_subject_type.value,
                    "relation": inter.relation.value,
                    "summary": inter.summary,
                    "protocol": inter.protocol,
                    "source": "git_hook:scan",
                    "reference_ref": inter.reference_ref,
                    "confidence": inter.confidence,
                },
            )
            r.raise_for_status()
            sent_interactions += 1
    except Exception as exc:
        if strict:
            raise RuntimeError(f"Failed to sync repo metadata: {exc}") from exc
        return {
            "decisions_sent": sent_decisions,
            "interactions_sent": sent_interactions,
            "error": str(exc),
        }
    return {"decisions_sent": sent_decisions, "interactions_sent": sent_interactions}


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
    sync_repo: bool = True,
    http_client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Send an inferred responsibility update from a git hook to Org Atlas."""
    resolved_dir = (repo_dir or Path.cwd()).resolve()
    cfg = HookSettings()
    resolved_url = (url or cfg.url or "http://127.0.0.1:8765").rstrip("/")
    # Strip trailing /mcp if the user reused their MCP URL env var
    resolved_url = resolved_url.removesuffix("/mcp")
    resolved_token = token or cfg.token

    if not resolved_token:
        msg = "ORG_ATLAS_TOKEN is not set; skipping Org Atlas hook submission."
        if strict:
            raise RuntimeError(msg)
        return {"sent": False, "skipped": True, "reason": msg}

    ctx = detect_git_context(resolved_dir, staged=staged)
    source = (label or ("git_hook:pre_commit" if staged else "git_hook:pre_push")).strip()
    final_subject = (subject_name or cfg.subject or ctx["repo_name"]).strip()
    final_summary = (
        summary
        or cfg.summary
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
        result: dict[str, Any] = {
            "sent": True,
            "skipped": False,
            "source": source,
            "status_code": resp.status_code,
            "response": body,
        }
        if sync_repo and has_repo_metadata(resolved_dir):
            result["repo_sync"] = sync_repo_metadata(
                repo_dir=resolved_dir,
                url=resolved_url,
                token=resolved_token,
                subject_name=final_subject,
                subject_type=subject_type,
                strict=strict,
                http_client=http_client,
            )
        return result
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
