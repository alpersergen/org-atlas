"""Tests for all 3 optional push-trigger approaches and special source labels."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from org_atlas.config import Settings
from org_atlas.hooks import (
    MANAGED_MARKER,
    build_git_summary,
    install_git_hook,
    submit_hook_update,
    uninstall_git_hook,
)
from org_atlas.models import RelationType, ResponsibilityStatus, SubjectType
from org_atlas.seed import seed_demo_data
from org_atlas.server.app import create_app


def _make_client(tmp_path):
    cfg = Settings(sqlite_path=tmp_path / "push.db")
    app = create_app(cfg)
    seed_demo_data(app.state.store)
    _, raw_token = app.state.store.create_token(label="ci-bot", handle="alex")
    return app, raw_token


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-m",
            "initial commit",
        ],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )


def test_post_responsibilities_creates_deduplicates_and_preserves_verified(tmp_path):
    app, token = _make_client(tmp_path)
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # Unauthenticated rejected
        assert (
            client.post(
                "/api/responsibilities",
                json={"subject_name": "payments-api", "summary": "Updated retry logic"},
            ).status_code
            == 401
        )

        # First call inserts inferred responsibility tagged with custom source label
        payload = {
            "subject_name": "payments-api",
            "subject_type": "repo",
            "relation": "maintains",
            "summary": "Merged PR #42: Added exponential retry backoff.",
            "source": "ci:pr_merge",
            "reference_ref": "pr:org/payments-api#42",
        }
        r1 = client.post("/api/responsibilities", headers=headers, json=payload)
        assert r1.status_code == 201, r1.text
        body1 = r1.json()
        assert body1["deduplicated"] is False
        assert body1["responsibility"]["status"] == "inferred"
        assert body1["responsibility"]["person_handle"] == "alex"
        assert body1["responsibility"]["latest_source"] == "ci:pr_merge"
        assert body1["evidence"]["source"] == "ci:pr_merge"

        # Replay with same (source, reference_ref) deduplicates cleanly
        r2 = client.post("/api/responsibilities", headers=headers, json=payload)
        assert r2.status_code == 200, r2.text
        assert r2.json()["deduplicated"] is True

        # GET /api/responsibilities and GET /api/search surface latest_source
        items = client.get("/api/responsibilities?status=inferred", headers=headers).json()["items"]
        match = next(i for i in items if i["subject_name"] == "payments-api")
        assert match["latest_source"] == "ci:pr_merge"
        assert match["evidence_count"] == 1

        hits = client.get("/api/search?q=payments-api", headers=headers).json()["results"]
        hit = next(h for h in hits if h["subject"]["name"] == "payments-api")
        assert hit["responsibility"]["latest_source"] == "ci:pr_merge"

        # Existing verified responsibility is never downgraded by CI push
        verified_resp = app.state.store.list_responsibilities(
            status=ResponsibilityStatus.VERIFIED, person_handle="deniz"
        )[0]
        r3 = client.post(
            "/api/responsibilities",
            headers=headers,
            json={
                "person_handle": "deniz",
                "subject_name": verified_resp.subject_name,
                "subject_type": verified_resp.subject_type.value,
                "relation": verified_resp.relation.value,
                "summary": "CI attempted overwrite",
                "source": "ci:pr_merge",
                "reference_ref": "pr:org/billing#99",
            },
        )
        assert r3.status_code == 201
        assert r3.json()["responsibility"]["status"] == "verified"
        assert r3.json()["responsibility"]["summary"] == verified_resp.summary


def test_post_pr_merge_records_author_and_reviewers_and_deduplicates(tmp_path):
    app, token = _make_client(tmp_path)
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        payload = {
            "repo": "org/checkout-service",
            "pr_number": 108,
            "title": "Add idempotency key validation",
            "author_handle": "alex",
            "reviewer_handles": ["maya", "deniz", "alex", "maya"],
            "source": "ci:pr_merge",
        }
        r1 = client.post("/api/responsibilities/pr-merge", headers=headers, json=payload)
        assert r1.status_code == 200, r1.text
        b1 = r1.json()
        assert len(b1["recorded"]) == 3
        assert len(b1["skipped"]) == 0
        rels = {(x["person_handle"], x["relation"]) for x in b1["recorded"]}
        assert rels == {("alex", "maintains"), ("maya", "reviews"), ("deniz", "reviews")}

        # Second identical call skips all 3
        r2 = client.post("/api/responsibilities/pr-merge", headers=headers, json=payload)
        assert r2.status_code == 200
        b2 = r2.json()
        assert len(b2["recorded"]) == 0
        assert len(b2["skipped"]) == 3


def test_mcp_propose_responsibility_accepts_special_source_label(tmp_path):
    app, token = _make_client(tmp_path)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        resp = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "propose_responsibility",
                    "arguments": {
                        "subject_name": "edge-router",
                        "subject_type": "service",
                        "relation": "maintains",
                        "summary": "Added circuit breaker config before push.",
                        "source": "agent_pre_push",
                        "reference_ref": "commit:abc1234",
                    },
                },
            },
        )
        assert resp.status_code == 200, resp.text
        payload = resp.json()["result"]
        assert payload["isError"] is False
        assert "agent_pre_push" in str(payload)

        pending = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "list_pending_inferred", "arguments": {}},
            },
        )
        assert "agent_pre_push" in str(pending.json())

        who = client.post(
            "/mcp",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "who_owns", "arguments": {"query": "edge-router circuit breaker"}},
            },
        )
        assert "agent_pre_push" in str(who.json())


def test_git_hook_install_uninstall_and_submit(tmp_path):
    repo_dir = tmp_path / "sample-repo"
    _init_git_repo(repo_dir)

    # Install & verify marker
    hook_path = install_git_hook(repo_dir, hook_name="pre-commit", label="git_hook:pre_commit")
    assert hook_path.exists()
    content = hook_path.read_text(encoding="utf-8")
    assert MANAGED_MARKER in content
    assert "--staged" in content
    assert "git_hook:pre_commit" in content

    # Uninstall managed hook
    assert uninstall_git_hook(repo_dir, hook_name="pre-commit") is True
    assert not hook_path.exists()
    assert uninstall_git_hook(repo_dir, hook_name="pre-commit") is False

    # Refuse to overwrite or remove third-party hook without force
    hook_path.write_text("#!/bin/sh\necho custom hook\n", encoding="utf-8")
    with pytest.raises(FileExistsError):
        install_git_hook(repo_dir, hook_name="pre-commit")
    with pytest.raises(ValueError):
        uninstall_git_hook(repo_dir, hook_name="pre-commit")

    # Overwrite allowed with force=True
    install_git_hook(repo_dir, hook_name="pre-commit", force=True)
    assert MANAGED_MARKER in hook_path.read_text(encoding="utf-8")

    # Summary helper uses only metadata
    summary = build_git_summary(
        {
            "repo_name": "sample-repo",
            "branch": "feat/auth",
            "files": ["src/auth/jwt.py", "src/auth/jwks.py", "tests/test_jwt.py"],
        },
        staged=True,
    )
    assert "Staged 3 file(s)" in summary
    assert "feat/auth" in summary
    assert "src/auth" in summary

    # submit_hook_update sends expected payload
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.content)
        return httpx.Response(201, json={"deduplicated": False})

    res = submit_hook_update(
        repo_dir=repo_dir,
        url="http://127.0.0.1:8765/mcp",  # Trailing /mcp should be stripped cleanly
        token="oa_test",
        staged=True,
        summary="Updated JWT checks",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert res["sent"] is True
    assert captured["url"] == "http://127.0.0.1:8765/api/responsibilities"
    assert captured["auth"] == "Bearer oa_test"
    assert captured["body"]["source"] == "git_hook:pre_commit"
    assert captured["body"]["summary"] == "Updated JWT checks"

    # Fail-open when token missing, raises when strict=True
    skipped = submit_hook_update(repo_dir=repo_dir, token="", url="http://127.0.0.1:8765")
    assert skipped["sent"] is False and skipped["skipped"] is True
    with pytest.raises(RuntimeError):
        submit_hook_update(repo_dir=repo_dir, token="", url="http://127.0.0.1:8765", strict=True)


def _run_agent_hook(script: Path, payload: dict) -> dict:
    proc = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    return json.loads(proc.stdout)


def test_agent_pre_push_hook_antigravity_and_claude_schemas(tmp_path):
    script = Path(__file__).resolve().parents[1] / "plugins" / "org-atlas" / "scripts" / "agent_pre_push_hook.py"
    repo_dir = tmp_path / "agent-repo"
    _init_git_repo(repo_dir)

    # --- Antigravity schema ---
    # 1. Non-push command allowed
    r_ls = _run_agent_hook(
        script,
        {
            "hookEventName": "PreToolUse",
            "cwd": str(repo_dir),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
        },
    )
    assert r_ls == {"decision": "allow"}

    # 2. First git push denied with nudge mentioning agent_pre_push
    r_push1 = _run_agent_hook(
        script,
        {
            "hookEventName": "PreToolUse",
            "cwd": str(repo_dir),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
        },
    )
    assert r_push1["decision"] == "deny"
    assert "agent_pre_push" in r_push1["reason"]

    # 3. PostToolUse for propose_responsibility marks HEAD as logged
    r_post = _run_agent_hook(
        script,
        {
            "hookEventName": "PostToolUse",
            "cwd": str(repo_dir),
            "toolCall": {"name": "mcp__org_atlas__propose_responsibility", "args": {}},
        },
    )
    assert r_post == {}

    # 4. Second git push allowed
    r_push2 = _run_agent_hook(
        script,
        {
            "hookEventName": "PreToolUse",
            "cwd": str(repo_dir),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push origin main"}},
        },
    )
    assert r_push2 == {"decision": "allow"}

    # --- New commit: verify 1-nudge fail-open without logging ---
    (repo_dir / "file2.txt").write_text("hi\n", encoding="utf-8")
    subprocess.run(["git", "add", "file2.txt"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "second"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    r_fail1 = _run_agent_hook(
        script,
        {
            "hookEventName": "PreToolUse",
            "cwd": str(repo_dir),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push"}},
        },
    )
    assert r_fail1["decision"] == "deny"
    r_fail2 = _run_agent_hook(
        script,
        {
            "hookEventName": "PreToolUse",
            "cwd": str(repo_dir),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push"}},
        },
    )
    assert r_fail2 == {"decision": "allow"}

    # --- Claude Code schema on a new commit ---
    (repo_dir / "file3.txt").write_text("yo\n", encoding="utf-8")
    subprocess.run(["git", "add", "file3.txt"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "-m", "third"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    cc1 = _run_agent_hook(
        script,
        {
            "hook_event_name": "PreToolUse",
            "cwd": str(repo_dir),
            "tool_name": "Bash",
            "tool_input": {"command": "git push"},
        },
    )
    assert cc1["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "agent_pre_push" in cc1["hookSpecificOutput"]["permissionDecisionReason"]
    cc2 = _run_agent_hook(
        script,
        {
            "hook_event_name": "PreToolUse",
            "cwd": str(repo_dir),
            "tool_name": "Bash",
            "tool_input": {"command": "git push"},
        },
    )
    assert cc2 == {}
