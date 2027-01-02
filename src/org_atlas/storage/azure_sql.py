"""Azure SQL Database / SQL Server storage backend using ``pyodbc`` (T-SQL).

Requires optional dependencies::

    pip install "org-atlas[azure-sql]"
    # Plus Microsoft Entra ID / Managed Identity token auth:
    pip install "org-atlas[azure-sql,azure]"

Uses:
  - Bounded ``NVARCHAR`` keys compatible with SQL Server indexes and ``UNIQUE`` constraints
  - ``VARBINARY(MAX)`` packed float32 embeddings with cosine similarity scoring
  - Keyword token overlap + embedding similarity + freshness/status weighting
"""

from __future__ import annotations

import json
import re
import secrets
import struct
import threading
import uuid
from typing import Any

from org_atlas.config import Settings
from org_atlas.embeddings.base import (
    EmbeddingProvider,
    cosine_similarity,
    pack_vector,
    unpack_vector,
)
from org_atlas.embeddings.local import LocalHashEmbeddingProvider
from org_atlas.models import (
    ApiTokenRecord,
    DecisionRecord,
    DecisionStatus,
    EvidenceRecord,
    InteractionType,
    OrgChartNode,
    Person,
    PersonProfile,
    RelationType,
    Responsibility,
    ResponsibilityStatus,
    SearchHit,
    Subject,
    SubjectInteraction,
    SubjectType,
    SystemTopology,
    utc_now,
)
from org_atlas.storage.base import (
    build_org_chart_nodes,
    build_system_topology,
    hash_token,
    initial_responsibility_confidence,
    parse_json_list,
    resolve_responsibility_update,
    row_to_decision,
    row_to_evidence,
    row_to_interaction,
    row_to_person,
    row_to_responsibility,
    row_to_subject,
    row_to_token,
    score_search_hit,
    slugify,
)

_SCHEMA_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")
SQL_COPT_SS_ACCESS_TOKEN = 1256
_AZURE_SQL_SCOPE = "https://database.windows.net/.default"


def pack_entra_token(token: str) -> bytes:
    """Encode an Entra ID access token for ODBC ``SQL_COPT_SS_ACCESS_TOKEN`` (UTF-16-LE)."""
    raw = token.encode("utf-16-le")
    return struct.pack(f"<I{len(raw)}s", len(raw), raw)


def _row_to_dict(cur: Any, row: Any) -> dict[str, Any]:
    if isinstance(row, dict):
        return row
    cols = [col[0] for col in (cur.description or ())]
    return dict(zip(cols, row, strict=False))


def _fetchone_dict(cur: Any) -> dict[str, Any] | None:
    row = cur.fetchone()
    return _row_to_dict(cur, row) if row is not None else None


def _fetchall_dicts(cur: Any) -> list[dict[str, Any]]:
    rows = cur.fetchall()
    return [_row_to_dict(cur, r) for r in rows]


def _keyword_overlap(query: str, text: str) -> float:
    q_tokens = set(_TOKEN_RE.findall(query.lower()))
    if not q_tokens:
        return 0.0
    t_tokens = set(_TOKEN_RE.findall(text.lower()))
    return len(q_tokens & t_tokens) / len(q_tokens)


