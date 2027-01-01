"""Postgres + pgvector storage backend for multi-instance cloud deployments.

Requires optional dependencies::

    pip install "org-atlas[postgres]"

Uses:
  - PostgreSQL ``tsvector`` + GIN index for keyword full-text search
  - ``pgvector`` ``vector(<dimensions>)`` + cosine distance (``<=>``) for semantic search
  - Standard relational tables for people, subjects, responsibilities, evidence_log, and api_tokens
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import threading
import uuid
from datetime import datetime, timezone
from typing import Any

from org_atlas.config import Settings
from org_atlas.embeddings.base import EmbeddingProvider
from org_atlas.embeddings.local import LocalHashEmbeddingProvider
from org_atlas.models import (
    ApiTokenRecord,
    EvidenceRecord,
    OrgChartNode,
    Person,
    PersonProfile,
    RelationType,
    Responsibility,
    ResponsibilityStatus,
    SearchHit,
    Subject,
    SubjectType,
    utc_now,
)

_SLUG_RE = re.compile(r"[^a-z0-9]+")
_SCHEMA_NAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_AZURE_POSTGRES_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"

_RELATION_WEIGHTS: dict[RelationType, float] = {
    RelationType.OWNS: 1.25,
    RelationType.ESCALATION: 1.18,
    RelationType.MAINTAINS: 1.12,
    RelationType.REVIEWS: 1.0,
    RelationType.KNOWS: 0.92,
}

_STATUS_WEIGHTS: dict[ResponsibilityStatus, float] = {
    ResponsibilityStatus.VERIFIED: 1.2,
    ResponsibilityStatus.INFERRED: 0.95,
    ResponsibilityStatus.STALE: 0.55,
}


def _slugify(value: str) -> str:
    return _SLUG_RE.sub("-", value.strip().lower()).strip("-") or "item"


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _format_vector_literal(vec: list[float]) -> str:
    """Format a float list as a pgvector text literal ``[0.1,0.2,...]``."""
    return "[" + ",".join(f"{float(v):.6f}" for v in vec) + "]"


class PostgresOrgStore:
    """Production OrgStore backed by PostgreSQL + pgvector."""

    def __init__(
        self,
        settings: Settings | None = None,
        dsn: str | None = None,
        embedder: EmbeddingProvider | None = None,
        *,
        conn: Any = None,
        credential: Any = None,
    ) -> None:
        self.settings = settings or Settings()
        self._credential: Any = credential
        self.dsn = dsn or self.settings.postgres_dsn
        schema = self.settings.postgres_schema or "public"
        if not _SCHEMA_NAME_RE.match(schema):
            raise ValueError(f"Invalid Postgres schema name: {schema!r}")
        self.schema = schema
        self.embedder = embedder or LocalHashEmbeddingProvider(self.settings)
        self._lock = threading.RLock()
        self._conn: Any = conn
        self._owns_conn = conn is None
        if not self.dsn and conn is None:
            raise ValueError(
                "PostgresOrgStore requires ORG_ATLAS_POSTGRES_DSN (or an explicit conn)."
            )
        self.initialize()

    def _connect(self) -> Any:
        if self._conn is not None and self._owns_conn and getattr(self._conn, "closed", False):
            # Dropped connection: reconnect (and fetch a fresh Entra token if enabled)
            self._conn = None
        if self._conn is None:
            try:
                import psycopg
                from psycopg.rows import dict_row
            except ImportError as exc:
                raise RuntimeError(
                    'Postgres backend requires optional dependency: pip install "org-atlas[postgres]"'
                ) from exc
            self._conn = psycopg.connect(
                self.dsn, row_factory=dict_row, autocommit=False, **self._connect_kwargs()
            )
            self._owns_conn = True
            if self.schema != "public":
                with self._conn.cursor() as cur:
                    cur.execute(f"SET search_path TO {self.schema}, public")
                self._conn.commit()
        return self._conn

    def _connect_kwargs(self) -> dict[str, Any]:
        """Extra libpq parameters: TLS mode and passwordless Entra ID token auth."""
        kwargs: dict[str, Any] = {}
        sslmode = self.settings.postgres_sslmode
        if self.settings.postgres_use_entra_auth:
            kwargs["password"] = self._entra_token()
            sslmode = sslmode or "require"
        if sslmode:
            kwargs["sslmode"] = sslmode
        return kwargs

    def _entra_token(self) -> str:
        if self._credential is None:
            try:
                from azure.identity import DefaultAzureCredential
            except ImportError as exc:
                raise RuntimeError(
                    "Entra ID Postgres auth requires: pip install \"org-atlas[postgres,azure]\""
                ) from exc
            self._credential = DefaultAzureCredential()
        return self._credential.get_token(_AZURE_POSTGRES_SCOPE).token

    def _exec_ddl(self, conn: Any) -> None:
        dims = max(1, int(self.embedder.dimensions))
        statements = [
            f"CREATE SCHEMA IF NOT EXISTS {self.schema}",
            f"SET search_path TO {self.schema}, public",
            "CREATE EXTENSION IF NOT EXISTS vector",
            """
            CREATE TABLE IF NOT EXISTS people (
                id TEXT PRIMARY KEY,
                handle TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                email TEXT,
                role TEXT,
                team TEXT,
                manager_handle TEXT,
                timezone TEXT,
                async_prefs TEXT,
                active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS subjects (
                id TEXT PRIMARY KEY,
                slug TEXT UNIQUE NOT NULL,
                name TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'domain',
                description TEXT NOT NULL DEFAULT '',
                aliases_json JSONB NOT NULL DEFAULT '[]'::jsonb,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS responsibilities (
                id TEXT PRIMARY KEY,
                person_id TEXT NOT NULL REFERENCES people(id) ON DELETE CASCADE,
                subject_id TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
                relation TEXT NOT NULL DEFAULT 'knows',
                summary TEXT NOT NULL,
                confidence DOUBLE PRECISION NOT NULL DEFAULT 0.55,
                status TEXT NOT NULL DEFAULT 'inferred',
                search_text TEXT NOT NULL DEFAULT '',
                search_tsv tsvector GENERATED ALWAYS AS (to_tsvector('english', search_text)) STORED,
                embedding vector({dims}),
                last_verified_at TIMESTAMPTZ,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE(person_id, subject_id, relation)
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_responsibilities_tsv
                ON responsibilities USING GIN (search_tsv)
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_responsibilities_embedding
                ON responsibilities USING hnsw (embedding vector_cosine_ops)
            """,
            """
            CREATE TABLE IF NOT EXISTS evidence_log (
                id TEXT PRIMARY KEY,
                responsibility_id TEXT NOT NULL REFERENCES responsibilities(id) ON DELETE CASCADE,
                source TEXT NOT NULL DEFAULT 'agent_update',
                summary TEXT NOT NULL,
                reference_ref TEXT,
                created_by TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS api_tokens (
                id TEXT PRIMARY KEY,
                label TEXT NOT NULL,
                handle TEXT NOT NULL,
                roles_json JSONB NOT NULL DEFAULT '["member"]'::jsonb,
                token_prefix TEXT NOT NULL,
                token_hash TEXT UNIQUE NOT NULL,
                revoked BOOLEAN NOT NULL DEFAULT FALSE,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                last_used_at TIMESTAMPTZ
            )
            """,
        ]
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
    def _parse_json_list(val: Any) -> list[str]:
        if isinstance(val, list):
            return [str(x) for x in val]
        if isinstance(val, str):
            return [str(x) for x in json.loads(val or "[]")]
        return []

    @classmethod
    def _row_to_person(cls, row: dict[str, Any]) -> Person:
        return Person(
            id=row["id"],
            handle=row["handle"],
            name=row["name"],
            email=row.get("email"),
            role=row.get("role"),
            team=row.get("team"),
            manager_handle=row.get("manager_handle"),
            timezone=row.get("timezone"),
            async_prefs=row.get("async_prefs"),
            active=bool(row.get("active", True)),
            created_at=_ensure_utc(row.get("created_at")) or utc_now(),
            updated_at=_ensure_utc(row.get("updated_at")) or utc_now(),
        )

    @classmethod
    def _row_to_subject(cls, row: dict[str, Any]) -> Subject:
        return Subject(
            id=row["id"],
            slug=row["slug"],
            name=row["name"],
            type=SubjectType(row["type"]),
            description=row.get("description") or "",
            aliases=cls._parse_json_list(row.get("aliases_json")),
            created_at=_ensure_utc(row.get("created_at")) or utc_now(),
            updated_at=_ensure_utc(row.get("updated_at")) or utc_now(),
        )

    @staticmethod
    def _row_to_evidence(row: dict[str, Any]) -> EvidenceRecord:
        return EvidenceRecord(
            id=row["id"],
            responsibility_id=row["responsibility_id"],
            source=row["source"],
            summary=row["summary"],
            reference_ref=row.get("reference_ref"),
            created_by=row["created_by"],
            created_at=_ensure_utc(row.get("created_at")) or utc_now(),
        )

    @staticmethod
    def _row_to_responsibility(row: dict[str, Any]) -> Responsibility:
        return Responsibility(
            id=row["id"],
            person_id=row["person_id"],
            person_handle=row["person_handle"],
            person_name=row["person_name"],
            subject_id=row["subject_id"],
            subject_slug=row["subject_slug"],
            subject_name=row["subject_name"],
            subject_type=SubjectType(row["subject_type"]),
            relation=RelationType(row["relation"]),
            summary=row["summary"],
            confidence=float(row["confidence"]),
            status=ResponsibilityStatus(row["status"]),
            evidence_count=int(row.get("evidence_count") or 0),
            latest_source=row.get("latest_source"),
            last_verified_at=_ensure_utc(row.get("last_verified_at")),
            created_at=_ensure_utc(row.get("created_at")) or utc_now(),
            updated_at=_ensure_utc(row.get("updated_at")) or utc_now(),
        )

    def _reindex_responsibility(self, cur: Any, responsibility_id: str) -> None:
        cur.execute(
            """
            SELECT r.id, r.relation, r.summary,
                   p.name AS p_name, p.handle AS p_handle, p.role AS p_role, p.team AS p_team,
                   s.name AS s_name, s.slug AS s_slug, s.aliases_json AS s_aliases_json,
                   s.description AS s_description
            FROM responsibilities r
            JOIN people p ON p.id = r.person_id
            JOIN subjects s ON s.id = r.subject_id
            WHERE r.id = %s
            """,
            (responsibility_id,),
        )
        row = cur.fetchone()
        if not row:
            return
        aliases = " ".join(self._parse_json_list(row.get("s_aliases_json")))
        search_text = " ".join(
            part
            for part in [
                row.get("s_name"),
                row.get("s_slug"),
                aliases,
                row.get("s_description"),
                row.get("relation"),
                row.get("summary"),
                row.get("p_name"),
                row.get("p_handle"),
                row.get("p_role"),
                row.get("p_team"),
            ]
            if part
        )
        vec_literal = _format_vector_literal(self.embedder.embed(search_text))
        cur.execute(
            """
            UPDATE responsibilities
            SET search_text = %s, embedding = %s::vector
            WHERE id = %s
            """,
            (search_text, vec_literal, responsibility_id),
        )

    def _fetch_responsibility(self, cur: Any, responsibility_id: str) -> Responsibility | None:
        cur.execute(
            """
            SELECT r.*,
                   p.handle AS person_handle, p.name AS person_name,
                   s.slug AS subject_slug, s.name AS subject_name, s.type AS subject_type,
                   (SELECT COUNT(*) FROM evidence_log e WHERE e.responsibility_id = r.id) AS evidence_count,
                   (SELECT e.source FROM evidence_log e WHERE e.responsibility_id = r.id ORDER BY e.created_at DESC LIMIT 1) AS latest_source
            FROM responsibilities r
            JOIN people p ON p.id = r.person_id
            JOIN subjects s ON s.id = r.subject_id
            WHERE r.id = %s
            """,
            (responsibility_id,),
        )
        row = cur.fetchone()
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
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM people WHERE handle = %s", (normalized_handle,))
                existing = cur.fetchone()
                if existing:
                    person_id = existing["id"]
                    cur.execute(
                        """
                        UPDATE people
                        SET name = %s,
                            email = COALESCE(%s, email),
                            role = COALESCE(%s, role),
                            team = COALESCE(%s, team),
                            manager_handle = COALESCE(%s, manager_handle),
                            timezone = COALESCE(%s, timezone),
                            async_prefs = COALESCE(%s, async_prefs),
                            active = %s,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (
                            name.strip() or existing["name"],
                            email,
                            role,
                            team,
                            normalized_manager,
                            timezone,
                            async_prefs,
                            active,
                            now,
                            person_id,
                        ),
                    )
                else:
                    person_id = f"per_{uuid.uuid4().hex[:12]}"
                    cur.execute(
                        """
                        INSERT INTO people (
                            id, handle, name, email, role, team, manager_handle,
                            timezone, async_prefs, active, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
                            active,
                            now,
                            now,
                        ),
                    )
                cur.execute("SELECT id FROM responsibilities WHERE person_id = %s", (person_id,))
                for r in cur.fetchall():
                    self._reindex_responsibility(cur, r["id"])
                cur.execute("SELECT * FROM people WHERE id = %s", (person_id,))
                row = cur.fetchone()
            conn.commit()
            return self._row_to_person(row)

    def get_person(self, handle_or_id: str) -> Person | None:
        key = handle_or_id.strip().lower().lstrip("@")
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM people WHERE handle = %s OR id = %s",
                    (key, handle_or_id.strip()),
                )
                row = cur.fetchone()
            return self._row_to_person(row) if row else None

    def list_people(self, team: str | None = None) -> list[Person]:
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                if team:
                    cur.execute(
                        "SELECT * FROM people WHERE LOWER(team) = LOWER(%s) AND active = TRUE ORDER BY name",
                        (team.strip(),),
                    )
                else:
                    cur.execute("SELECT * FROM people WHERE active = TRUE ORDER BY name")
                rows = cur.fetchall()
            return [self._row_to_person(r) for r in rows]

    def get_person_profile(self, handle_or_id: str) -> PersonProfile | None:
        person = self.get_person(handle_or_id)
        if not person:
            return None
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                manager = None
                if person.manager_handle:
                    cur.execute(
                        "SELECT * FROM people WHERE handle = %s",
                        (person.manager_handle,),
                    )
                    mrow = cur.fetchone()
                    manager = self._row_to_person(mrow) if mrow else None
                cur.execute(
                    "SELECT * FROM people WHERE manager_handle = %s AND active = TRUE ORDER BY name",
                    (person.handle,),
                )
                direct_reports = [self._row_to_person(r) for r in cur.fetchall()]
                cur.execute(
                    """
                    SELECT e.*
                    FROM evidence_log e
                    JOIN responsibilities r ON r.id = e.responsibility_id
                    WHERE r.person_id = %s
                    ORDER BY e.created_at DESC
                    LIMIT 20
                    """,
                    (person.id,),
                )
                evidence = [self._row_to_evidence(r) for r in cur.fetchall()]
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
        by_handle = {p.handle: p for p in people}
        children: dict[str, list[Person]] = {}
        for p in people:
            if p.manager_handle and p.manager_handle in by_handle:
                children.setdefault(p.manager_handle, []).append(p)

        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT p.handle, s.name, r.relation, r.confidence
                    FROM responsibilities r
                    JOIN people p ON p.id = r.person_id
                    JOIN subjects s ON s.id = r.subject_id
                    WHERE r.status != 'stale'
                    ORDER BY r.confidence DESC
                    """
                )
                subj_rows = cur.fetchall()
        top_subjects: dict[str, list[str]] = {}
        for sr in subj_rows:
            bucket = top_subjects.setdefault(sr["handle"], [])
            label = f"{sr['name']} ({sr['relation']})"
            if label not in bucket and len(bucket) < 5:
                bucket.append(label)

        def build(person: Person, depth: int, seen: set[str]) -> OrgChartNode:
            if depth >= max_depth or person.handle in seen:
                return OrgChartNode(person=person, top_subjects=top_subjects.get(person.handle, []))
            next_seen = seen | {person.handle}
            return OrgChartNode(
                person=person,
                top_subjects=top_subjects.get(person.handle, []),
                reports=[
                    build(c, depth + 1, next_seen)
                    for c in sorted(children.get(person.handle, []), key=lambda x: x.name)
                    if c.handle not in next_seen
                ],
            )

        if root_handle:
            key = root_handle.strip().lower().lstrip("@")
            root = by_handle.get(key) or self.get_person(key)
            return [build(root, 0, set())] if root else []

        roots = [p for p in people if not p.manager_handle or p.manager_handle not in by_handle]
        return [build(r, 0, set()) for r in sorted(roots, key=lambda x: x.name)]

    # ------------------------------------------------------------------
    # Subjects
    # ------------------------------------------------------------------

    def _find_subject_by_name_or_alias(self, cur: Any, name: str) -> dict[str, Any] | None:
        slug = _slugify(name)
        cur.execute("SELECT * FROM subjects WHERE slug = %s", (slug,))
        row = cur.fetchone()
        if row:
            return row
        target = name.strip().lower()
        cur.execute("SELECT * FROM subjects")
        for candidate in cur.fetchall():
            aliases = self._parse_json_list(candidate.get("aliases_json"))
            lower_aliases = {a.lower() for a in aliases}
            slug_aliases = {_slugify(a) for a in aliases}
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
    ) -> Subject:
        now = utc_now()
        clean_name = name.strip()
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                existing = self._find_subject_by_name_or_alias(cur, clean_name)
                if existing:
                    merged_aliases = list(
                        dict.fromkeys(
                            self._parse_json_list(existing.get("aliases_json"))
                            + [a.strip() for a in (aliases or []) if a.strip()]
                        )
                    )
                    subject_id = existing["id"]
                    cur.execute(
                        """
                        UPDATE subjects
                        SET description = CASE WHEN %s != '' THEN %s ELSE description END,
                            type = %s,
                            aliases_json = %s::jsonb,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (
                            description.strip(),
                            description.strip(),
                            type.value,
                            json.dumps(merged_aliases),
                            now,
                            subject_id,
                        ),
                    )
                    cur.execute(
                        "SELECT id FROM responsibilities WHERE subject_id = %s",
                        (subject_id,),
                    )
                    for r in cur.fetchall():
                        self._reindex_responsibility(cur, r["id"])
                else:
                    subject_id = f"sub_{uuid.uuid4().hex[:12]}"
                    cur.execute(
                        """
                        INSERT INTO subjects (
                            id, slug, name, type, description, aliases_json, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s)
                        """,
                        (
                            subject_id,
                            _slugify(clean_name),
                            clean_name,
                            type.value,
                            description.strip(),
                            json.dumps([a.strip() for a in (aliases or []) if a.strip()]),
                            now,
                            now,
                        ),
                    )
                cur.execute("SELECT * FROM subjects WHERE id = %s", (subject_id,))
                row = cur.fetchone()
            conn.commit()
            return self._row_to_subject(row)

    def list_subjects(self) -> list[Subject]:
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM subjects ORDER BY name")
                rows = cur.fetchall()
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
    ) -> tuple[Responsibility, EvidenceRecord]:
        normalized_handle = person_handle.strip().lower().lstrip("@")
        now = utc_now()
        person = self.get_person(normalized_handle) or self.upsert_person(
            handle=normalized_handle,
            name=person_name or normalized_handle.replace(".", " ").replace("-", " ").title(),
        )
        subject = self.upsert_subject(name=subject_name, type=subject_type)

        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM responsibilities
                    WHERE person_id = %s AND subject_id = %s AND relation = %s
                    """,
                    (person.id, subject.id, relation.value),
                )
                existing = cur.fetchone()
                if existing:
                    resp_id = existing["id"]
                    existing_status = ResponsibilityStatus(existing["status"])
                    new_status = existing_status
                    if existing_status == ResponsibilityStatus.STALE and status != ResponsibilityStatus.STALE:
                        new_status = status
                    elif status == ResponsibilityStatus.VERIFIED:
                        new_status = ResponsibilityStatus.VERIFIED
                    current_conf = float(existing["confidence"])
                    if new_status == ResponsibilityStatus.VERIFIED:
                        new_conf = max(current_conf, 0.92 if confidence is None else confidence)
                    else:
                        new_conf = min(
                            self.settings.max_inferred_confidence,
                            max(current_conf + self.settings.evidence_confidence_boost, confidence or 0.0),
                        )
                    # A human-verified summary is only replaced by another verified update
                    new_summary = summary.strip()
                    if existing_status == ResponsibilityStatus.VERIFIED and status != ResponsibilityStatus.VERIFIED:
                        new_summary = existing["summary"]
                    cur.execute(
                        """
                        UPDATE responsibilities
                        SET summary = %s,
                            confidence = %s,
                            status = %s,
                            last_verified_at = CASE WHEN %s = 'verified' THEN %s ELSE last_verified_at END,
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (new_summary, new_conf, new_status.value, new_status.value, now, now, resp_id),
                    )
                else:
                    resp_id = f"res_{uuid.uuid4().hex[:12]}"
                    init_conf = (
                        confidence
                        if confidence is not None
                        else (
                            0.92
                            if status == ResponsibilityStatus.VERIFIED
                            else self.settings.default_inferred_confidence
                        )
                    )
                    cur.execute(
                        """
                        INSERT INTO responsibilities (
                            id, person_id, subject_id, relation, summary, confidence,
                            status, last_verified_at, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
                    """
                    INSERT INTO evidence_log (
                        id, responsibility_id, source, summary, reference_ref, created_by, created_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (ev_id, resp_id, source, summary.strip(), reference_ref, created_by, now),
                )
                self._reindex_responsibility(cur, resp_id)
                resp = self._fetch_responsibility(cur, resp_id)
                cur.execute("SELECT * FROM evidence_log WHERE id = %s", (ev_id,))
                ev_row = cur.fetchone()
            conn.commit()
            assert resp is not None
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
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM responsibilities WHERE id = %s", (responsibility_id,))
                existing = cur.fetchone()
                if not existing:
                    return None
                cur.execute(
                    """
                    UPDATE responsibilities
                    SET status = 'verified',
                        confidence = 0.95,
                        summary = %s,
                        relation = %s,
                        last_verified_at = %s,
                        updated_at = %s
                    WHERE id = %s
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
                    """
                    INSERT INTO evidence_log (
                        id, responsibility_id, source, summary, reference_ref, created_by, created_at
                    )
                    VALUES (%s, %s, 'human_confirm', %s, NULL, %s, %s)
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
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM responsibilities WHERE id = %s", (responsibility_id,))
                existing = cur.fetchone()
                if not existing:
                    return None
                new_conf = min(float(existing["confidence"]), 0.25)
                cur.execute(
                    """
                    UPDATE responsibilities
                    SET status = 'stale', confidence = %s, updated_at = %s
                    WHERE id = %s
                    """,
                    (new_conf, now, responsibility_id),
                )
                cur.execute(
                    """
                    INSERT INTO evidence_log (
                        id, responsibility_id, source, summary, reference_ref, created_by, created_at
                    )
                    VALUES (%s, %s, 'flagged_stale', %s, NULL, %s, %s)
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
                    "SELECT 1 FROM evidence_log WHERE source = %s AND reference_ref = %s LIMIT 1",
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
        params: list[Any] = []
        if status:
            clauses.append("r.status = %s")
            params.append(status.value)
        if person_handle:
            clauses.append("p.handle = %s")
            params.append(person_handle.strip().lower().lstrip("@"))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT r.*,
                           p.handle AS person_handle, p.name AS person_name,
                           s.slug AS subject_slug, s.name AS subject_name, s.type AS subject_type,
                           (SELECT COUNT(*) FROM evidence_log e WHERE e.responsibility_id = r.id) AS evidence_count,
                           (SELECT e.source FROM evidence_log e WHERE e.responsibility_id = r.id ORDER BY e.created_at DESC LIMIT 1) AS latest_source
                    FROM responsibilities r
                    JOIN people p ON p.id = r.person_id
                    JOIN subjects s ON s.id = r.subject_id
                    {where}
                    ORDER BY r.updated_at DESC
                    LIMIT %s
                    """,
                    tuple(params),
                )
                rows = cur.fetchall()
            return [self._row_to_responsibility(r) for r in rows]

    # ------------------------------------------------------------------
    # Hybrid Search (tsvector FTS + pgvector cosine distance)
    # ------------------------------------------------------------------

    def search_owners(
        self,
        query: str,
        *,
        limit: int = 10,
        subject_type: SubjectType | None = None,
        include_stale: bool = True,
    ) -> list[SearchHit]:
        vec_literal = _format_vector_literal(self.embedder.embed(query))
        clauses = ["p.active = TRUE"]
        params: list[Any] = [query, vec_literal]
        if subject_type:
            clauses.append("s.type = %s")
            params.append(subject_type.value)
        if not include_stale:
            clauses.append("r.status != 'stale'")
        where = " AND ".join(clauses)
        params.append(max(limit * 3, 25))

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
                           s.aliases_json AS s_aliases_json, s.created_at AS s_created_at,
                           s.updated_at AS s_updated_at,
                           (SELECT COUNT(*) FROM evidence_log e WHERE e.responsibility_id = r.id) AS evidence_count,
                           (SELECT e.source FROM evidence_log e WHERE e.responsibility_id = r.id ORDER BY e.created_at DESC LIMIT 1) AS latest_source,
                           ts_rank_cd(r.search_tsv, plainto_tsquery('english', %s)) AS kw_rank,
                           GREATEST(0.0, 1.0 - (r.embedding <=> %s::vector)) AS sem_score
                    FROM responsibilities r
                    JOIN people p ON p.id = r.person_id
                    JOIN subjects s ON s.id = r.subject_id
                    WHERE {where}
                    ORDER BY (0.55 * ts_rank_cd(r.search_tsv, plainto_tsquery('english', %s))
                              + 0.45 * GREATEST(0.0, 1.0 - (r.embedding <=> %s::vector))) DESC
                    LIMIT %s
                    """,
                    (*params[:-1], query, vec_literal, params[-1]),
                )
                rows = cur.fetchall()

        now = utc_now()
        stale_days = max(1, self.settings.stale_after_days)
        hits: list[SearchHit] = []
        for row in rows:
            resp = self._row_to_responsibility(row)
            kw_score = min(1.0, float(row.get("kw_rank") or 0.0))
            sem_score = max(0.0, float(row.get("sem_score") or 0.0))
            relevance = 0.55 * kw_score + 0.45 * sem_score
            if query.strip() and relevance < 0.05:
                continue

            anchor = resp.last_verified_at or resp.updated_at
            age_days = max(0.0, (now - anchor).total_seconds() / 86400.0)
            is_stale = resp.status == ResponsibilityStatus.STALE or age_days > stale_days
            freshness = max(0.35, 1.0 - (age_days / (stale_days * 2.5)))
            final_score = (
                (relevance if query.strip() else 1.0)
                * _RELATION_WEIGHTS.get(resp.relation, 1.0)
                * _STATUS_WEIGHTS.get(resp.status, 1.0)
                * (0.5 + 0.5 * resp.confidence)
                * freshness
            )
            hits.append(
                SearchHit(
                    score=round(final_score, 4),
                    keyword_score=round(kw_score, 4),
                    semantic_score=round(sem_score, 4),
                    freshness_factor=round(freshness, 4),
                    is_stale=is_stale,
                    responsibility=resp,
                    person=Person(
                        id=row["p_id"],
                        handle=row["person_handle"],
                        name=row["person_name"],
                        email=row.get("p_email"),
                        role=row.get("p_role"),
                        team=row.get("p_team"),
                        manager_handle=row.get("p_manager_handle"),
                        timezone=row.get("p_timezone"),
                        async_prefs=row.get("p_async_prefs"),
                        active=bool(row.get("p_active", True)),
                        created_at=_ensure_utc(row.get("p_created_at")) or utc_now(),
                        updated_at=_ensure_utc(row.get("p_updated_at")) or utc_now(),
                    ),
                    subject=Subject(
                        id=row["s_id"],
                        slug=row["subject_slug"],
                        name=row["subject_name"],
                        type=SubjectType(row["subject_type"]),
                        description=row.get("s_description") or "",
                        aliases=self._parse_json_list(row.get("s_aliases_json")),
                        created_at=_ensure_utc(row.get("s_created_at")) or utc_now(),
                        updated_at=_ensure_utc(row.get("s_updated_at")) or utc_now(),
                    ),
                    recent_evidence=[],
                )
            )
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
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO api_tokens (
                        id, label, handle, roles_json, token_prefix, token_hash, revoked, created_at
                    )
                    VALUES (%s, %s, %s, %s::jsonb, %s, %s, FALSE, %s)
                    """,
                    (
                        token_id,
                        label.strip(),
                        normalized_handle,
                        json.dumps(role_list),
                        raw_token[:10],
                        _hash_token(raw_token),
                        now,
                    ),
                )
                cur.execute("SELECT * FROM api_tokens WHERE id = %s", (token_id,))
                row = cur.fetchone()
            conn.commit()
        return (
            ApiTokenRecord(
                id=row["id"],
                label=row["label"],
                handle=row["handle"],
                roles=self._parse_json_list(row.get("roles_json")),
                token_prefix=row["token_prefix"],
                revoked=bool(row["revoked"]),
                created_at=_ensure_utc(row.get("created_at")) or utc_now(),
                last_used_at=_ensure_utc(row.get("last_used_at")),
            ),
            raw_token,
        )

    def verify_token(self, raw_token: str) -> ApiTokenRecord | None:
        token_hash = _hash_token(raw_token.strip())
        now = utc_now()
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM api_tokens WHERE token_hash = %s AND revoked = FALSE",
                    (token_hash,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                cur.execute(
                    "UPDATE api_tokens SET last_used_at = %s WHERE id = %s",
                    (now, row["id"]),
                )
            conn.commit()
        return ApiTokenRecord(
            id=row["id"],
            label=row["label"],
            handle=row["handle"],
            roles=self._parse_json_list(row.get("roles_json")),
            token_prefix=row["token_prefix"],
            revoked=bool(row["revoked"]),
            created_at=_ensure_utc(row.get("created_at")) or utc_now(),
            last_used_at=now,
        )

    def list_tokens(self) -> list[ApiTokenRecord]:
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM api_tokens ORDER BY created_at DESC")
                rows = cur.fetchall()
        return [
            ApiTokenRecord(
                id=r["id"],
                label=r["label"],
                handle=r["handle"],
                roles=self._parse_json_list(r.get("roles_json")),
                token_prefix=r["token_prefix"],
                revoked=bool(r["revoked"]),
                created_at=_ensure_utc(r.get("created_at")) or utc_now(),
                last_used_at=_ensure_utc(r.get("last_used_at")),
            )
            for r in rows
        ]

    def revoke_token(self, token_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute("UPDATE api_tokens SET revoked = TRUE WHERE id = %s", (token_id,))
                changed = cur.rowcount > 0
            conn.commit()
            return changed
