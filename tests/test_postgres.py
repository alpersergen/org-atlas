"""Tests for PostgresOrgStore DDL, validation, hybrid search SQL, and entry point."""

import pytest

from org_atlas.config import Settings
from org_atlas.embeddings.local import LocalHashEmbeddingProvider
from org_atlas.models import RelationType, SubjectType
from org_atlas.registry import list_providers
from org_atlas.storage.postgres import PostgresOrgStore, _format_vector_literal


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._last = []
        self.rowcount = 1

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql, params=None):
        self.conn.executed.append((" ".join(sql.split()), params))
        norm = " ".join(sql.split()).lower()
        self._last = []
        if "plainto_tsquery" in norm:
            self._last = [
                {
                    "id": "res_1",
                    "person_id": "per_1",
                    "person_handle": "deniz",
                    "person_name": "Deniz Kaya",
                    "subject_id": "sub_1",
                    "subject_slug": "billing-webhooks",
                    "subject_name": "billing-webhooks",
                    "subject_type": "service",
                    "relation": "owns",
                    "summary": "Owns Stripe webhook retries",
                    "confidence": 0.95,
                    "status": "verified",
                    "evidence_count": 2,
                    "last_verified_at": "2026-12-20T10:00:00+00:00",
                    "created_at": "2026-12-10T10:00:00+00:00",
                    "updated_at": "2026-12-20T10:00:00+00:00",
                    "p_id": "per_1",
                    "p_email": None,
                    "p_role": "Senior Backend Engineer",
                    "p_team": "Payments",
                    "p_manager_handle": "maya",
                    "p_timezone": "UTC+3",
                    "p_async_prefs": "Slack thread",
                    "p_active": True,
                    "p_created_at": "2026-12-01T10:00:00+00:00",
                    "p_updated_at": "2026-12-20T10:00:00+00:00",
                    "s_id": "sub_1",
                    "s_description": "Webhook ingestion and DLQ replay",
                    "s_aliases_json": ["payments webhooks"],
                    "s_created_at": "2026-12-01T10:00:00+00:00",
                    "s_updated_at": "2026-12-20T10:00:00+00:00",
                    "kw_rank": 0.8,
                    "sem_score": 0.72,
                }
            ]

    def fetchone(self):
        return self._last[0] if self._last else None

    def fetchall(self):
        return list(self._last)


class _FakeConn:
    def __init__(self):
        self.executed = []
        self.commits = 0
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    def commit(self):
        self.commits += 1

    def close(self):
        self.closed = True


def test_postgres_entry_point_registered():
    assert "postgres" in list_providers("org_atlas.storage")


def test_postgres_schema_validation_and_ddl():
    with pytest.raises(ValueError):
        PostgresOrgStore(Settings(postgres_schema="bad;drop"), conn=_FakeConn())

    conn = _FakeConn()
    cfg = Settings(postgres_schema="org_atlas_app", embedding_dimensions=16)
    store = PostgresOrgStore(cfg, embedder=LocalHashEmbeddingProvider(dimensions=16), conn=conn)

    ddl_blob = "\n".join(sql for sql, _ in conn.executed)
    assert "CREATE SCHEMA IF NOT EXISTS org_atlas_app" in ddl_blob
    assert "CREATE EXTENSION IF NOT EXISTS vector" in ddl_blob
    assert "embedding vector(16)" in ddl_blob
    assert "USING GIN (search_tsv)" in ddl_blob
    assert "USING hnsw (embedding vector_cosine_ops)" in ddl_blob
    assert conn.commits >= 1

    # Search generates hybrid tsvector + pgvector cosine query
    hits = store.search_owners(
        "webhook retry",
        limit=5,
        subject_type=SubjectType.SERVICE,
        include_stale=False,
    )
    assert len(hits) == 1
    assert hits[0].person.handle == "deniz"
    assert hits[0].responsibility.relation == RelationType.OWNS
    search_sql, search_params = conn.executed[-1]
    assert "plainto_tsquery" in search_sql
    assert "<=> %s::vector" in search_sql
    assert "r.status != 'stale'" in search_sql
    assert search_params[0] == "webhook retry"
    assert search_params[1].startswith("[")


def test_vector_literal_formatting():
    assert _format_vector_literal([0.5, -1.0, 0.25]) == "[0.500000,-1.000000,0.250000]"


def test_postgres_reconnect_restores_search_path(monkeypatch):
    import sys
    import types

    created_conns: list[_FakeConn] = []

    def fake_connect(*_args, **_kwargs):
        c = _FakeConn()
        created_conns.append(c)
        return c

    fake_psycopg = types.ModuleType("psycopg")
    fake_psycopg.connect = fake_connect
    fake_rows = types.ModuleType("psycopg.rows")
    fake_rows.dict_row = object()
    monkeypatch.setitem(sys.modules, "psycopg", fake_psycopg)
    monkeypatch.setitem(sys.modules, "psycopg.rows", fake_rows)

    cfg = Settings(
        postgres_dsn="postgresql://user@localhost/orgatlas",
        postgres_schema="org_atlas_app",
        embedding_dimensions=8,
    )
    store = PostgresOrgStore(cfg, embedder=LocalHashEmbeddingProvider(dimensions=8))
    assert len(created_conns) == 1

    # Simulate dropped connection and reconnect
    created_conns[0].closed = True
    reconnected = store._connect()
    assert len(created_conns) == 2
    assert reconnected is created_conns[1]
    assert reconnected.executed == [("SET search_path TO org_atlas_app, public", None)]
    assert reconnected.commits == 1
