#!/usr/bin/env python3
"""Optional agent PreToolUse / PostToolUse hook for Org Atlas pre-push summaries.

Compatible with both Antigravity (camelCase hook payloads) and Claude Code
(snake_case hook payloads). Uses only the Python standard library and fails open.

Flow:
  1. On `git push` (or `git commit` when ORG_ATLAS_HOOK_ON_COMMIT=true), checks
     whether the current HEAD has already been summarized in Org Atlas or already
     nudged once.
  2. If neither, denies ONCE with a prompt asking the agent to write a 1-2
     sentence, secret-free summary and call `propose_responsibility` with
     `source="agent_pre_push"` (or run `org-atlas hook submit --label agent_pre_push --summary "..."`).
  3. On `PostToolUse` after `propose_responsibility` or `org-atlas hook submit`
     succeeds, marks the current HEAD as logged so the subsequent push proceeds.
  4. Re-running `git push` even without logging also proceeds (1-nudge fail-open).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

_GIT_PUSH_RE = re.compile(r"\bgit\s+(?:-[^\s]+\s+)*push\b")
_GIT_COMMIT_RE = re.compile(r"\bgit\s+(?:-[^\s]+\s+)*commit\b")

_NUDGE_REASON = (
    "Before pushing, summarize what you worked on in 1-2 concise, secret-free sentences "
    "and call the Org Atlas MCP tool `propose_responsibility` with `source='agent_pre_push'` "
    "(or run `org-atlas hook submit --label agent_pre_push --summary \"...\"`). "
    "If you made an architectural decision, also call `record_decision`; if you added or changed "
    "cross-repo/service interactions, call `propose_interaction`. Then retry your git push. "
    "(Re-running git push directly will proceed if Org Atlas is unavailable.)"
)


def _detect_schema(payload: dict[str, Any]) -> str:
    if "hookEventName" in payload or "toolCall" in payload:
        return "antigravity"
    if "hook_event_name" in payload or "tool_name" in payload:
        return "claude"
    return "antigravity"


def _extract_fields(payload: dict[str, Any], schema: str) -> tuple[str, str, str, str, bool]:
    if schema == "antigravity":
        event = str(payload.get("hookEventName") or "")
        tool_call = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
        tool_name = str(tool_call.get("name") or "")
        args = tool_call.get("args") if isinstance(tool_call.get("args"), dict) else {}
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        cwd = str(payload.get("cwd") or os.getcwd())
        had_error = bool(payload.get("error"))
    else:
        event = str(payload.get("hook_event_name") or "")
        tool_name = str(payload.get("tool_name") or "")
        tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
        cmd = str(tool_input.get("command") or tool_input.get("CommandLine") or "")
        cwd = str(payload.get("cwd") or os.getcwd())
        tool_resp = payload.get("tool_response")
        had_error = bool(
            payload.get("error")
            or (isinstance(tool_resp, dict) and tool_resp.get("is_error"))
        )
    return event, tool_name, cmd, cwd, had_error


def _run_git(cwd: str, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return ""
        return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def _current_head(cwd: str) -> str:
    return _run_git(cwd, "rev-parse", "--short", "HEAD") or "no-head"


def _state_path(cwd: str) -> Path:
    git_dir = _run_git(cwd, "rev-parse", "--git-dir")
    if git_dir:
        candidate = Path(git_dir)
        base = candidate if candidate.is_absolute() else (Path(cwd) / candidate)
        return base / "org-atlas-agent-hook.json"
    digest = hashlib.sha256(str(Path(cwd).resolve()).encode("utf-8")).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"org-atlas-agent-hook-{digest}.json"


def _load_state(path: Path) -> dict[str, Any]:
    try:
        if path.exists():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except (OSError, json.JSONDecodeError):
        pass
    return {}


def _save_state(path: Path, state: dict[str, Any]) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    except OSError:
        pass


def _allow(schema: str) -> dict[str, Any]:
    return {"decision": "allow"} if schema == "antigravity" else {}


def _deny(schema: str, reason: str) -> dict[str, Any]:
    if schema == "antigravity":
        return {"decision": "deny", "reason": reason}
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def _handle(payload: dict[str, Any]) -> dict[str, Any]:
    schema = _detect_schema(payload)
    event, tool_name, cmd, cwd, had_error = _extract_fields(payload, schema)

    if os.environ.get("ORG_ATLAS_SKIP_HOOK") == "1":
        return {} if event == "PostToolUse" else _allow(schema)

    state_file = _state_path(cwd)
    head = _current_head(cwd)

    if event == "PostToolUse":
        lower_tool = tool_name.lower()
        is_org_atlas_log = (
            any(k in lower_tool for k in ("propose_responsibility", "record_decision", "propose_interaction"))
            or "org-atlas hook submit" in cmd
            or "org-atlas scan" in cmd
        )
        if is_org_atlas_log and not had_error:
            state = _load_state(state_file)
            state["logged_sha"] = head
            _save_state(state_file, state)
        return {}

    if event == "PreToolUse":
        check_commit = os.environ.get("ORG_ATLAS_HOOK_ON_COMMIT", "").lower() in {"1", "true", "yes"}
        should_check = bool(_GIT_PUSH_RE.search(cmd)) or (check_commit and bool(_GIT_COMMIT_RE.search(cmd)))
        if not should_check:
            return _allow(schema)

        state = _load_state(state_file)
        if state.get("logged_sha") == head or state.get("nudged_sha") == head:
            return _allow(schema)

        state["nudged_sha"] = head
        _save_state(state_file, state)
        return _deny(schema, _NUDGE_REASON)

    return {}


def main() -> int:
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        result = _handle(payload)
    except Exception:
        result = {}
    sys.stdout.write(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
