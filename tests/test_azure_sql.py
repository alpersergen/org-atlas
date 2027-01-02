"""Unit tests for the Azure SQL Database / SQL Server storage backend (mocked pyodbc)."""

from __future__ import annotations

import struct
import sys
import types
from types import SimpleNamespace
from typing import Any

import pytest

from org_atlas.config import Settings
from org_atlas.embeddings.base import pack_vector
from org_atlas.embeddings.local import LocalHashEmbeddingProvider
from org_atlas.models import utc_now
from org_atlas.registry import list_providers, load_provider_class
from org_atlas.storage.azure_sql import (
    SQL_COPT_SS_ACCESS_TOKEN,
    AzureSqlOrgStore,
    pack_entra_token,
)
from org_atlas.storage.base import OrgStore


class _FakeCursor:
    def __init__(self, conn: _FakeConn) -> None:
        self.conn = conn
        self.description: list[tuple[str]] | None = None
        self.rowcount = 0
        self._rows: list[Any] = []

    def __enter__(self) -> _FakeCursor:
        return self

    def __exit__(self, *args: object) -> bool:
        return False

    def execute(self, sql: str, params: Any = None) -> None:
        self.conn.executed.append((sql, params))
        if self.conn.handler is not None:
            desc, rows, rowcount = self.conn.handler(sql, params)
            self.description = desc
            self._rows = rows
            self.rowcount = rowcount
        else:
            self.description = None
            self._rows = []
            self.rowcount = 0

    def fetchone(self) -> Any:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[Any]:
        return list(self._rows)


class _FakeConn:
    def __init__(self, handler: Any = None) -> None:
        self.executed: list[tuple[str, Any]] = []
        self.commits = 0
        self.closed = False
        self.handler = handler

    def cursor(self) -> _FakeCursor:
        return _FakeCursor(self)

    def commit(self) -> None:
        self.commits += 1

    def close(self) -> None:
        self.closed = True


def test_azure_sql_entry_point_registered() -> None:
    assert "azure_sql" in list_providers("org_atlas.storage")
    cls = load_provider_class("org_atlas.storage", "azure_sql")
    assert cls is AzureSqlOrgStore
    conn = _FakeConn()
    store = AzureSqlOrgStore(
        Settings(_env_file=None),
        conn=conn,
        embedder=LocalHashEmbeddingProvider(dimensions=8),
    )
    assert isinstance(store, OrgStore)


def test_azure_sql_schema_validation_and_tsql_ddl() -> None:
    with pytest.raises(ValueError, match="Invalid Azure SQL schema name"):
        AzureSqlOrgStore(
            Settings(azure_sql_schema="dbo; DROP TABLE people", _env_file=None),
            conn=_FakeConn(),
        )

    with pytest.raises(ValueError, match="ORG_ATLAS_AZURE_SQL_CONNECTION_STRING"):
        AzureSqlOrgStore(Settings(_env_file=None))

    conn = _FakeConn()
    AzureSqlOrgStore(
        Settings(azure_sql_schema="org_atlas_app", _env_file=None),
        conn=conn,
        embedder=LocalHashEmbeddingProvider(dimensions=8),
    )
    ddl = "\n".join(sql for sql, _ in conn.executed)
    assert "CREATE SCHEMA [org_atlas_app]" in ddl
    assert "IF OBJECT_ID(N'[org_atlas_app].[people]', N'U') IS NULL" in ddl
    assert "IF OBJECT_ID(N'[org_atlas_app].[responsibilities]', N'U') IS NULL" in ddl
    assert "VARBINARY(MAX)" in ddl
    assert "LIMIT " not in ddl
    assert "::vector" not in ddl
    assert conn.commits == 1


def test_pack_entra_token_utf16le_struct() -> None:
    packed = pack_entra_token("abc")
    expected_bytes = "abc".encode("utf-16-le")
    length = struct.unpack("<I", packed[:4])[0]
    assert length == len(expected_bytes)
    assert packed[4:] == expected_bytes


def test_azure_sql_entra_auth_and_reconnect(monkeypatch: pytest.MonkeyPatch) -> None:
    tokens = iter(["tok-1", "tok-2"])
    calls: list[dict[str, Any]] = []
    created_conns: list[_FakeConn] = []

    class _FakeCred:
        def get_token(self, scope: str) -> SimpleNamespace:
            assert scope == "https://database.windows.net/.default"
            return SimpleNamespace(token=next(tokens))

    def fake_connect(conn_str: str, **kwargs: Any) -> _FakeConn:
        calls.append({"conn_str": conn_str, **kwargs})
        c = _FakeConn()
        created_conns.append(c)
        return c

    fake_pyodbc = types.ModuleType("pyodbc")
    fake_pyodbc.connect = fake_connect
    monkeypatch.setitem(sys.modules, "pyodbc", fake_pyodbc)

    cfg = Settings(
        azure_sql_connection_string="Driver={ODBC Driver 18 for SQL Server};Server=srv.database.windows.net;Database=org_atlas;",
        azure_sql_use_entra_auth=True,
        _env_file=None,
    )
    store = AzureSqlOrgStore(cfg, embedder=LocalHashEmbeddingProvider(dimensions=8), credential=_FakeCred())
    assert len(calls) == 1
    assert calls[0]["attrs_before"][SQL_COPT_SS_ACCESS_TOKEN] == pack_entra_token("tok-1")

    created_conns[0].closed = True
    reconnected = store._connect()
    assert reconnected is created_conns[1]
    assert calls[1]["attrs_before"][SQL_COPT_SS_ACCESS_TOKEN] == pack_entra_token("tok-2")


