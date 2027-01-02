"""Focused tests for ADRs, subject interactions, repo scanner, hooks, and Entra OBO sync."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from org_atlas.auth.base import AuthenticationError
from org_atlas.auth.oidc import exchange_obo_token
from org_atlas.cli import app as cli_app
from org_atlas.config import Settings
from org_atlas.connectors.azure_devops import ADO_SCOPE, AzureDevOpsConnector
from org_atlas.connectors.sync import run_sync
from org_atlas.context import reset_current_principal, set_current_principal
from org_atlas.embeddings.local import LocalHashEmbeddingProvider
from org_atlas.hooks import submit_hook_update
from org_atlas.models import (
    DecisionStatus,
    InteractionType,
    Principal,
    RelationType,
    ResponsibilityStatus,
    SubjectType,
)
from org_atlas.repo_scan import scan_repository
from org_atlas.search.store_backed import StoreBackedSearchIndex
from org_atlas.server.app import create_app
from org_atlas.service import OrgAtlasService
from org_atlas.storage.azure_sql import AzureSqlOrgStore
from org_atlas.storage.postgres import PostgresOrgStore
from org_atlas.storage.sqlite import SQLiteOrgStore


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn
        self.description = None
        self.rowcount = 0

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.executed.append((sql, params))

    def fetchone(self) -> None:
        return None

    def fetchall(self) -> list[Any]:
        return []


class _FakeConn:
    def __init__(self) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.commits = 0
        self.closed = False

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def close(self) -> None:
        self.closed = True


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=T", "-c", "user.email=t@example.com", "commit", "-m", "init"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )


def test_sqlite_decisions_and_interactions_lifecycle(tmp_path: Path) -> None:
    db_path = tmp_path / "adr.db"
    store = SQLiteOrgStore(Settings(sqlite_path=db_path, _env_file=None), db_path=db_path)
    try:
        dec = store.upsert_decision(
            subject_name="billing-api",
            adr_key="adr-001",
            title="Use Azure SQL for ledger",
            context="Need ACID transactions.",
            decision="Use Azure SQL Database.",
            consequences="Managed backups and T-SQL.",
            status=DecisionStatus.ACCEPTED,
            author_handle="@maya",
            source_path="docs/adr/0001-azure-sql.md",
        )
        assert dec.adr_key == "ADR-001"
        assert dec.status == DecisionStatus.ACCEPTED
        assert dec.author_handle == "maya"

        # Update same (subject, adr_key) upserts cleanly
        dec2 = store.upsert_decision(
            subject_name="billing-api",
            adr_key="ADR-001",
            title="Use Azure SQL for ledger v2",
            context="Need ACID transactions and Entra auth.",
            decision="Use Azure SQL Database with Entra ID.",
            status=DecisionStatus.ACCEPTED,
        )
        assert dec2.id == dec.id
        assert len(store.list_decisions(subject="billing-api", query="entra")) == 1

        updated = store.update_decision_status(decision_id=dec.id, status=DecisionStatus.SUPERSEDED)
        assert updated is not None and updated.status == DecisionStatus.SUPERSEDED

        # Self-interaction rejected
        with pytest.raises(ValueError, match="interact with itself"):
            store.propose_interaction(
                source_subject_name="billing-api",
                target_subject_name="billing-api",
                relation=InteractionType.CALLS,
                summary="loop",
                created_by="alex",
            )

        # Owners attached to topology
        store.propose_responsibility(
            person_handle="deniz@corp.com",
            person_name="Deniz",
            subject_name="auth-service",
            subject_type=SubjectType.SERVICE,
            relation=RelationType.OWNS,
            summary="Auth owner",
            created_by="seed",
        )
        inter = store.propose_interaction(
            source_subject_name="billing-api",
            target_subject_name="auth-service",
            relation=InteractionType.CALLS,
            protocol="REST",
            summary="Validates bearer JWTs",
            created_by="alex",
        )
        assert inter.status == ResponsibilityStatus.INFERRED
        verified = store.confirm_interaction(interaction_id=inter.id, confirmed_by="maya")
        assert verified is not None and verified.status == ResponsibilityStatus.VERIFIED

        # Subsequent inferred proposal does not downgrade verified interaction
        re_proposed = store.propose_interaction(
            source_subject_name="billing-api",
            target_subject_name="auth-service",
            relation=InteractionType.CALLS,
            summary="Agent re-scan summary",
            created_by="bot",
            status=ResponsibilityStatus.INFERRED,
        )
        assert re_proposed.status == ResponsibilityStatus.VERIFIED
        assert re_proposed.summary == "Validates bearer JWTs"

        topo_billing = store.get_system_topology("billing-api")
        assert topo_billing is not None
        assert len(topo_billing.upstream) == 1
        assert topo_billing.upstream[0].subject.name == "auth-service"
        assert "@deniz@corp.com (owns)" in topo_billing.upstream[0].top_owners

        topo_auth = store.get_system_topology("auth-service")
        assert topo_auth is not None
        assert len(topo_auth.downstream) == 1
        assert topo_auth.downstream[0].subject.name == "billing-api"

        stale = store.flag_interaction_stale(
            interaction_id=inter.id, flagged_by="maya", reason="Deprecated"
        )
        assert stale is not None and stale.status == ResponsibilityStatus.STALE
        topo_after = store.get_system_topology("billing-api")
        assert topo_after is not None and topo_after.upstream == []
    finally:
        store.close()


def test_postgres_and_azure_sql_ddl_include_decisions_and_interactions() -> None:
    pg_conn = _FakeConn()
    PostgresOrgStore(
        Settings(postgres_schema="atlas_pg", _env_file=None),
        conn=pg_conn,
        embedder=LocalHashEmbeddingProvider(dimensions=8),
    )
    pg_ddl = "\n".join(sql for sql, _ in pg_conn.executed)
    assert "CREATE TABLE IF NOT EXISTS decisions" in pg_ddl
    assert "CREATE TABLE IF NOT EXISTS subject_interactions" in pg_ddl

    az_conn = _FakeConn()
    AzureSqlOrgStore(
        Settings(azure_sql_schema="atlas_az", _env_file=None),
        conn=az_conn,
        embedder=LocalHashEmbeddingProvider(dimensions=8),
    )
    az_ddl = "\n".join(sql for sql, _ in az_conn.executed)
    assert "IF OBJECT_ID(N'[atlas_az].[decisions]', N'U') IS NULL" in az_ddl
    assert "IF OBJECT_ID(N'[atlas_az].[subject_interactions]', N'U') IS NULL" in az_ddl
    inter_block = az_ddl.split("[atlas_az].[subject_interactions]", 1)[1]
    assert "ON DELETE CASCADE" not in inter_block
    assert az_conn.commits == 1


def test_repo_scanner_adrs_manifest_and_internal_deps(tmp_path: Path) -> None:
    repo = tmp_path / "orders-api"
    (repo / "docs" / "adr").mkdir(parents=True)
    (repo / "docs" / "adr" / "README.md").write_text("# Index", encoding="utf-8")
    (repo / "docs" / "adr" / "0001-use-sqlite.md").write_text(
        "# Use SQLite for local dev\n\n"
        "Status: Accepted\n"
        "Date: 2026-12-01\n"
        "Author: @alex\n\n"
        "## Context\nLocal dev needs zero setup.\n\n"
        "## Decision\nDefault to SQLite with FTS5.\n\n"
        "## Consequences\nSingle file database for devs.\n",
        encoding="utf-8",
    )
    (repo / ".org-atlas.json").write_text(
        json.dumps(
            {
                "subject": "orders-api",
                "interactions": [
                    {
                        "target": "billing-events",
                        "target_type": "service",
                        "relation": "publishes_to",
                        "protocol": "Service Bus",
                        "summary": "Publishes order.created events",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "orders-api"\ndependencies = ["httpx>=0.27", "shared-auth>=1.0"]\n',
        encoding="utf-8",
    )
    (repo / "package.json").write_text(
        json.dumps({"dependencies": {"lodash": "^4.0.0", "ui-kit": "1.0.0"}}),
        encoding="utf-8",
    )
    (repo / "go.mod").write_text(
        "module corp/orders\n\nrequire (\n\tcorp/proto-lib v1.2.3\n\tgithub.com/pkg/errors v0.9.1\n)\n",
        encoding="utf-8",
    )
    (repo / "Orders.csproj").write_text(
        '<Project><ItemGroup>'
        '<ProjectReference Include="..\\Orders.Contracts\\Orders.Contracts.csproj" />'
        '<PackageReference Include="Newtonsoft.Json" Version="13.0.0" />'
        '</ItemGroup></Project>',
        encoding="utf-8",
    )

    decisions, interactions = scan_repository(
        repo,
        known_subjects={"shared-auth", "ui-kit", "proto-lib"},
    )
    assert len(decisions) == 1
    assert decisions[0].adr_key == "ADR-0001"
    assert decisions[0].status == DecisionStatus.ACCEPTED
    assert decisions[0].author_handle == "alex"
    assert "zero setup" in decisions[0].context

    targets = {(i.target_subject_name, i.relation) for i in interactions}
    assert ("billing-events", InteractionType.PUBLISHES_TO) in targets
    assert ("shared-auth", InteractionType.DEPENDS_ON) in targets
    assert ("ui-kit", InteractionType.DEPENDS_ON) in targets
    assert ("proto-lib", InteractionType.DEPENDS_ON) in targets
    assert ("Orders.Contracts", InteractionType.DEPENDS_ON) in targets
    # Unknown external packages must be excluded
    assert all(t not in {"httpx", "lodash", "errors", "Newtonsoft.Json"} for t, _ in targets)


def test_hook_sync_and_cli_scan_and_agent_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "payments-repo"
    _init_git_repo(repo)
    (repo / "docs" / "adr").mkdir(parents=True)
    (repo / "docs" / "adr" / "0002-retries.md").write_text(
        "# Retry Policy\n\nStatus: Proposed\n\n## Context\nFlaky webhooks.\n\n## Decision\nExponential backoff.\n",
        encoding="utf-8",
    )
    calls: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append((request.method, request.url.path))
        return httpx.Response(201, json={"deduplicated": False})

    res = submit_hook_update(
        repo_dir=repo,
        url="http://127.0.0.1:8765",
        token="oa_tok",
        http_client=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert res["sent"] is True
    assert res["repo_sync"]["decisions_sent"] == 1
    assert ("POST", "/api/responsibilities") in calls
    assert ("POST", "/api/decisions") in calls

    # Local CLI scan against temp SQLite DB
    db_path = tmp_path / "scan.db"
    monkeypatch.setenv("ORG_ATLAS_SQLITE_PATH", str(db_path))
    runner = CliRunner()
    dry = runner.invoke(cli_app, ["scan", str(repo), "--dry-run"])
    assert dry.exit_code == 0, dry.output
    assert "1 decision(s)" in dry.output
    real = runner.invoke(cli_app, ["scan", str(repo)])
    assert real.exit_code == 0, real.output
    store = SQLiteOrgStore(Settings(sqlite_path=db_path, _env_file=None), db_path=db_path)
    try:
        assert len(store.list_decisions(subject="payments-repo")) == 1
    finally:
        store.close()

    # Agent pre-push hook mentions record_decision and propose_interaction
    script = Path(__file__).resolve().parents[1] / "plugins" / "org-atlas" / "scripts" / "agent_pre_push_hook.py"
    p1 = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(repo),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push"}},
        }),
        capture_output=True,
        text=True,
        check=True,
    )
    deny = json.loads(p1.stdout)
    assert deny["decision"] == "deny"
    assert "record_decision" in deny["reason"]
    assert "propose_interaction" in deny["reason"]

    # PostToolUse for record_decision marks HEAD as logged
    subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps({
            "hookEventName": "PostToolUse",
            "cwd": str(repo),
            "toolCall": {"name": "mcp__org_atlas__record_decision", "args": {}},
        }),
        capture_output=True,
        text=True,
        check=True,
    )
    p2 = subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps({
            "hookEventName": "PreToolUse",
            "cwd": str(repo),
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git push"}},
        }),
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(p2.stdout) == {"decision": "allow"}


def test_entra_obo_and_opt_in_ado_remote_pull(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def obo_ok(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/tenant-1/oauth2/v2.0/token"
        body = request.content.decode("utf-8")
        assert "requested_token_use=on_behalf_of" in body
        assert "assertion=user-jwt" in body
        return httpx.Response(200, json={"access_token": "delegated-ado-tok"})

    cfg = Settings(
        azure_tenant_id="tenant-1",
        azure_client_id="client-1",
        azure_client_secret="secret-1",
        azure_devops_org_url="https://dev.azure.com/org",
        azure_devops_include_repo_metadata=True,
        azure_devops_include_work_items=False,
        _env_file=None,
    )
    delegated = exchange_obo_token(
        cfg, user_assertion="user-jwt", scope=ADO_SCOPE,
        http_client=httpx.Client(transport=httpx.MockTransport(obo_ok)),
    )
    assert delegated == "delegated-ado-tok"

    def obo_err(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error_description": "AADSTS65001 consent required"})

    with pytest.raises(AuthenticationError, match="consent required"):
        exchange_obo_token(
            cfg, user_assertion="user-jwt", scope=ADO_SCOPE,
            http_client=httpx.Client(transport=httpx.MockTransport(obo_err)),
        )

    seen_auth: list[str] = []

    def ado_handler(request: httpx.Request) -> httpx.Response:
        seen_auth.append(request.headers.get("Authorization", ""))
        path = request.url.path
        if path == "/org/_apis/projects":
            return httpx.Response(200, json={"value": [{"name": "Core"}]})
        if path == "/org/Core/_apis/git/repositories":
            return httpx.Response(200, json={"value": [{"id": "r1", "name": "core-api", "webUrl": "https://dev.azure.com/org/Core/_git/core-api"}]})
        if path == "/org/Core/_apis/git/pullrequests":
            return httpx.Response(200, json={"value": []})
        if path == "/org/Core/_apis/git/repositories/r1/items":
            scope_path = request.url.params.get("scopePath")
            item_path = request.url.params.get("path")
            if scope_path == "/docs/adr":
                return httpx.Response(200, json={"value": [{"path": "/docs/adr/0001-api.md", "isFolder": False}]})
            if item_path == "/docs/adr/0001-api.md":
                return httpx.Response(200, json={"content": "# API Style\nStatus: Accepted\n## Context\nClients.\n## Decision\nUse REST."})
            if item_path == "/.org-atlas.json":
                return httpx.Response(200, json={"content": json.dumps({"interactions": [{"target": "identity-svc", "relation": "calls", "protocol": "REST"}]})})
            if item_path and "CODEOWNERS" in item_path:
                return httpx.Response(404)
            return httpx.Response(403)
        return httpx.Response(404)

    db_path = tmp_path / "ado.db"
    store = SQLiteOrgStore(Settings(sqlite_path=db_path, _env_file=None), db_path=db_path)
    try:
        svc = OrgAtlasService(store, StoreBackedSearchIndex(store=store))
        conn = AzureDevOpsConnector(
            cfg,
            http_client=httpx.Client(transport=httpx.MockTransport(ado_handler)),
            access_token=delegated,
        )
        rep = run_sync(svc, conn)
        assert rep.decisions_upserted == 1
        assert rep.interactions_proposed == 1
        assert all(h == "Bearer delegated-ado-tok" for h in seen_auth)
    finally:
        store.close()

    # POST /api/sync/azure_devops injects OBO token into AzureDevOpsConnector
    captured: dict[str, Any] = {}

    def fake_obo(settings, *, user_assertion, scope, http_client=None):
        captured["assertion"] = user_assertion
        captured["scope"] = scope
        return "obo-token-xyz"

    class _StubAdo:
        name = "azure_devops"

        def __init__(self, settings, *, access_token=None):
            captured["access_token"] = access_token
            captured["include_repo_metadata"] = settings.azure_devops_include_repo_metadata

        def fetch_people(self):
            return iter(())

        def fetch_ownership(self):
            return iter(())

    class _StubAuth:
        name = "azure_entra"

        def authenticate(self, _headers):
            return Principal(handle="tester", provider="azure_entra")

    monkeypatch.setattr("org_atlas.server.app.exchange_obo_token", fake_obo)
    monkeypatch.setattr("org_atlas.server.app.AzureDevOpsConnector", _StubAdo)

    app = create_app(
        Settings(
            sqlite_path=tmp_path / "srv.db",
            azure_devops_org_url="https://dev.azure.com/org",
            _env_file=None,
        ),
        auth_provider=_StubAuth(),
    )
    with TestClient(app) as client:
        resp = client.post(
            "/api/sync/azure_devops",
            headers={"Authorization": "Bearer incoming-user-jwt"},
            json={"use_obo": True, "include_repo_metadata": True},
        )
        assert resp.status_code == 200, resp.text
        assert captured == {
            "assertion": "incoming-user-jwt",
            "scope": ADO_SCOPE,
            "access_token": "obo-token-xyz",
            "include_repo_metadata": True,
        }


def test_rest_and_mcp_decisions_and_interactions(tmp_path: Path) -> None:
    app = create_app(
        Settings(
            sqlite_path=tmp_path / "api.db",
            auth_provider="local",
            allow_anonymous_local=True,
            anonymous_handle="tester",
            _env_file=None,
        )
    )
    with TestClient(app) as client:
        dr = client.post(
            "/api/decisions",
            json={
                "subject_name": "checkout",
                "adr_key": "ADR-010",
                "title": "Use idempotency keys",
                "context": "Double submits happen.",
                "decision": "Require Idempotency-Key header.",
                "consequences": "Store keys for 24h.",
                "status": "accepted",
            },
        )
        assert dr.status_code == 201
        ir = client.post(
            "/api/interactions",
            json={
                "source_subject_name": "checkout",
                "target_subject_name": "payments",
                "relation": "calls",
                "protocol": "gRPC",
                "summary": "Charges orders synchronously",
            },
        )
        assert ir.status_code == 201

        topo = client.get("/api/subjects/checkout/topology")
        assert topo.status_code == 200
        data = topo.json()
        assert len(data["decisions"]) == 1
        assert len(data["upstream"]) == 1
        assert data["upstream"][0]["subject"]["name"] == "payments"

        # MCP tools
        tools = {t.name: t.fn for t in app.state.mcp._tool_manager.list_tools()}
        tok = set_current_principal(Principal(handle="tester", display_name="Tester"))
        try:
            assert tools["get_decisions"](subject="checkout")["count"] == 1
            rec = tools["record_decision"](
                subject_name="checkout",
                adr_key="ADR-011",
                title="Emit order events",
                context="Downstream analytics.",
                decision="Publish to Service Bus.",
            )
            assert rec["adr_key"] == "ADR-011"
            inter = tools["propose_interaction"](
                source_subject="checkout",
                target_subject="analytics",
                relation="publishes_to",
                summary="Streams order completed events",
                protocol="Service Bus",
            )
            assert inter["relation"] == "publishes_to"
            sys_int = tools["get_system_interactions"](subject="checkout", direction="upstream")
            assert len(sys_int["upstream"]) == 2
            assert sys_int["downstream"] == []
        finally:
            reset_current_principal(tok)