class AzureSqlOrgStore:
    """Production OrgStore backed by Azure SQL Database / SQL Server (T-SQL via pyodbc)."""

    def __init__(
        self,
        settings: Settings | None = None,
        connection_string: str | None = None,
        embedder: EmbeddingProvider | None = None,
        *,
        conn: Any = None,
        credential: Any = None,
    ) -> None:
        self.settings = settings or Settings()
        self._credential: Any = credential
        self.connection_string = connection_string or self.settings.azure_sql_connection_string
        schema = self.settings.azure_sql_schema or "dbo"
        if not _SCHEMA_NAME_RE.match(schema):
            raise ValueError(f"Invalid Azure SQL schema name: {schema!r}")
        self.schema = schema
        self.embedder = embedder or LocalHashEmbeddingProvider(self.settings)
        self._lock = threading.RLock()
        self._conn: Any = conn
        self._owns_conn = conn is None
        if not self.connection_string and conn is None:
            raise ValueError(
                "AzureSqlOrgStore requires ORG_ATLAS_AZURE_SQL_CONNECTION_STRING "
                "(or an explicit conn)."
            )
        self.initialize()

    def _t(self, table: str) -> str:
        return f"[{self.schema}].[{table}]"

    def _connect(self) -> Any:
        if self._conn is not None and self._owns_conn and getattr(self._conn, "closed", False):
            # Dropped connection: reconnect (and fetch a fresh Entra token if enabled)
            self._conn = None
        if self._conn is None:
            try:
                import pyodbc
            except ImportError as exc:
                raise RuntimeError(
                    'Azure SQL backend requires optional dependency: pip install "org-atlas[azure-sql]"'
                ) from exc
            if not self.connection_string:
                raise ValueError("AzureSqlOrgStore requires ORG_ATLAS_AZURE_SQL_CONNECTION_STRING.")
            connect_kwargs: dict[str, Any] = {"autocommit": False}
            if self.settings.azure_sql_use_entra_auth:
                token = self._entra_token()
                connect_kwargs["attrs_before"] = {SQL_COPT_SS_ACCESS_TOKEN: pack_entra_token(token)}
            self._conn = pyodbc.connect(self.connection_string, **connect_kwargs)
            self._owns_conn = True
        return self._conn

    def _entra_token(self) -> str:
        if self._credential is None:
            try:
                from azure.identity import DefaultAzureCredential
            except ImportError as exc:
                raise RuntimeError(
                    'Entra ID Azure SQL auth requires: pip install "org-atlas[azure-sql,azure]"'
                ) from exc
            self._credential = DefaultAzureCredential()
        return self._credential.get_token(_AZURE_SQL_SCOPE).token

    def _exec_ddl(self, conn: Any) -> None:
        people = self._t("people")
        subjects = self._t("subjects")
        responsibilities = self._t("responsibilities")
        evidence = self._t("evidence_log")
        tokens = self._t("api_tokens")
        decisions = self._t("decisions")
        interactions = self._t("subject_interactions")

        statements: list[str] = []
        if self.schema != "dbo":
            statements.append(
                f"IF NOT EXISTS (SELECT 1 FROM sys.schemas WHERE name = N'{self.schema}') "
                f"EXEC(N'CREATE SCHEMA [{self.schema}]')"
            )
        statements.extend(
            [
                f"""
                IF OBJECT_ID(N'{people}', N'U') IS NULL
                CREATE TABLE {people} (
                    id NVARCHAR(64) PRIMARY KEY,
                    handle NVARCHAR(255) UNIQUE NOT NULL,
                    name NVARCHAR(255) NOT NULL,
                    email NVARCHAR(255) NULL,
                    role NVARCHAR(255) NULL,
                    team NVARCHAR(255) NULL,
                    manager_handle NVARCHAR(255) NULL,
                    timezone NVARCHAR(128) NULL,
                    async_prefs NVARCHAR(MAX) NULL,
                    active BIT NOT NULL DEFAULT 1,
                    created_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                    updated_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
                )
                """,
                f"""
                IF OBJECT_ID(N'{subjects}', N'U') IS NULL
                CREATE TABLE {subjects} (
                    id NVARCHAR(64) PRIMARY KEY,
                    slug NVARCHAR(255) UNIQUE NOT NULL,
                    name NVARCHAR(255) NOT NULL,
                    type NVARCHAR(32) NOT NULL DEFAULT N'domain',
                    description NVARCHAR(MAX) NOT NULL DEFAULT N'',
                    aliases_json NVARCHAR(MAX) NOT NULL DEFAULT N'[]',
                    access_request_url NVARCHAR(1024) NULL,
                    approval_group NVARCHAR(255) NULL,
                    created_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                    updated_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
                )
                """,
                f"""
                IF OBJECT_ID(N'{responsibilities}', N'U') IS NULL
                CREATE TABLE {responsibilities} (
                    id NVARCHAR(64) PRIMARY KEY,
                    person_id NVARCHAR(64) NOT NULL REFERENCES {people}(id) ON DELETE CASCADE,
                    subject_id NVARCHAR(64) NOT NULL REFERENCES {subjects}(id) ON DELETE CASCADE,
                    relation NVARCHAR(32) NOT NULL DEFAULT N'knows',
                    summary NVARCHAR(MAX) NOT NULL,
                    confidence FLOAT NOT NULL DEFAULT 0.55,
                    status NVARCHAR(32) NOT NULL DEFAULT N'inferred',
                    search_text NVARCHAR(MAX) NOT NULL DEFAULT N'',
                    embedding VARBINARY(MAX) NULL,
                    last_verified_at DATETIME2 NULL,
                    created_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                    updated_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                    CONSTRAINT uq_responsibilities_edge UNIQUE (person_id, subject_id, relation)
                )
                """,
                f"""
                IF OBJECT_ID(N'{evidence}', N'U') IS NULL
                CREATE TABLE {evidence} (
                    id NVARCHAR(64) PRIMARY KEY,
                    responsibility_id NVARCHAR(64) NOT NULL REFERENCES {responsibilities}(id) ON DELETE CASCADE,
                    source NVARCHAR(128) NOT NULL DEFAULT N'agent_update',
                    summary NVARCHAR(MAX) NOT NULL,
                    reference_ref NVARCHAR(512) NULL,
                    created_by NVARCHAR(255) NOT NULL,
                    created_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME()
                )
                """,
                f"""
                IF OBJECT_ID(N'{tokens}', N'U') IS NULL
                CREATE TABLE {tokens} (
                    id NVARCHAR(64) PRIMARY KEY,
                    label NVARCHAR(255) NOT NULL,
                    handle NVARCHAR(255) NOT NULL,
                    roles_json NVARCHAR(MAX) NOT NULL DEFAULT N'["member"]',
                    token_prefix NVARCHAR(32) NOT NULL,
                    token_hash NVARCHAR(64) UNIQUE NOT NULL,
                    revoked BIT NOT NULL DEFAULT 0,
                    created_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                    last_used_at DATETIME2 NULL
                )
                """,
                f"""
                IF OBJECT_ID(N'{decisions}', N'U') IS NULL
                CREATE TABLE {decisions} (
                    id NVARCHAR(64) PRIMARY KEY,
                    subject_id NVARCHAR(64) NOT NULL REFERENCES {subjects}(id) ON DELETE CASCADE,
                    adr_key NVARCHAR(64) NOT NULL,
                    title NVARCHAR(255) NOT NULL,
                    status NVARCHAR(32) NOT NULL DEFAULT N'proposed',
                    context NVARCHAR(MAX) NOT NULL,
                    decision NVARCHAR(MAX) NOT NULL,
                    consequences NVARCHAR(MAX) NOT NULL DEFAULT N'',
                    author_handle NVARCHAR(255) NULL,
                    source NVARCHAR(128) NOT NULL DEFAULT N'agent_update',
                    source_path NVARCHAR(512) NULL,
                    source_url NVARCHAR(1024) NULL,
                    decided_at NVARCHAR(64) NULL,
                    created_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                    updated_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                    CONSTRAINT uq_decisions_subject_key UNIQUE (subject_id, adr_key)
                )
                """,
                # Omit ON DELETE CASCADE on both FKs to avoid SQL Server Msg 1785 multiple cascade paths
                f"""
                IF OBJECT_ID(N'{interactions}', N'U') IS NULL
                CREATE TABLE {interactions} (
                    id NVARCHAR(64) PRIMARY KEY,
                    source_subject_id NVARCHAR(64) NOT NULL REFERENCES {subjects}(id),
                    target_subject_id NVARCHAR(64) NOT NULL REFERENCES {subjects}(id),
                    relation NVARCHAR(32) NOT NULL,
                    protocol NVARCHAR(128) NULL,
                    summary NVARCHAR(MAX) NOT NULL,
                    status NVARCHAR(32) NOT NULL DEFAULT N'inferred',
                    confidence FLOAT NOT NULL DEFAULT 0.55,
                    source NVARCHAR(128) NOT NULL DEFAULT N'agent_update',
                    reference_ref NVARCHAR(512) NULL,
                    created_by NVARCHAR(255) NOT NULL,
                    created_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                    updated_at DATETIME2 NOT NULL DEFAULT SYSUTCDATETIME(),
                    CONSTRAINT uq_subject_interactions_edge UNIQUE (source_subject_id, target_subject_id, relation)
                )
                """,
            ]
        )
        with conn.cursor() as cur:
            for sql in statements:
                cur.execute(sql)
        conn.commit()

    def initialize(self) -> None:
        with self._lock:
            self._exec_ddl(self._connect())

    def close(self) -> None:
        with self._lock:
            if self._conn is not None and self._owns_conn:
                self._conn.close()
                self._conn = None

    # ------------------------------------------------------------------
    # Row mappers & helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_person(row: dict[str, Any]) -> Person:
        return row_to_person(row)

    @staticmethod
    def _row_to_subject(row: dict[str, Any]) -> Subject:
        return row_to_subject(row)

    @staticmethod
    def _row_to_evidence(row: dict[str, Any]) -> EvidenceRecord:
        return row_to_evidence(row)

    @staticmethod
    def _row_to_responsibility(row: dict[str, Any]) -> Responsibility:
        return row_to_responsibility(row)

    def _reindex_responsibility(self, cur: Any, responsibility_id: str) -> None:
        cur.execute(
            f"""
            SELECT r.id, r.relation, r.summary,
                   p.name AS p_name, p.handle AS p_handle, p.role AS p_role, p.team AS p_team,
                   s.name AS s_name, s.slug AS s_slug, s.aliases_json AS s_aliases_json,
                   s.description AS s_description, s.approval_group AS s_approval_group
            FROM {self._t('responsibilities')} r
            JOIN {self._t('people')} p ON p.id = r.person_id
            JOIN {self._t('subjects')} s ON s.id = r.subject_id
            WHERE r.id = ?
            """,
            (responsibility_id,),
        )
        row = _fetchone_dict(cur)
        if not row:
            return
        aliases = " ".join(parse_json_list(row.get("s_aliases_json")))
        search_text = " ".join(
            part
            for part in [
                row.get("s_name"),
                row.get("s_slug"),
                aliases,
                row.get("s_description"),
                row.get("s_approval_group"),
                row.get("relation"),
                row.get("summary"),
                row.get("p_name"),
                row.get("p_handle"),
                row.get("p_role"),
                row.get("p_team"),
            ]
            if part
        )
        vec_blob = (
            pack_vector(self.embedder.embed(search_text))
            if self.settings.search_provider == "store"
            else None
        )
        cur.execute(
            f"""
            UPDATE {self._t('responsibilities')}
            SET search_text = ?, embedding = ?
            WHERE id = ?
            """,
            (search_text, vec_blob, responsibility_id),
        )

    def _fetch_responsibility(self, cur: Any, responsibility_id: str) -> Responsibility | None:
        cur.execute(
            f"""
            SELECT r.*,
                   p.handle AS person_handle, p.name AS person_name,
                   s.slug AS subject_slug, s.name AS subject_name, s.type AS subject_type,
                   (SELECT COUNT(*) FROM {self._t('evidence_log')} e WHERE e.responsibility_id = r.id) AS evidence_count,
                   (SELECT TOP 1 e.source FROM {self._t('evidence_log')} e WHERE e.responsibility_id = r.id ORDER BY e.created_at DESC) AS latest_source
            FROM {self._t('responsibilities')} r
            JOIN {self._t('people')} p ON p.id = r.person_id
            JOIN {self._t('subjects')} s ON s.id = r.subject_id
            WHERE r.id = ?
            """,
            (responsibility_id,),
        )
        row = _fetchone_dict(cur)
        return self._row_to_responsibility(row) if row else None

    # ------------------------------------------------------------------
    # People & Org Chart
    # ------------------------------------------------------------------

    def upsert_person(
        self,
        *,
        handle: str,
        name: str,
        email: str | None = None,
        role: str | None = None,
        team: str | None = None,
        manager_handle: str | None = None,
        timezone: str | None = None,
        async_prefs: str | None = None,
        active: bool = True,
    ) -> Person:
        normalized_handle = handle.strip().lower().lstrip("@")
        normalized_manager = (
            manager_handle.strip().lower().lstrip("@") if manager_handle else None
        )
        now = utc_now()
        people_tbl = self._t("people")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {people_tbl} WHERE handle = ?", (normalized_handle,))
                existing = _fetchone_dict(cur)
                if existing:
                    person_id = existing["id"]
                    cur.execute(
                        f"""
                        UPDATE {people_tbl}
                        SET name = ?,
                            email = COALESCE(?, email),
                            role = COALESCE(?, role),
                            team = COALESCE(?, team),
                            manager_handle = COALESCE(?, manager_handle),
                            timezone = COALESCE(?, timezone),
                            async_prefs = COALESCE(?, async_prefs),
                            active = ?,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            name.strip() or existing["name"],
                            email,
                            role,
                            team,
                            normalized_manager,
                            timezone,
                            async_prefs,
                            1 if active else 0,
                            now,
                            person_id,
                        ),
                    )
                    cur.execute(
                        f"SELECT id FROM {self._t('responsibilities')} WHERE person_id = ?",
                        (person_id,),
                    )
                    for r in _fetchall_dicts(cur):
                        self._reindex_responsibility(cur, r["id"])
                else:
                    person_id = f"per_{uuid.uuid4().hex[:12]}"
                    cur.execute(
                        f"""
                        INSERT INTO {people_tbl} (
                            id, handle, name, email, role, team, manager_handle,
                            timezone, async_prefs, active, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            person_id,
                            normalized_handle,
                            name.strip() or normalized_handle,
                            email,
                            role,
                            team,
                            normalized_manager,
                            timezone,
                            async_prefs,
                            1 if active else 0,
                            now,
                            now,
                        ),
                    )
                cur.execute(f"SELECT * FROM {people_tbl} WHERE id = ?", (person_id,))
                row = _fetchone_dict(cur)
            conn.commit()
            assert row is not None
            return self._row_to_person(row)

    def get_person(self, handle_or_id: str) -> Person | None:
        key = handle_or_id.strip().lower().lstrip("@")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT * FROM {self._t('people')} WHERE handle = ? OR id = ?",
                    (key, handle_or_id.strip()),
                )
                row = _fetchone_dict(cur)
            return self._row_to_person(row) if row else None

    def list_people(self, team: str | None = None) -> list[Person]:
        people_tbl = self._t("people")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                if team:
                    cur.execute(
                        f"SELECT * FROM {people_tbl} WHERE active = 1 AND LOWER(team) = LOWER(?) ORDER BY name",
                        (team.strip(),),
                    )
                else:
                    cur.execute(f"SELECT * FROM {people_tbl} WHERE active = 1 ORDER BY name")
                rows = _fetchall_dicts(cur)
            return [self._row_to_person(r) for r in rows]

    def get_person_profile(self, handle_or_id: str) -> PersonProfile | None:
        person = self.get_person(handle_or_id)
        if not person:
            return None
        people_tbl = self._t("people")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                manager = None
                if person.manager_handle:
                    cur.execute(
                        f"SELECT * FROM {people_tbl} WHERE handle = ?",
                        (person.manager_handle,),
                    )
                    mrow = _fetchone_dict(cur)
                    manager = self._row_to_person(mrow) if mrow else None
                cur.execute(
                    f"SELECT * FROM {people_tbl} WHERE manager_handle = ? AND active = 1 ORDER BY name",
                    (person.handle,),
                )
                direct_reports = [self._row_to_person(r) for r in _fetchall_dicts(cur)]
                cur.execute(
                    f"""
                    SELECT TOP 20 e.*
                    FROM {self._t('evidence_log')} e
                    JOIN {self._t('responsibilities')} r ON r.id = e.responsibility_id
                    WHERE r.person_id = ?
                    ORDER BY e.created_at DESC
                    """,
                    (person.id,),
                )
                evidence = [self._row_to_evidence(r) for r in _fetchall_dicts(cur)]
        return PersonProfile(
            person=person,
            manager=manager,
            direct_reports=direct_reports,
            responsibilities=self.list_responsibilities(person_handle=person.handle, limit=100),
            recent_evidence=evidence,
        )

    def get_org_chart(
        self,
        root_handle: str | None = None,
        team: str | None = None,
        max_depth: int = 4,
    ) -> list[OrgChartNode]:
        people = self.list_people(team=team)
        if not people:
            return []

        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT p.handle, s.name, r.relation, r.confidence
                    FROM {self._t('responsibilities')} r
                    JOIN {self._t('people')} p ON p.id = r.person_id
                    JOIN {self._t('subjects')} s ON s.id = r.subject_id
                    WHERE r.status != N'stale'
                    ORDER BY r.confidence DESC
                    """
                )
                subj_rows = _fetchall_dicts(cur)
        top_subjects: dict[str, list[str]] = {}
        for sr in subj_rows:
            bucket = top_subjects.setdefault(sr["handle"], [])
            label = f"{sr['name']} ({sr['relation']})"
            if label not in bucket and len(bucket) < 5:
                bucket.append(label)

        fallback_root = None
        if root_handle:
            key = root_handle.strip().lower().lstrip("@")
            if key not in {p.handle for p in people}:
                fallback_root = self.get_person(key)
        return build_org_chart_nodes(
            people, top_subjects, root_handle=root_handle, max_depth=max_depth, fallback_root=fallback_root
        )

    # ------------------------------------------------------------------
    # Subjects
    # ------------------------------------------------------------------

    def _find_subject_by_name_or_alias(self, cur: Any, name: str) -> dict[str, Any] | None:
        slug = slugify(name)
        subjects_tbl = self._t("subjects")
        cur.execute(f"SELECT * FROM {subjects_tbl} WHERE slug = ?", (slug,))
        row = _fetchone_dict(cur)
        if row:
            return row
        target = name.strip().lower()
        cur.execute(f"SELECT * FROM {subjects_tbl}")
        for candidate in _fetchall_dicts(cur):
            aliases = parse_json_list(candidate.get("aliases_json"))
            lower_aliases = {a.lower() for a in aliases}
            slug_aliases = {slugify(a) for a in aliases}
            if target == candidate["name"].lower() or target in lower_aliases or slug in slug_aliases:
                return candidate
        return None

    def upsert_subject(
        self,
        *,
        name: str,
        type: SubjectType = SubjectType.DOMAIN,
        description: str = "",
        aliases: list[str] | None = None,
        access_request_url: str | None = None,
        approval_group: str | None = None,
    ) -> Subject:
        now = utc_now()
        clean_name = name.strip()
        clean_desc = description.strip()
        clean_url = access_request_url.strip() if access_request_url else None
        clean_group = approval_group.strip() if approval_group else None
        subjects_tbl = self._t("subjects")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                existing = self._find_subject_by_name_or_alias(cur, clean_name)
                if existing:
                    merged_aliases = list(
                        dict.fromkeys(
                            parse_json_list(existing.get("aliases_json"))
                            + [a.strip() for a in (aliases or []) if a.strip()]
                        )
                    )
                    subject_id = existing["id"]
                    cur.execute(
                        f"""
                        UPDATE {subjects_tbl}
                        SET description = CASE WHEN ? != N'' THEN ? ELSE description END,
                            type = ?,
                            aliases_json = ?,
                            access_request_url = COALESCE(?, access_request_url),
                            approval_group = COALESCE(?, approval_group),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            clean_desc,
                            clean_desc,
                            type.value,
                            json.dumps(merged_aliases),
                            clean_url,
                            clean_group,
                            now,
                            subject_id,
                        ),
                    )
                    cur.execute(
                        f"SELECT id FROM {self._t('responsibilities')} WHERE subject_id = ?",
                        (subject_id,),
                    )
                    for r in _fetchall_dicts(cur):
                        self._reindex_responsibility(cur, r["id"])
                else:
                    subject_id = f"sub_{uuid.uuid4().hex[:12]}"
                    cur.execute(
                        f"""
                        INSERT INTO {subjects_tbl} (
                            id, slug, name, type, description, aliases_json,
                            access_request_url, approval_group, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            subject_id,
                            slugify(clean_name),
                            clean_name,
                            type.value,
                            clean_desc,
                            json.dumps([a.strip() for a in (aliases or []) if a.strip()]),
                            clean_url,
                            clean_group,
                            now,
                            now,
                        ),
                    )
                cur.execute(f"SELECT * FROM {subjects_tbl} WHERE id = ?", (subject_id,))
                row = _fetchone_dict(cur)
            conn.commit()
            assert row is not None
            return self._row_to_subject(row)

    def list_subjects(self) -> list[Subject]:
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {self._t('subjects')} ORDER BY name")
                rows = _fetchall_dicts(cur)
            return [self._row_to_subject(r) for r in rows]

    # ------------------------------------------------------------------
    # Responsibilities & Append-only Evidence
    # ------------------------------------------------------------------

    def propose_responsibility(
        self,
        *,
        person_handle: str,
        person_name: str | None = None,
        subject_name: str,
        subject_type: SubjectType = SubjectType.DOMAIN,
        relation: RelationType = RelationType.KNOWS,
        summary: str,
        source: str = "agent_update",
        reference_ref: str | None = None,
        created_by: str,
        status: ResponsibilityStatus = ResponsibilityStatus.INFERRED,
        confidence: float | None = None,
        access_request_url: str | None = None,
        approval_group: str | None = None,
    ) -> tuple[Responsibility, EvidenceRecord]:
        normalized_handle = person_handle.strip().lower().lstrip("@")
        now = utc_now()
        person = self.get_person(normalized_handle) or self.upsert_person(
            handle=normalized_handle,
            name=person_name or normalized_handle.replace(".", " ").replace("-", " ").title(),
        )
        subject = self.upsert_subject(
            name=subject_name,
            type=subject_type,
            access_request_url=access_request_url,
            approval_group=approval_group,
        )
        resp_tbl = self._t("responsibilities")
        ev_tbl = self._t("evidence_log")

        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT * FROM {resp_tbl}
                    WHERE person_id = ? AND subject_id = ? AND relation = ?
                    """,
                    (person.id, subject.id, relation.value),
                )
                existing = _fetchone_dict(cur)
                if existing:
                    resp_id = existing["id"]
                    new_status, new_conf, new_summary = resolve_responsibility_update(
                        existing_status=ResponsibilityStatus(existing["status"]),
                        existing_confidence=float(existing["confidence"]),
                        existing_summary=existing["summary"],
                        incoming_status=status,
                        incoming_summary=summary,
                        incoming_confidence=confidence,
                        evidence_confidence_boost=self.settings.evidence_confidence_boost,
                        max_inferred_confidence=self.settings.max_inferred_confidence,
                    )
                    cur.execute(
                        f"""
                        UPDATE {resp_tbl}
                        SET summary = ?,
                            confidence = ?,
                            status = ?,
                            last_verified_at = CASE WHEN ? = N'verified' THEN ? ELSE last_verified_at END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (new_summary, new_conf, new_status.value, new_status.value, now, now, resp_id),
                    )
                else:
                    resp_id = f"res_{uuid.uuid4().hex[:12]}"
                    init_conf = initial_responsibility_confidence(
                        status=status,
                        confidence=confidence,
                        default_inferred_confidence=self.settings.default_inferred_confidence,
                    )
                    cur.execute(
                        f"""
                        INSERT INTO {resp_tbl} (
                            id, person_id, subject_id, relation, summary, confidence,
                            status, last_verified_at, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            resp_id,
                            person.id,
                            subject.id,
                            relation.value,
                            summary.strip(),
                            init_conf,
                            status.value,
                            now if status == ResponsibilityStatus.VERIFIED else None,
                            now,
                            now,
                        ),
                    )

                ev_id = f"ev_{uuid.uuid4().hex[:12]}"
                cur.execute(
                    f"""
                    INSERT INTO {ev_tbl} (
                        id, responsibility_id, source, summary, reference_ref, created_by, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (ev_id, resp_id, source, summary.strip(), reference_ref, created_by, now),
                )
                self._reindex_responsibility(cur, resp_id)
                resp = self._fetch_responsibility(cur, resp_id)
                cur.execute(f"SELECT * FROM {ev_tbl} WHERE id = ?", (ev_id,))
                ev_row = _fetchone_dict(cur)
            conn.commit()
            assert resp is not None
            assert ev_row is not None
            return resp, self._row_to_evidence(ev_row)

    def confirm_responsibility(
        self,
        *,
        responsibility_id: str,
        confirmed_by: str,
        summary: str | None = None,
        relation: RelationType | None = None,
    ) -> Responsibility | None:
        now = utc_now()
        resp_tbl = self._t("responsibilities")
        ev_tbl = self._t("evidence_log")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {resp_tbl} WHERE id = ?", (responsibility_id,))
                existing = _fetchone_dict(cur)
                if not existing:
                    return None
                cur.execute(
                    f"""
                    UPDATE {resp_tbl}
                    SET status = N'verified',
                        confidence = 0.95,
                        summary = ?,
                        relation = ?,
                        last_verified_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        summary.strip() if summary else existing["summary"],
                        relation.value if relation else existing["relation"],
                        now,
                        now,
                        responsibility_id,
                    ),
                )
                cur.execute(
                    f"""
                    INSERT INTO {ev_tbl} (
                        id, responsibility_id, source, summary, reference_ref, created_by, created_at
                    )
                    VALUES (?, ?, N'human_confirm', ?, NULL, ?, ?)
                    """,
                    (
                        f"ev_{uuid.uuid4().hex[:12]}",
                        responsibility_id,
                        f"Verified by @{confirmed_by}",
                        confirmed_by,
                        now,
                    ),
                )
                self._reindex_responsibility(cur, responsibility_id)
                updated = self._fetch_responsibility(cur, responsibility_id)
            conn.commit()
            return updated

    def flag_stale(
        self,
        *,
        responsibility_id: str,
        flagged_by: str,
        reason: str,
    ) -> Responsibility | None:
        now = utc_now()
        resp_tbl = self._t("responsibilities")
        ev_tbl = self._t("evidence_log")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {resp_tbl} WHERE id = ?", (responsibility_id,))
                existing = _fetchone_dict(cur)
                if not existing:
                    return None
                new_conf = min(float(existing["confidence"]), 0.25)
                cur.execute(
                    f"""
                    UPDATE {resp_tbl}
                    SET status = N'stale', confidence = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_conf, now, responsibility_id),
                )
                cur.execute(
                    f"""
                    INSERT INTO {ev_tbl} (
                        id, responsibility_id, source, summary, reference_ref, created_by, created_at
                    )
                    VALUES (?, ?, N'flagged_stale', ?, NULL, ?, ?)
                    """,
                    (
                        f"ev_{uuid.uuid4().hex[:12]}",
                        responsibility_id,
                        f"Flagged stale: {reason.strip()}",
                        flagged_by,
                        now,
                    ),
                )
                updated = self._fetch_responsibility(cur, responsibility_id)
            conn.commit()
            return updated

    def has_evidence(self, *, source: str, reference_ref: str) -> bool:
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT TOP 1 1 FROM {self._t('evidence_log')} WHERE source = ? AND reference_ref = ?",
                    (source, reference_ref),
                )
                row = cur.fetchone()
            return row is not None

    def list_responsibilities(
        self,
        *,
        status: ResponsibilityStatus | None = None,
        person_handle: str | None = None,
        limit: int = 50,
    ) -> list[Responsibility]:
        clauses: list[str] = []
        params: list[Any] = [int(limit)]
        if status:
            clauses.append("r.status = ?")
            params.append(status.value)
        if person_handle:
            clauses.append("p.handle = ?")
            params.append(person_handle.strip().lower().lstrip("@"))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT TOP (?) r.*,
                           p.handle AS person_handle, p.name AS person_name,
                           s.slug AS subject_slug, s.name AS subject_name, s.type AS subject_type,
                           (SELECT COUNT(*) FROM {self._t('evidence_log')} e WHERE e.responsibility_id = r.id) AS evidence_count,
                           (SELECT TOP 1 e.source FROM {self._t('evidence_log')} e WHERE e.responsibility_id = r.id ORDER BY e.created_at DESC) AS latest_source
                    FROM {self._t('responsibilities')} r
                    JOIN {self._t('people')} p ON p.id = r.person_id
                    JOIN {self._t('subjects')} s ON s.id = r.subject_id
                    {where}
                    ORDER BY r.updated_at DESC
                    """,
                    tuple(params),
                )
                rows = _fetchall_dicts(cur)
            return [self._row_to_responsibility(r) for r in rows]

    # ------------------------------------------------------------------
    # Hybrid Search (keyword overlap + packed float32 cosine similarity)
    # ------------------------------------------------------------------

    def search_owners(
        self,
        query: str,
        *,
        limit: int = 10,
        subject_type: SubjectType | None = None,
        relation: RelationType | None = None,
        include_stale: bool = True,
    ) -> list[SearchHit]:
        query_vec = self.embedder.embed(query)
        clauses = ["p.active = 1"]
        params: list[Any] = []
        if subject_type:
            clauses.append("s.type = ?")
            params.append(subject_type.value)
        if relation:
            clauses.append("r.relation = ?")
            params.append(relation.value)
        if not include_stale:
            clauses.append("r.status != N'stale'")
        where = " AND ".join(clauses)

        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT r.*,
                           p.id AS p_id, p.handle AS person_handle, p.name AS person_name,
                           p.email AS p_email, p.role AS p_role, p.team AS p_team,
                           p.manager_handle AS p_manager_handle, p.timezone AS p_timezone,
                           p.async_prefs AS p_async_prefs, p.active AS p_active,
                           p.created_at AS p_created_at, p.updated_at AS p_updated_at,
                           s.id AS s_id, s.slug AS subject_slug, s.name AS subject_name,
                           s.type AS subject_type, s.description AS s_description,
                           s.aliases_json AS s_aliases_json,
                           s.access_request_url AS s_access_request_url,
                           s.approval_group AS s_approval_group,
                           s.created_at AS s_created_at, s.updated_at AS s_updated_at,
                           (SELECT COUNT(*) FROM {self._t('evidence_log')} e WHERE e.responsibility_id = r.id) AS evidence_count,
                           (SELECT TOP 1 e.source FROM {self._t('evidence_log')} e WHERE e.responsibility_id = r.id ORDER BY e.created_at DESC) AS latest_source
                    FROM {self._t('responsibilities')} r
                    JOIN {self._t('people')} p ON p.id = r.person_id
                    JOIN {self._t('subjects')} s ON s.id = r.subject_id
                    WHERE {where}
                    """,
                    tuple(params),
                )
                rows = _fetchall_dicts(cur)

        now = utc_now()
        hits: list[SearchHit] = []
        for row in rows:
            resp = self._row_to_responsibility(row)
            kw_score = _keyword_overlap(query, row.get("search_text") or "")
            raw_emb = row.get("embedding")
            sem_score = max(0.0, cosine_similarity(query_vec, unpack_vector(raw_emb)))
            hit = score_search_hit(
                row=row,
                resp=resp,
                query=query,
                keyword_score=kw_score,
                semantic_score=sem_score,
                stale_after_days=self.settings.stale_after_days,
                now=now,
            )
            if hit is not None:
                hits.append(hit)
        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:limit]

    # ------------------------------------------------------------------
    # API Tokens
    # ------------------------------------------------------------------

    def create_token(
        self,
        *,
        label: str,
        handle: str,
        roles: list[str] | None = None,
    ) -> tuple[ApiTokenRecord, str]:
        normalized_handle = handle.strip().lower().lstrip("@")
        raw_token = f"oa_{secrets.token_urlsafe(32)}"
        token_id = f"tok_{uuid.uuid4().hex[:12]}"
        role_list = roles or ["member"]
        now = utc_now()
        tokens_tbl = self._t("api_tokens")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    INSERT INTO {tokens_tbl} (
                        id, label, handle, roles_json, token_prefix, token_hash, revoked, created_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                    """,
                    (
                        token_id,
                        label.strip(),
                        normalized_handle,
                        json.dumps(role_list),
                        raw_token[:10],
                        hash_token(raw_token),
                        now,
                    ),
                )
                cur.execute(f"SELECT * FROM {tokens_tbl} WHERE id = ?", (token_id,))
                row = _fetchone_dict(cur)
            conn.commit()
        assert row is not None
        return row_to_token(row), raw_token

    def verify_token(self, raw_token: str) -> ApiTokenRecord | None:
        token_hash = hash_token(raw_token.strip())
        now = utc_now()
        tokens_tbl = self._t("api_tokens")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT * FROM {tokens_tbl} WHERE token_hash = ? AND revoked = 0",
                    (token_hash,),
                )
                row = _fetchone_dict(cur)
                if not row:
                    return None
                cur.execute(
                    f"UPDATE {tokens_tbl} SET last_used_at = ? WHERE id = ?",
                    (now, row["id"]),
                )
            conn.commit()
        return row_to_token(row, last_used_at=now)

    def list_tokens(self) -> list[ApiTokenRecord]:
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {self._t('api_tokens')} ORDER BY created_at DESC")
                rows = _fetchall_dicts(cur)
        return [row_to_token(r) for r in rows]

    def revoke_token(self, token_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {self._t('api_tokens')} SET revoked = 1 WHERE id = ? AND revoked = 0",
                    (token_id,),
                )
                changed = cur.rowcount > 0
            conn.commit()
        return changed

    # ------------------------------------------------------------------
    # Architectural Decision Records (ADRs)
    # ------------------------------------------------------------------

    def _fetch_decision(self, cur: Any, decision_id: str) -> DecisionRecord | None:
        cur.execute(
            f"""
            SELECT d.*, s.slug AS subject_slug, s.name AS subject_name
            FROM {self._t('decisions')} d
            JOIN {self._t('subjects')} s ON s.id = d.subject_id
            WHERE d.id = ?
            """,
            (decision_id,),
        )
        row = _fetchone_dict(cur)
        return row_to_decision(row) if row else None

    def upsert_decision(
        self,
        *,
        subject_name: str,
        subject_type: SubjectType = SubjectType.REPO,
        adr_key: str,
        title: str,
        context: str,
        decision: str,
        consequences: str = "",
        status: DecisionStatus = DecisionStatus.PROPOSED,
        author_handle: str | None = None,
        source: str = "agent_update",
        source_path: str | None = None,
        source_url: str | None = None,
        decided_at: str | None = None,
    ) -> DecisionRecord:
        subject = self.upsert_subject(name=subject_name, type=subject_type)
        key = adr_key.strip().upper() or slugify(title).upper()[:32]
        author = author_handle.strip().lower().lstrip("@") if author_handle else None
        now = utc_now()
        dec_tbl = self._t("decisions")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT id FROM {dec_tbl} WHERE subject_id = ? AND adr_key = ?",
                    (subject.id, key),
                )
                existing = _fetchone_dict(cur)
                if existing:
                    decision_id = existing["id"]
                    cur.execute(
                        f"""
                        UPDATE {dec_tbl}
                        SET title = ?,
                            status = ?,
                            context = ?,
                            decision = ?,
                            consequences = ?,
                            author_handle = COALESCE(?, author_handle),
                            source = ?,
                            source_path = COALESCE(?, source_path),
                            source_url = COALESCE(?, source_url),
                            decided_at = COALESCE(?, decided_at),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            title.strip(),
                            status.value,
                            context.strip(),
                            decision.strip(),
                            consequences.strip(),
                            author,
                            source.strip() or "agent_update",
                            source_path,
                            source_url,
                            decided_at,
                            now,
                            decision_id,
                        ),
                    )
                else:
                    decision_id = f"dec_{uuid.uuid4().hex[:12]}"
                    cur.execute(
                        f"""
                        INSERT INTO {dec_tbl} (
                            id, subject_id, adr_key, title, status, context, decision,
                            consequences, author_handle, source, source_path, source_url,
                            decided_at, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            decision_id,
                            subject.id,
                            key,
                            title.strip(),
                            status.value,
                            context.strip(),
                            decision.strip(),
                            consequences.strip(),
                            author,
                            source.strip() or "agent_update",
                            source_path,
                            source_url,
                            decided_at,
                            now,
                            now,
                        ),
                    )
                rec = self._fetch_decision(cur, decision_id)
            conn.commit()
            assert rec is not None
            return rec

    def list_decisions(
        self,
        *,
        subject: str | None = None,
        status: DecisionStatus | None = None,
        query: str | None = None,
        limit: int = 50,
    ) -> list[DecisionRecord]:
        clauses: list[str] = []
        params: list[Any] = [int(limit)]
        if subject:
            clauses.append("(s.slug = ? OR LOWER(s.name) = LOWER(?))")
            params.extend([slugify(subject), subject.strip()])
        if status:
            clauses.append("d.status = ?")
            params.append(status.value)
        if query and query.strip():
            like = f"%{query.strip().lower()}%"
            clauses.append(
                "(LOWER(d.title) LIKE ? OR LOWER(d.context) LIKE ? OR LOWER(d.decision) LIKE ? "
                "OR LOWER(d.consequences) LIKE ? OR LOWER(d.adr_key) LIKE ? OR LOWER(s.name) LIKE ?)"
            )
            params.extend([like, like, like, like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT TOP (?) d.*, s.slug AS subject_slug, s.name AS subject_name
                    FROM {self._t('decisions')} d
                    JOIN {self._t('subjects')} s ON s.id = d.subject_id
                    {where}
                    ORDER BY d.updated_at DESC
                    """,
                    tuple(params),
                )
                rows = _fetchall_dicts(cur)
            return [row_to_decision(r) for r in rows]

    def update_decision_status(
        self,
        *,
        decision_id: str,
        status: DecisionStatus,
    ) -> DecisionRecord | None:
        now = utc_now()
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"UPDATE {self._t('decisions')} SET status = ?, updated_at = ? WHERE id = ?",
                    (status.value, now, decision_id),
                )
                if cur.rowcount == 0:
                    return None
                rec = self._fetch_decision(cur, decision_id)
            conn.commit()
            return rec

    # ------------------------------------------------------------------
    # Subject-to-Subject Interactions (Topology / Blast Radius)
    # ------------------------------------------------------------------

    def _fetch_interaction(self, cur: Any, interaction_id: str) -> SubjectInteraction | None:
        cur.execute(
            f"""
            SELECT i.*,
                   src.slug AS source_subject_slug, src.name AS source_subject_name,
                   tgt.slug AS target_subject_slug, tgt.name AS target_subject_name
            FROM {self._t('subject_interactions')} i
            JOIN {self._t('subjects')} src ON src.id = i.source_subject_id
            JOIN {self._t('subjects')} tgt ON tgt.id = i.target_subject_id
            WHERE i.id = ?
            """,
            (interaction_id,),
        )
        row = _fetchone_dict(cur)
        return row_to_interaction(row) if row else None

    def propose_interaction(
        self,
        *,
        source_subject_name: str,
        source_subject_type: SubjectType = SubjectType.REPO,
        target_subject_name: str,
        target_subject_type: SubjectType = SubjectType.SERVICE,
        relation: InteractionType,
        summary: str,
        protocol: str | None = None,
        source: str = "agent_update",
        reference_ref: str | None = None,
        created_by: str,
        status: ResponsibilityStatus = ResponsibilityStatus.INFERRED,
        confidence: float | None = None,
    ) -> SubjectInteraction:
        src = self.upsert_subject(name=source_subject_name, type=source_subject_type)
        tgt = self.upsert_subject(name=target_subject_name, type=target_subject_type)
        if src.id == tgt.id:
            raise ValueError("A subject cannot interact with itself.")
        clean_proto = protocol.strip() if protocol else None
        now = utc_now()
        tbl = self._t("subject_interactions")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT * FROM {tbl}
                    WHERE source_subject_id = ? AND target_subject_id = ? AND relation = ?
                    """,
                    (src.id, tgt.id, relation.value),
                )
                existing = _fetchone_dict(cur)
                if existing:
                    interaction_id = existing["id"]
                    new_status, new_conf, new_summary = resolve_responsibility_update(
                        existing_status=ResponsibilityStatus(existing["status"]),
                        existing_confidence=float(existing["confidence"]),
                        existing_summary=existing["summary"],
                        incoming_status=status,
                        incoming_summary=summary,
                        incoming_confidence=confidence,
                        evidence_confidence_boost=self.settings.evidence_confidence_boost,
                        max_inferred_confidence=self.settings.max_inferred_confidence,
                    )
                    cur.execute(
                        f"""
                        UPDATE {tbl}
                        SET summary = ?,
                            protocol = COALESCE(?, protocol),
                            status = ?,
                            confidence = ?,
                            source = ?,
                            reference_ref = COALESCE(?, reference_ref),
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            new_summary,
                            clean_proto,
                            new_status.value,
                            new_conf,
                            source.strip() or "agent_update",
                            reference_ref,
                            now,
                            interaction_id,
                        ),
                    )
                else:
                    interaction_id = f"int_{uuid.uuid4().hex[:12]}"
                    init_conf = initial_responsibility_confidence(
                        status=status,
                        confidence=confidence,
                        default_inferred_confidence=self.settings.default_inferred_confidence,
                    )
                    cur.execute(
                        f"""
                        INSERT INTO {tbl} (
                            id, source_subject_id, target_subject_id, relation, protocol,
                            summary, status, confidence, source, reference_ref,
                            created_by, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            interaction_id,
                            src.id,
                            tgt.id,
                            relation.value,
                            clean_proto,
                            summary.strip(),
                            status.value,
                            init_conf,
                            source.strip() or "agent_update",
                            reference_ref,
                            created_by,
                            now,
                            now,
                        ),
                    )
                rec = self._fetch_interaction(cur, interaction_id)
            conn.commit()
            assert rec is not None
            return rec

    def list_interactions(
        self,
        *,
        subject: str | None = None,
        status: ResponsibilityStatus | None = None,
        limit: int = 100,
    ) -> list[SubjectInteraction]:
        clauses: list[str] = []
        params: list[Any] = [int(limit)]
        if subject:
            s_slug = slugify(subject)
            s_name = subject.strip()
            clauses.append(
                "(src.slug = ? OR LOWER(src.name) = LOWER(?) "
                "OR tgt.slug = ? OR LOWER(tgt.name) = LOWER(?))"
            )
            params.extend([s_slug, s_name, s_slug, s_name])
        if status:
            clauses.append("i.status = ?")
            params.append(status.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT TOP (?) i.*,
                           src.slug AS source_subject_slug, src.name AS source_subject_name,
                           tgt.slug AS target_subject_slug, tgt.name AS target_subject_name
                    FROM {self._t('subject_interactions')} i
                    JOIN {self._t('subjects')} src ON src.id = i.source_subject_id
                    JOIN {self._t('subjects')} tgt ON tgt.id = i.target_subject_id
                    {where}
                    ORDER BY i.updated_at DESC
                    """,
                    tuple(params),
                )
                rows = _fetchall_dicts(cur)
            return [row_to_interaction(r) for r in rows]

    def confirm_interaction(
        self,
        *,
        interaction_id: str,
        confirmed_by: str,
        summary: str | None = None,
        protocol: str | None = None,
    ) -> SubjectInteraction | None:
        now = utc_now()
        tbl = self._t("subject_interactions")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {tbl} WHERE id = ?", (interaction_id,))
                existing = _fetchone_dict(cur)
                if not existing:
                    return None
                new_summary = summary.strip() if summary else existing["summary"]
                new_proto = protocol.strip() if protocol else existing["protocol"]
                cur.execute(
                    f"""
                    UPDATE {tbl}
                    SET status = N'verified', confidence = 0.95, summary = ?, protocol = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_summary, new_proto, now, interaction_id),
                )
                rec = self._fetch_interaction(cur, interaction_id)
            conn.commit()
            return rec

    def flag_interaction_stale(
        self,
        *,
        interaction_id: str,
        flagged_by: str,
        reason: str,
    ) -> SubjectInteraction | None:
        now = utc_now()
        tbl = self._t("subject_interactions")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(f"SELECT confidence FROM {tbl} WHERE id = ?", (interaction_id,))
                existing = _fetchone_dict(cur)
                if not existing:
                    return None
                new_conf = min(float(existing["confidence"]), 0.25)
                cur.execute(
                    f"""
                    UPDATE {tbl}
                    SET status = N'stale', confidence = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_conf, now, interaction_id),
                )
                rec = self._fetch_interaction(cur, interaction_id)
            conn.commit()
            return rec

    def get_system_topology(self, subject_name_or_slug: str) -> SystemTopology | None:
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                row = self._find_subject_by_name_or_alias(cur, subject_name_or_slug)
                if not row:
                    return None
                subject = self._row_to_subject(row)
                cur.execute(f"SELECT * FROM {self._t('subjects')}")
                subjects_by_id = {r["id"]: self._row_to_subject(r) for r in _fetchall_dicts(cur)}
                cur.execute(
                    f"""
                    SELECT i.*,
                           src.slug AS source_subject_slug, src.name AS source_subject_name,
                           tgt.slug AS target_subject_slug, tgt.name AS target_subject_name
                    FROM {self._t('subject_interactions')} i
                    JOIN {self._t('subjects')} src ON src.id = i.source_subject_id
                    JOIN {self._t('subjects')} tgt ON tgt.id = i.target_subject_id
                    WHERE (i.source_subject_id = ? OR i.target_subject_id = ?) AND i.status != N'stale'
                    ORDER BY i.confidence DESC, i.updated_at DESC
                    """,
                    (subject.id, subject.id),
                )
                interactions = [row_to_interaction(r) for r in _fetchall_dicts(cur)]
                cur.execute(
                    f"""
                    SELECT r.subject_id, p.handle, r.relation
                    FROM {self._t('responsibilities')} r
                    JOIN {self._t('people')} p ON p.id = r.person_id
                    WHERE r.status != N'stale' AND p.active = 1
                    ORDER BY r.confidence DESC
                    """
                )
                owner_rows = _fetchall_dicts(cur)
        top_owners: dict[str, list[str]] = {}
        for ow in owner_rows:
            bucket = top_owners.setdefault(ow["subject_id"], [])
            label = f"@{ow['handle']} ({ow['relation']})"
            if label not in bucket and len(bucket) < 3:
                bucket.append(label)
        return build_system_topology(subject, interactions, subjects_by_id, top_owners)
