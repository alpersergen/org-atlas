"""End-to-end tests for the FastAPI + MCPServer Streamable HTTP endpoints."""

from fastapi.testclient import TestClient

from org_atlas.config import Settings
from org_atlas.seed import seed_demo_data
from org_atlas.server.app import create_app


def _make_client(tmp_path):
    cfg = Settings(sqlite_path=tmp_path / "server.db")
    app = create_app(cfg)
    seed_demo_data(app.state.store)
    _, raw_token = app.state.store.create_token(label="test-agent", handle="alex")
    return app, raw_token


def test_health_and_auth_enforcement(tmp_path):
    app, token = _make_client(tmp_path)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # Web UI shell is accessible (all data endpoints stay auth-protected)
        root = client.get("/", follow_redirects=False)
        assert root.status_code in {302, 307}
        assert root.headers["location"] == "/ui"
        ui = client.get("/ui")
        assert ui.status_code == 200
        assert "Org Atlas" in ui.text
        assert "Review Queue" in ui.text
        assert "Systems" in ui.text
        assert "cmd-backdrop" in ui.text
        assert "/api/stats" in ui.text

        health = client.get("/health")
        assert health.status_code == 200
        assert health.json()["status"] == "ok"

        # Protected REST & MCP routes reject missing token (with and without trailing slash)
        assert client.get("/api/org-chart").status_code == 401
        assert client.get("/api/stats").status_code == 401
        assert client.get("/api/subjects").status_code == 401
        assert client.post("/mcp", json={}, follow_redirects=False).status_code == 401
        assert client.post("/mcp/", json={}, follow_redirects=False).status_code == 401

        headers = {"Authorization": f"Bearer {token}"}
        me = client.get("/api/me", headers=headers)
        assert me.status_code == 200
        assert me.json()["handle"] == "alex"

        stats = client.get("/api/stats", headers=headers)
        assert stats.status_code == 200
        stats_body = stats.json()
        assert stats_body["people_count"] == 4
        assert stats_body["subjects_count"] == 3
        assert stats_body["responsibilities"]["total"] == 4
        assert stats_body["responsibilities"]["verified"] == 2
        assert stats_body["responsibilities"]["inferred"] == 2
        assert any(t["name"] == "Platform" and t["count"] == 2 for t in stats_body["teams"])
        assert stats_body["sources"].get("manual") == 2

        subjects = client.get("/api/subjects", headers=headers)
        assert subjects.status_code == 200
        assert subjects.json()["count"] == 3
        svc_only = client.get("/api/subjects", params={"type": "service"}, headers=headers)
        assert svc_only.status_code == 200
        assert {s["name"] for s in svc_only.json()["subjects"]} == {"auth-service", "billing-webhooks"}
        q_match = client.get("/api/subjects", params={"q": "stripe"}, headers=headers)
        assert q_match.status_code == 200
        assert q_match.json()["count"] == 1
        assert q_match.json()["subjects"][0]["name"] == "billing-webhooks"
        assert q_match.json()["subjects"][0]["owners"][0]["person_handle"] == "deniz"

        chart = client.get("/api/org-chart", headers=headers)
        assert chart.status_code == 200
        assert chart.json()["roots"][0]["person"]["handle"] == "maya"

        search = client.get("/api/search", params={"q": "kubernetes"}, headers=headers)
        assert search.status_code == 200
        assert search.json()["results"][0]["person"]["handle"] == "alex"


