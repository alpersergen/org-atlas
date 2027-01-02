"""Postgres + pgvector storage backend for multi-instance cloud deployments.

Requires optional dependencies::

    pip install "org-atlas[postgres]"

Uses:
  - PostgreSQL ``tsvector`` + GIN index for keyword full-text search
  - ``pgvector`` ``vector(<dimensions>)`` + cosine distance (``<=>``) for semantic search
  - Standard relational tables for people, subjects, responsibilities, evidence_log, and api_tokens
"""

from __future__ import annotations

import json
import re
import secrets
import threading
import uuid
from typing import Any, cast

from org_atlas.config import Settings
from org_atlas.embeddings.base import EmbeddingProvider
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
_AZURE_POSTGRES_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"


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
            if not self.dsn:
                raise ValueError("PostgresOrgStore requires ORG_ATLAS_POSTGRES_DSN.")
            # psycopg's connect alias is typed for TupleRow only, rejecting dict_row
            connect = cast(Any, psycopg.connect)
            self._conn = connect(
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
                access_request_url TEXT,
                approval_group TEXT,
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
            """
            CREATE TABLE IF NOT EXISTS decisions (
                id TEXT PRIMARY KEY,
                subject_id TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
                adr_key TEXT NOT NULL,
                title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'proposed',
                context TEXT NOT NULL,
                decision TEXT NOT NULL,
                consequences TEXT NOT NULL DEFAULT '',
                author_handle TEXT,
                source TEXT NOT NULL DEFAULT 'agent_update',
                source_path TEXT,
                source_url TEXT,
                decided_at TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE(subject_id, adr_key)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS subject_interactions (
                id TEXT PRIMARY KEY,
                source_subject_id TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
                target_subject_id TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
                relation TEXT NOT NULL,
                protocol TEXT,
                summary TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'inferred',
                confidence DOUBLE PRECISION NOT NULL DEFAULT 0.55,
                source TEXT NOT NULL DEFAULT 'agent_update',
                reference_ref TEXT,
                created_by TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE(source_subject_id, target_subject_id, relation)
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
        return parse_json_list(val)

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
            """
            SELECT r.id, r.relation, r.summary,
                   p.name AS p_name, p.handle AS p_handle, p.role AS p_role, p.team AS p_team,
                   s.name AS s_name, s.slug AS s_slug, s.aliases_json AS s_aliases_json,
                   s.description AS s_description, s.approval_group AS s_approval_group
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
        if self.settings.search_provider == "store":
            vec_literal = _format_vector_literal(self.embedder.embed(search_text))
            cur.execute(
                """
                UPDATE responsibilities
                SET search_text = %s, embedding = %s::vector
                WHERE id = %s
                """,
                (search_text, vec_literal, responsibility_id),
            )
        else:
            cur.execute(
                """
                UPDATE responsibilities
                SET search_text = %s, embedding = NULL
                WHERE id = %s
                """,
                (search_text, responsibility_id),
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
        cur.execute("SELECT * FROM subjects WHERE slug = %s", (slug,))
        row = cur.fetchone()
        if row:
            return row
        target = name.strip().lower()
        cur.execute("SELECT * FROM subjects")
        for candidate in cur.fetchall():
            aliases = self._parse_json_list(candidate.get("aliases_json"))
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
        clean_url = access_request_url.strip() if access_request_url else None
        clean_group = approval_group.strip() if approval_group else None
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
                            access_request_url = COALESCE(%s, access_request_url),
                            approval_group = COALESCE(%s, approval_group),
                            updated_at = %s
                        WHERE id = %s
                        """,
                        (
                            description.strip(),
                            description.strip(),
                            type.value,
                            json.dumps(merged_aliases),
                            clean_url,
                            clean_group,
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
                            id, slug, name, type, description, aliases_json,
                            access_request_url, approval_group, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s)
                        """,
                        (
                            subject_id,
                            slugify(clean_name),
                            clean_name,
                            type.value,
                            description.strip(),
                            json.dumps([a.strip() for a in (aliases or []) if a.strip()]),
                            clean_url,
                            clean_group,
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
                    init_conf = initial_responsibility_confidence(
                        status=status,
                        confidence=confidence,
                        default_inferred_confidence=self.settings.default_inferred_confidence,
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
        relation: RelationType | None = None,
        include_stale: bool = True,
    ) -> list[SearchHit]:
        vec_literal = _format_vector_literal(self.embedder.embed(query))
        clauses = ["p.active = TRUE"]
        params: list[Any] = [query, vec_literal]
        if subject_type:
            clauses.append("s.type = %s")
            params.append(subject_type.value)
        if relation:
            clauses.append("r.relation = %s")
            params.append(relation.value)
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
                           s.aliases_json AS s_aliases_json,
                           s.access_request_url AS s_access_request_url,
                           s.approval_group AS s_approval_group,
                           s.created_at AS s_created_at, s.updated_at AS s_updated_at,
                           (SELECT COUNT(*) FROM evidence_log e WHERE e.responsibility_id = r.id) AS evidence_count,
                           (SELECT e.source FROM evidence_log e WHERE e.responsibility_id = r.id ORDER BY e.created_at DESC LIMIT 1) AS latest_source,
                           ts_rank_cd(r.search_tsv, plainto_tsquery('english', %s)) AS kw_rank,
                           COALESCE(GREATEST(0.0, 1.0 - (r.embedding <=> %s::vector)), 0.0) AS sem_score
                    FROM responsibilities r
                    JOIN people p ON p.id = r.person_id
                    JOIN subjects s ON s.id = r.subject_id
                    WHERE {where}
                    ORDER BY (0.55 * ts_rank_cd(r.search_tsv, plainto_tsquery('english', %s))
                              + 0.45 * COALESCE(GREATEST(0.0, 1.0 - (r.embedding <=> %s::vector)), 0.0)) DESC
                    LIMIT %s
                    """,
                    (*params[:-1], query, vec_literal, params[-1]),
                )
                rows = cur.fetchall()

        now = utc_now()
        hits: list[SearchHit] = []
        for row in rows:
            resp = self._row_to_responsibility(row)
            hit = score_search_hit(
                row=row,
                resp=resp,
                query=query,
                keyword_score=min(1.0, float(row.get("kw_rank") or 0.0)),
                semantic_score=max(0.0, float(row.get("sem_score") or 0.0)),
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
                        hash_token(raw_token),
                        now,
                    ),
                )
                cur.execute("SELECT * FROM api_tokens WHERE id = %s", (token_id,))
                row = cur.fetchone()
            conn.commit()
        return row_to_token(row), raw_token

    def verify_token(self, raw_token: str) -> ApiTokenRecord | None:
        token_hash = hash_token(raw_token.strip())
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
        return row_to_token(row, last_used_at=now)

    def list_tokens(self) -> list[ApiTokenRecord]:
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute("SELECT * FROM api_tokens ORDER BY created_at DESC")
                rows = cur.fetchall()
        return [row_to_token(r) for r in rows]

    def revoke_token(self, token_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute("UPDATE api_tokens SET revoked = TRUE WHERE id = %s", (token_id,))
                changed = cur.rowcount > 0
            conn.commit()
            return changed

    # ------------------------------------------------------------------
    # Architectural Decision Records (ADRs)
    # ------------------------------------------------------------------

    def _fetch_decision(self, cur: Any, decision_id: str) -> DecisionRecord | None:
        cur.execute(
            """
            SELECT d.*, s.slug AS subject_slug, s.name AS subject_name
            FROM decisions d
            JOIN subjects s ON s.id = d.subject_id
            WHERE d.id = %s
            """,
            (decision_id,),
        )
        row = cur.fetchone()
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
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM decisions WHERE subject_id = %s AND adr_key = %s",
                    (subject.id, key),
                )
                existing = cur.fetchone()
                if existing:
                    decision_id = existing["id"]
                    cur.execute(
                        """
                        UPDATE decisions
                        SET title = %s,
                            status = %s,
                            context = %s,
                            decision = %s,
                            consequences = %s,
                            author_handle = COALESCE(%s, author_handle),
                            source = %s,
                            source_path = COALESCE(%s, source_path),
                            source_url = COALESCE(%s, source_url),
                            decided_at = COALESCE(%s, decided_at),
                            updated_at = %s
                        WHERE id = %s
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
                        """
                        INSERT INTO decisions (
                            id, subject_id, adr_key, title, status, context, decision,
                            consequences, author_handle, source, source_path, source_url,
                            decided_at, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
        params: list[Any] = []
        if subject:
            clauses.append("(s.slug = %s OR LOWER(s.name) = LOWER(%s))")
            params.extend([slugify(subject), subject.strip()])
        if status:
            clauses.append("d.status = %s")
            params.append(status.value)
        if query and query.strip():
            like = f"%{query.strip().lower()}%"
            clauses.append(
                "(LOWER(d.title) LIKE %s OR LOWER(d.context) LIKE %s OR LOWER(d.decision) LIKE %s "
                "OR LOWER(d.consequences) LIKE %s OR LOWER(d.adr_key) LIKE %s OR LOWER(s.name) LIKE %s)"
            )
            params.extend([like, like, like, like, like, like])
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT d.*, s.slug AS subject_slug, s.name AS subject_name
                    FROM decisions d
                    JOIN subjects s ON s.id = d.subject_id
                    {where}
                    ORDER BY d.updated_at DESC
                    LIMIT %s
                    """,
                    tuple(params),
                )
                rows = cur.fetchall()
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
                    "UPDATE decisions SET status = %s, updated_at = %s WHERE id = %s",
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
            """
            SELECT i.*,
                   src.slug AS source_subject_slug, src.name AS source_subject_name,
                   tgt.slug AS target_subject_slug, tgt.name AS target_subject_name
            FROM subject_interactions i
            JOIN subjects src ON src.id = i.source_subject_id
            JOIN subjects tgt ON tgt.id = i.target_subject_id
            WHERE i.id = %s
            """,
            (interaction_id,),
        )
        row = cur.fetchone()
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
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT * FROM subject_interactions
                    WHERE source_subject_id = %s AND target_subject_id = %s AND relation = %s
                    """,
                    (src.id, tgt.id, relation.value),
                )
                existing = cur.fetchone()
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
                        """
                        UPDATE subject_interactions
                        SET summary = %s,
                            protocol = COALESCE(%s, protocol),
                            status = %s,
                            confidence = %s,
                            source = %s,
                            reference_ref = COALESCE(%s, reference_ref),
                            updated_at = %s
                        WHERE id = %s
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
                        """
                        INSERT INTO subject_interactions (
                            id, source_subject_id, target_subject_id, relation, protocol,
                            summary, status, confidence, source, reference_ref,
                            created_by, created_at, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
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
        params: list[Any] = []
        if subject:
            s_slug = slugify(subject)
            s_name = subject.strip()
            clauses.append(
                "(src.slug = %s OR LOWER(src.name) = LOWER(%s) "
                "OR tgt.slug = %s OR LOWER(tgt.name) = LOWER(%s))"
            )
            params.extend([s_slug, s_name, s_slug, s_name])
        if status:
            clauses.append("i.status = %s")
            params.append(status.value)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT i.*,
                           src.slug AS source_subject_slug, src.name AS source_subject_name,
                           tgt.slug AS target_subject_slug, tgt.name AS target_subject_name
                    FROM subject_interactions i
                    JOIN subjects src ON src.id = i.source_subject_id
                    JOIN subjects tgt ON tgt.id = i.target_subject_id
                    {where}
                    ORDER BY i.updated_at DESC
                    LIMIT %s
                    """,
                    tuple(params),
                )
                rows = cur.fetchall()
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
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT * FROM subject_interactions WHERE id = %s", (interaction_id,)
                )
                existing = cur.fetchone()
                if not existing:
                    return None
                new_summary = summary.strip() if summary else existing["summary"]
                new_proto = protocol.strip() if protocol else existing["protocol"]
                cur.execute(
                    """
                    UPDATE subject_interactions
                    SET status = 'verified', confidence = 0.95, summary = %s, protocol = %s, updated_at = %s
                    WHERE id = %s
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
        with self._lock:
            conn = self._connect()
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT confidence FROM subject_interactions WHERE id = %s", (interaction_id,)
                )
                existing = cur.fetchone()
                if not existing:
                    return None
                new_conf = min(float(existing["confidence"]), 0.25)
                cur.execute(
                    """
                    UPDATE subject_interactions
                    SET status = 'stale', confidence = %s, updated_at = %s
                    WHERE id = %s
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
                cur.execute("SELECT * FROM subjects")
                subjects_by_id = {r["id"]: self._row_to_subject(r) for r in cur.fetchall()}
                cur.execute(
                    """
                    SELECT i.*,
                           src.slug AS source_subject_slug, src.name AS source_subject_name,
                           tgt.slug AS target_subject_slug, tgt.name AS target_subject_name
                    FROM subject_interactions i
                    JOIN subjects src ON src.id = i.source_subject_id
                    JOIN subjects tgt ON tgt.id = i.target_subject_id
                    WHERE (i.source_subject_id = %s OR i.target_subject_id = %s) AND i.status != 'stale'
                    ORDER BY i.confidence DESC, i.updated_at DESC
                    """,
                    (subject.id, subject.id),
                )
                interactions = [row_to_interaction(r) for r in cur.fetchall()]
                cur.execute(
                    """
                    SELECT r.subject_id, p.handle, r.relation
                    FROM responsibilities r
                    JOIN people p ON p.id = r.person_id
                    WHERE r.status != 'stale' AND p.active = TRUE
                    ORDER BY r.confidence DESC
                    """
                )
                owner_rows = cur.fetchall()
        top_owners: dict[str, list[str]] = {}
        for ow in owner_rows:
            bucket = top_owners.setdefault(ow["subject_id"], [])
            label = f"@{ow['handle']} ({ow['relation']})"
            if label not in bucket and len(bucket) < 3:
                bucket.append(label)
        return build_system_topology(subject, interactions, subjects_by_id, top_owners)