def test_azure_sql_search_owners_hybrid_scoring_and_token_crud() -> None:
    embedder = LocalHashEmbeddingProvider(dimensions=8)
    now = utc_now()
    search_cols = [
        ("id",), ("person_id",), ("person_handle",), ("person_name",),
        ("subject_id",), ("subject_slug",), ("subject_name",), ("subject_type",),
        ("relation",), ("summary",), ("confidence",), ("status",),
        ("search_text",), ("embedding",), ("last_verified_at",), ("created_at",), ("updated_at",),
        ("p_id",), ("p_email",), ("p_role",), ("p_team",), ("p_manager_handle",),
        ("p_timezone",), ("p_async_prefs",), ("p_active",), ("p_created_at",), ("p_updated_at",),
        ("s_id",), ("s_description",), ("s_aliases_json",), ("s_created_at",), ("s_updated_at",),
        ("evidence_count",), ("latest_source",),
    ]
    billing_text = "billing webhooks stripe retries maya@corp.com Payments"
    rows = [
        (
            "res_1", "per_1", "maya@corp.com", "Maya Chen",
            "sub_1", "billing-webhooks", "billing-webhooks", "service",
            "owns", "Owns Stripe webhook retries", 0.95, "verified",
            billing_text, pack_vector(embedder.embed(billing_text)), now, now, now,
            "per_1", "maya@corp.com", "Staff Engineer", "Payments", None,
            "Europe/Berlin", None, 1, now, now,
            "sub_1", "Stripe webhook delivery", '["stripe"]', now, now,
            2, "human_confirm",
        ),
        (
            "res_2", "per_2", "bob@corp.com", "Bob Lee",
            "sub_2", "payroll-batch", "payroll-batch", "service",
            "knows", "Monthly payroll batch job", 0.55, "inferred",
            "payroll batch salaries bob@corp.com Finance",
            pack_vector(embedder.embed("payroll batch salaries bob@corp.com Finance")),
            None, now, now,
            "per_2", "bob@corp.com", "Engineer", "Finance", None,
            "UTC", None, 1, now, now,
            "sub_2", "Payroll runs", "[]", now, now,
            1, "agent_update",
        ),
    ]

    stored_tokens: dict[str, dict[str, Any]] = {}

    def handler(sql: str, params: Any) -> tuple[Any, list[Any], int]:
        if "FROM [dbo].[responsibilities] r" in sql and "JOIN [dbo].[people] p" in sql:
            return search_cols, rows, len(rows)
        if "SELECT TOP 1 1 FROM [dbo].[evidence_log]" in sql:
            return [("one",)], [(1,)] if params == ("ci:pr_merge", "pr:1") else [], 0
        if "INSERT INTO [dbo].[api_tokens]" in sql:
            tok_id, label, handle, roles_json, prefix, tok_hash, created_at = params
            stored_tokens[tok_id] = {
                "id": tok_id, "label": label, "handle": handle, "roles_json": roles_json,
                "token_prefix": prefix, "token_hash": tok_hash, "revoked": 0,
                "created_at": created_at, "last_used_at": None,
            }
            return None, [], 1
        if "SELECT * FROM [dbo].[api_tokens] WHERE id = ?" in sql:
            rec = stored_tokens[params[0]]
            return None, [rec], 1
        if "WHERE token_hash = ? AND revoked = 0" in sql:
            matches = [t for t in stored_tokens.values() if t["token_hash"] == params[0] and not t["revoked"]]
            return None, matches, len(matches)
        if "UPDATE [dbo].[api_tokens] SET last_used_at" in sql:
            stored_tokens[params[1]]["last_used_at"] = params[0]
            return None, [], 1
        if "UPDATE [dbo].[api_tokens] SET revoked = 1" in sql:
            rec = stored_tokens.get(params[0])
            if rec and not rec["revoked"]:
                rec["revoked"] = 1
                return None, [], 1
            return None, [], 0
        return None, [], 0

    store = AzureSqlOrgStore(
        Settings(_env_file=None),
        conn=_FakeConn(handler=handler),
        embedder=embedder,
    )

    hits = store.search_owners("billing webhooks", limit=5, include_stale=False)
    assert len(hits) >= 1
    assert hits[0].person.handle == "maya@corp.com"
    assert hits[0].subject.name == "billing-webhooks"
    assert hits[0].keyword_score == 1.0
    assert hits[0].semantic_score > 0.5

    assert store.has_evidence(source="ci:pr_merge", reference_ref="pr:1") is True
    assert store.has_evidence(source="ci:pr_merge", reference_ref="pr:2") is False

    record, raw_token = store.create_token(label="CI", handle="maya@corp.com", roles=["member"])
    verified = store.verify_token(raw_token)
    assert verified is not None and verified.id == record.id
    assert store.revoke_token(record.id) is True
    assert store.verify_token(raw_token) is None