def test_mcp_streamable_http_tools_end_to_end(tmp_path):
    app, token = _make_client(tmp_path)
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }

    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        # 1. Initialize MCP session at /mcp (no trailing slash, no 307 redirect)
        init_resp = client.post(
            "/mcp",
            headers=headers,
            follow_redirects=False,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-agent", "version": "0.1.0"},
                },
            },
        )
        assert init_resp.status_code == 200, init_resp.text
        assert "org-atlas" in init_resp.text

        # /mcp/ alias also works directly without redirect
        init_slash = client.post(
            "/mcp/",
            headers=headers,
            follow_redirects=False,
            json={
                "jsonrpc": "2.0",
                "id": 10,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest-agent", "version": "0.1.0"},
                },
            },
        )
        assert init_slash.status_code == 200, init_slash.text

        # 2. List tools
        list_resp = client.post(
            "/mcp",
            headers=headers,
            follow_redirects=False,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        assert list_resp.status_code == 200, list_resp.text
        tool_names = {t["name"] for t in list_resp.json()["result"]["tools"]}
        assert {
            "who_owns",
            "get_org_chart",
            "get_person_profile",
            "propose_responsibility",
            "confirm_responsibility",
            "flag_stale",
            "update_my_profile",
            "list_pending_inferred",
        }.issubset(tool_names)

        # 3. Propose an inferred responsibility as authenticated user (@alex)
        prop_resp = client.post(
            "/mcp",
            headers=headers,
            follow_redirects=False,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "propose_responsibility",
                    "arguments": {
                        "subject_name": "rate-limiter",
                        "subject_type": "service",
                        "relation": "owns",
                        "summary": "Built Redis sliding-window rate limiting middleware for public API.",
                        "reference_ref": "pr#501",
                    },
                },
            },
        )
        assert prop_resp.status_code == 200, prop_resp.text
        body = prop_resp.json()
        assert body["result"]["isError"] is False
        assert "rate-limiter" in str(body)
        assert "inferred" in str(body)

        # 4. Look it up immediately via who_owns
        who_resp = client.post(
            "/mcp",
            headers=headers,
            follow_redirects=False,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "who_owns",
                    "arguments": {"query": "redis sliding window rate limit"},
                },
            },
        )
        assert who_resp.status_code == 200, who_resp.text
        who_text = str(who_resp.json())
        assert "alex" in who_text
        assert "rate-limiter" in who_text


def test_cli_serve_passes_graceful_shutdown_timeout(monkeypatch, tmp_path):
    from org_atlas import cli

    captured: dict = {}

    def fake_run(app, **kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(cli.uvicorn, "run", fake_run)
    monkeypatch.setenv("ORG_ATLAS_SQLITE_PATH", str(tmp_path / "srv.db"))
    monkeypatch.delenv("ORG_ATLAS_GRACEFUL_SHUTDOWN_TIMEOUT", raising=False)

    cli.serve(host="127.0.0.1", port=9001, allow_anonymous=False)
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 9001
    assert captured["timeout_graceful_shutdown"] == 3

    captured.clear()
    monkeypatch.setenv("ORG_ATLAS_GRACEFUL_SHUTDOWN_TIMEOUT", "7")
    cli.serve(host="127.0.0.1", port=9002, allow_anonymous=False)
    assert captured["timeout_graceful_shutdown"] == 7


def test_cli_setup_local_writes_env_seeds_creates_token(tmp_path):
    import re

    from typer.testing import CliRunner

    from org_atlas import cli
    from org_atlas.storage.sqlite import SQLiteOrgStore

    runner = CliRunner()
    env_file = tmp_path / ".env"
    db_path = tmp_path / "setup.db"
    user_input = "\n".join(
        [
            "127.0.0.1",  # host
            "8766",       # port
            str(db_path), # sqlite path
            "y",          # initialize now
            "y",          # seed demo data
            "y",          # create token
            "alex",       # handle
            "Laptop",     # label
            "y",          # admin role
        ]
    ) + "\n"

    result = runner.invoke(
        cli.app,
        ["setup", "--stack", "local", "--env-file", str(env_file), "--no-serve"],
        input=user_input,
    )
    assert result.exit_code == 0, result.output
    assert env_file.exists()

    cfg = Settings(_env_file=env_file)
    assert cfg.host == "127.0.0.1"
    assert cfg.port == 8766
    assert cfg.storage_provider == "sqlite"
    assert cfg.sqlite_path == db_path

    match = re.search(r"(oa_[A-Za-z0-9_-]+)", result.output)
    assert match is not None, result.output
    raw_token = match.group(1)

    store = SQLiteOrgStore(settings=cfg)
    try:
        assert len(store.list_people()) == 4
        verified = store.verify_token(raw_token)
        assert verified is not None
        assert verified.handle == "alex"
        assert verified.roles == ["member", "admin"]
    finally:
        store.close()

    # Re-running without --force and declining overwrite leaves .env intact
    original = env_file.read_text(encoding="utf-8")
    cancel_result = runner.invoke(
        cli.app,
        ["setup", "--stack", "local", "--env-file", str(env_file), "--no-serve"],
        input="n\n",
    )
    assert cancel_result.exit_code == 0
    assert env_file.read_text(encoding="utf-8") == original


def test_cli_setup_azure_sql_writes_valid_env(tmp_path):
    from typer.testing import CliRunner

    from org_atlas import cli

    runner = CliRunner()
    env_file = tmp_path / ".env"
    conn_str = (
        "Driver={ODBC Driver 18 for SQL Server};"
        "Server=srv.database.windows.net,1433;"
        "Database=org_atlas;Encrypt=yes;TrustServerCertificate=no;"
    )
    user_input = "\n".join(
        [
            "0.0.0.0",                            # host
            "8765",                               # port
            "tenant-123",                         # tenant ID
            "client-456",                         # client ID
            conn_str,                             # ODBC connection string
            "y",                                  # Entra ID auth
            "org_atlas",                          # schema
            "y",                                  # use Azure AI Search + OpenAI
            "https://my.search.windows.net",      # search endpoint
            "https://my.openai.azure.com",        # OpenAI endpoint
            "text-embedding-3-small",             # deployment
            "y",                                  # integrated vectorization
            "n",                                  # skip init
        ]
    ) + "\n"

    result = runner.invoke(
        cli.app,
        ["setup", "--stack", "azure-sql", "--env-file", str(env_file), "--no-serve"],
        input=user_input,
    )
    assert result.exit_code == 0, result.output

    cfg = Settings(_env_file=env_file)
    assert cfg.auth_provider == "azure_entra"
    assert cfg.storage_provider == "azure_sql"
    assert cfg.azure_sql_connection_string == conn_str
    assert cfg.azure_sql_use_entra_auth is True
    assert cfg.azure_sql_schema == "org_atlas"
    assert cfg.search_provider == "azure_ai_search"
    assert cfg.embedding_provider == "azure_openai"
    assert cfg.azure_search_integrated_vectorization is True


def test_cli_setup_aws_postgres_includes_extra_and_defaults_search(tmp_path):
    from typer.testing import CliRunner

    from org_atlas import cli

    runner = CliRunner()
    env_file = tmp_path / ".env"
    user_input = "\n".join(
        [
            "127.0.0.1",                             # host
            "8765",                                  # port
            "eu-central-1",                          # AWS region
            "eu-central-1_pool",                     # Cognito pool ID
            "client-id",                             # Cognito client ID
            "postgres",                              # storage choice
            "postgresql://u:p@db.example/org_atlas", # DSN
            "public",                                # schema
            "n",                                     # decline OpenSearch
            "n",                                     # skip init
        ]
    ) + "\n"

    result = runner.invoke(
        cli.app,
        ["setup", "--stack", "aws", "--env-file", str(env_file), "--no-serve"],
        input=user_input,
    )
    assert result.exit_code == 0, result.output
    assert 'uv add "org-atlas[oidc,aws,postgres]"' in result.output

    cfg = Settings(_env_file=env_file)
    assert cfg.storage_provider == "postgres"
    assert cfg.search_provider == "store"
    assert cfg.embedding_provider == "local"
