"""SQLite storage backend with FTS5 + vector hybrid search."""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
import uuid
from datetime import datetime
from pathlib import Path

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

_FTS_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _build_fts_query(query: str) -> str:
    """Build a safe OR-based prefix query for SQLite FTS5."""
    tokens = _FTS_TOKEN_RE.findall(query.lower())
    if not tokens:
        return ""
    return " OR ".join(f"{t}*" for t in tokens[:12])


class SQLiteOrgStore:
    """Zero-setup local SQLite store combining structured graph, FTS5, and embeddings."""

    def __init__(
        self,
        settings: Settings | None = None,
        db_path: Path | str | None = None,
        embedder: EmbeddingProvider | None = None,
    ) -> None:
        self.settings = settings or Settings()
        raw_path = db_path if db_path is not None else self.settings.sqlite_path
        self.db_path = Path(raw_path)
        self.embedder = embedder or LocalHashEmbeddingProvider(self.settings)
        self._lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self.initialize()

    def _connect(self) -> sqlite3.Connection:
        if self._conn is None:
            if str(self.db_path) != ":memory:":
                self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA journal_mode = WAL;")
            self._conn = conn
        return self._conn

    def initialize(self) -> None:
        with self._lock:
            conn = self._connect()
            conn.executescript(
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
                    active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS subjects (
                    id TEXT PRIMARY KEY,
                    slug TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL,
                    type TEXT NOT NULL DEFAULT 'domain',
                    description TEXT NOT NULL DEFAULT '',
                    aliases_json TEXT NOT NULL DEFAULT '[]',
                    access_request_url TEXT,
                    approval_group TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS responsibilities (
                    id TEXT PRIMARY KEY,
                    person_id TEXT NOT NULL REFERENCES people(id) ON DELETE CASCADE,
                    subject_id TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
                    relation TEXT NOT NULL DEFAULT 'knows',
                    summary TEXT NOT NULL,
                    confidence REAL NOT NULL DEFAULT 0.55,
                    status TEXT NOT NULL DEFAULT 'inferred',
                    embedding BLOB,
                    last_verified_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(person_id, subject_id, relation)
                );

                CREATE TABLE IF NOT EXISTS evidence_log (
                    id TEXT PRIMARY KEY,
                    responsibility_id TEXT NOT NULL
                        REFERENCES responsibilities(id) ON DELETE CASCADE,
                    source TEXT NOT NULL DEFAULT 'agent_update',
                    summary TEXT NOT NULL,
                    reference_ref TEXT,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS api_tokens (
                    id TEXT PRIMARY KEY,
                    label TEXT NOT NULL,
                    handle TEXT NOT NULL,
                    roles_json TEXT NOT NULL DEFAULT '["member"]',
                    token_prefix TEXT NOT NULL,
                    token_hash TEXT UNIQUE NOT NULL,
                    revoked INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT
                );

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
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(subject_id, adr_key)
                );

                CREATE TABLE IF NOT EXISTS subject_interactions (
                    id TEXT PRIMARY KEY,
                    source_subject_id TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
                    target_subject_id TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
                    relation TEXT NOT NULL,
                    protocol TEXT,
                    summary TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'inferred',
                    confidence REAL NOT NULL DEFAULT 0.55,
                    source TEXT NOT NULL DEFAULT 'agent_update',
                    reference_ref TEXT,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    UNIQUE(source_subject_id, target_subject_id, relation)
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS responsibilities_fts USING fts5(
                    responsibility_id UNINDEXED,
                    person_text,
                    subject_text,
                    relation,
                    summary
                );
                """
            )
            conn.commit()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    # ------------------------------------------------------------------
    # Internal row mappers & index helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _row_to_person(row: sqlite3.Row) -> Person:
        return row_to_person(row)

    @staticmethod
    def _row_to_subject(row: sqlite3.Row) -> Subject:
        return row_to_subject(row)

    @staticmethod
    def _row_to_evidence(row: sqlite3.Row) -> EvidenceRecord:
        return row_to_evidence(row)

    @staticmethod
    def _row_to_responsibility(row: sqlite3.Row) -> Responsibility:
        return row_to_responsibility(row)

    def _reindex_responsibility(self, conn: sqlite3.Connection, responsibility_id: str) -> None:
        row = conn.execute(
            """
            SELECT r.id, r.relation, r.summary,
                   p.id AS p_id, p.handle AS p_handle, p.name AS p_name, p.email AS p_email,
                   p.role AS p_role, p.team AS p_team, p.manager_handle AS p_manager_handle,
                   p.timezone AS p_timezone, p.async_prefs AS p_async_prefs, p.active AS p_active,
                   p.created_at AS p_created_at, p.updated_at AS p_updated_at,
                   s.id AS s_id, s.slug AS s_slug, s.name AS s_name, s.type AS s_type,
                   s.description AS s_description, s.aliases_json AS s_aliases_json,
                   s.approval_group AS s_approval_group,
                   s.created_at AS s_created_at, s.updated_at AS s_updated_at
            FROM responsibilities r
            JOIN people p ON p.id = r.person_id
            JOIN subjects s ON s.id = r.subject_id
            WHERE r.id = ?
            """,
            (responsibility_id,),
        ).fetchone()
        if not row:
            return

        aliases = json.loads(row["s_aliases_json"] or "[]")
        person_text = " ".join(
            x for x in [row["p_name"], row["p_handle"], row["p_role"], row["p_team"]] if x
        )
        subject_text = " ".join(
            x
            for x in [
                row["s_name"],
                row["s_slug"],
                " ".join(aliases),
                row["s_description"],
                row["s_approval_group"],
            ]
            if x
        )
        full_text = f"{subject_text} {row['relation']} {row['summary']} {person_text}"
        blob = (
            pack_vector(self.embedder.embed(full_text))
            if self.settings.search_provider == "store"
            else None
        )

        conn.execute(
            "UPDATE responsibilities SET embedding = ? WHERE id = ?",
            (blob, responsibility_id),
        )
        conn.execute(
            "DELETE FROM responsibilities_fts WHERE responsibility_id = ?",
            (responsibility_id,),
        )
        conn.execute(
            """
            INSERT INTO responsibilities_fts (responsibility_id, person_text, subject_text, relation, summary)
            VALUES (?, ?, ?, ?, ?)
            """,
            (responsibility_id, person_text, subject_text, row["relation"], row["summary"]),
        )

    def _fetch_responsibility(self, conn: sqlite3.Connection, responsibility_id: str) -> Responsibility | None:
        row = conn.execute(
            """
            SELECT r.*,
                   p.handle AS person_handle,
                   p.name AS person_name,
                   s.slug AS subject_slug,
                   s.name AS subject_name,
                   s.type AS subject_type,
                   (SELECT COUNT(*) FROM evidence_log e WHERE e.responsibility_id = r.id) AS evidence_count,
                   (SELECT e.source FROM evidence_log e WHERE e.responsibility_id = r.id ORDER BY e.created_at DESC LIMIT 1) AS latest_source
            FROM responsibilities r
            JOIN people p ON p.id = r.person_id
            JOIN subjects s ON s.id = r.subject_id
            WHERE r.id = ?
            """,
            (responsibility_id,),
        ).fetchone()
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
        now = _iso(utc_now())
        with self._lock:
            conn = self._connect()
            existing = conn.execute(
                "SELECT * FROM people WHERE handle = ?", (normalized_handle,)
            ).fetchone()
            if existing:
                conn.execute(
                    """
                    UPDATE people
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
                        existing["id"],
                    ),
                )
                person_id = existing["id"]
            else:
                person_id = f"per_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO people (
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

            # Reindex responsibilities referencing this person so FTS stays fresh
            resp_ids = conn.execute(
                "SELECT id FROM responsibilities WHERE person_id = ?", (person_id,)
            ).fetchall()
            for r in resp_ids:
                self._reindex_responsibility(conn, r["id"])

            conn.commit()
            row = conn.execute("SELECT * FROM people WHERE id = ?", (person_id,)).fetchone()
            return self._row_to_person(row)

    def get_person(self, handle_or_id: str) -> Person | None:
        key = handle_or_id.strip().lower().lstrip("@")
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM people WHERE handle = ? OR id = ?",
                (key, handle_or_id.strip()),
            ).fetchone()
            return self._row_to_person(row) if row else None

    def list_people(self, team: str | None = None) -> list[Person]:
        with self._lock:
            conn = self._connect()
            if team:
                rows = conn.execute(
                    "SELECT * FROM people WHERE LOWER(team) = LOWER(?) AND active = 1 ORDER BY name",
                    (team.strip(),),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM people WHERE active = 1 ORDER BY name"
                ).fetchall()
            return [self._row_to_person(r) for r in rows]

    def get_person_profile(self, handle_or_id: str) -> PersonProfile | None:
        person = self.get_person(handle_or_id)
        if not person:
            return None
        with self._lock:
            conn = self._connect()
            manager = None
            if person.manager_handle:
                mrow = conn.execute(
                    "SELECT * FROM people WHERE handle = ?", (person.manager_handle,)
                ).fetchone()
                manager = self._row_to_person(mrow) if mrow else None

            report_rows = conn.execute(
                "SELECT * FROM people WHERE manager_handle = ? AND active = 1 ORDER BY name",
                (person.handle,),
            ).fetchall()
            direct_reports = [self._row_to_person(r) for r in report_rows]

            responsibilities = self.list_responsibilities(person_handle=person.handle, limit=100)
            ev_rows = conn.execute(
                """
                SELECT e.*
                FROM evidence_log e
                JOIN responsibilities r ON r.id = e.responsibility_id
                WHERE r.person_id = ?
                ORDER BY e.created_at DESC
                LIMIT 20
                """,
                (person.id,),
            ).fetchall()
            return PersonProfile(
                person=person,
                manager=manager,
                direct_reports=direct_reports,
                responsibilities=responsibilities,
                recent_evidence=[self._row_to_evidence(r) for r in ev_rows],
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

        # Preload top subjects per person
        with self._lock:
            conn = self._connect()
            subj_rows = conn.execute(
                """
                SELECT p.handle, s.name, r.relation, r.confidence
                FROM responsibilities r
                JOIN people p ON p.id = r.person_id
                JOIN subjects s ON s.id = r.subject_id
                WHERE r.status != 'stale'
                ORDER BY r.confidence DESC
                """
            ).fetchall()
        top_subjects: dict[str, list[str]] = {}
        for sr in subj_rows:
            bucket = top_subjects.setdefault(sr["handle"], [])
            label = f"{sr['name']} ({sr['relation']})"
            if label not in bucket and len(bucket) < 5:
                bucket.append(label)

        by_handle = {p.handle: p for p in people}
        if root_handle:
            key = root_handle.strip().lower().lstrip("@")
            root = by_handle.get(key) or self.get_person(key)
            if not root:
                return []
            if root.handle not in by_handle:
                # Include all active people so traversal can resolve reports below root
                return build_org_chart_nodes(
                    self.list_people(), top_subjects, root_handle=root.handle, max_depth=max_depth
                )
            return build_org_chart_nodes(
                people, top_subjects, root_handle=root_handle, max_depth=max_depth, fallback_root=root
            )

        return build_org_chart_nodes(people, top_subjects, max_depth=max_depth)

    # ------------------------------------------------------------------
    # Subjects
    # ------------------------------------------------------------------

    def _find_subject_by_name_or_alias(self, conn: sqlite3.Connection, name: str) -> sqlite3.Row | None:
        slug = slugify(name)
        row = conn.execute("SELECT * FROM subjects WHERE slug = ?", (slug,)).fetchone()
        if row:
            return row
        # Check aliases case-insensitively
        target = name.strip().lower()
        for candidate in conn.execute("SELECT * FROM subjects").fetchall():
            aliases = [a.lower() for a in json.loads(candidate["aliases_json"] or "[]")]
            if target == candidate["name"].lower() or target in aliases or slug in {slugify(a) for a in aliases}:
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
        now = _iso(utc_now())
        clean_name = name.strip()
        clean_url = access_request_url.strip() if access_request_url else None
        clean_group = approval_group.strip() if approval_group else None
        with self._lock:
            conn = self._connect()
            existing = self._find_subject_by_name_or_alias(conn, clean_name)
            if existing:
                merged_aliases = list(
                    dict.fromkeys(
                        json.loads(existing["aliases_json"] or "[]")
                        + [a.strip() for a in (aliases or []) if a.strip()]
                    )
                )
                conn.execute(
                    """
                    UPDATE subjects
                    SET description = CASE WHEN ? != '' THEN ? ELSE description END,
                        type = ?,
                        aliases_json = ?,
                        access_request_url = COALESCE(?, access_request_url),
                        approval_group = COALESCE(?, approval_group),
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        description.strip(),
                        description.strip(),
                        type.value,
                        json.dumps(merged_aliases),
                        clean_url,
                        clean_group,
                        now,
                        existing["id"],
                    ),
                )
                subject_id = existing["id"]
                resp_ids = conn.execute(
                    "SELECT id FROM responsibilities WHERE subject_id = ?", (subject_id,)
                ).fetchall()
                for r in resp_ids:
                    self._reindex_responsibility(conn, r["id"])
            else:
                subject_id = f"sub_{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO subjects (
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
                        description.strip(),
                        json.dumps([a.strip() for a in (aliases or []) if a.strip()]),
                        clean_url,
                        clean_group,
                        now,
                        now,
                    ),
                )
            conn.commit()
            row = conn.execute("SELECT * FROM subjects WHERE id = ?", (subject_id,)).fetchone()
            return self._row_to_subject(row)

    def list_subjects(self) -> list[Subject]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute("SELECT * FROM subjects ORDER BY name").fetchall()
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
        now_dt = utc_now()
        now = _iso(now_dt)

        person = self.get_person(normalized_handle)
        if not person:
            person = self.upsert_person(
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
            existing = conn.execute(
                """
                SELECT * FROM responsibilities
                WHERE person_id = ? AND subject_id = ? AND relation = ?
                """,
                (person.id, subject.id, relation.value),
            ).fetchone()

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

                conn.execute(
                    """
                    UPDATE responsibilities
                    SET summary = ?,
                        confidence = ?,
                        status = ?,
                        last_verified_at = CASE WHEN ? = 'verified' THEN ? ELSE last_verified_at END,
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
                conn.execute(
                    """
                    INSERT INTO responsibilities (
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
            conn.execute(
                """
                INSERT INTO evidence_log (
                    id, responsibility_id, source, summary, reference_ref, created_by, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (ev_id, resp_id, source, summary.strip(), reference_ref, created_by, now),
            )
            self._reindex_responsibility(conn, resp_id)
            conn.commit()

            resp = self._fetch_responsibility(conn, resp_id)
            ev_row = conn.execute("SELECT * FROM evidence_log WHERE id = ?", (ev_id,)).fetchone()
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
        now = _iso(utc_now())
        with self._lock:
            conn = self._connect()
            existing = conn.execute(
                "SELECT * FROM responsibilities WHERE id = ?", (responsibility_id,)
            ).fetchone()
            if not existing:
                return None

            new_summary = summary.strip() if summary else existing["summary"]
            new_relation = relation.value if relation else existing["relation"]
            conn.execute(
                """
                UPDATE responsibilities
                SET status = 'verified',
                    confidence = 0.95,
                    summary = ?,
                    relation = ?,
                    last_verified_at = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (new_summary, new_relation, now, now, responsibility_id),
            )
            conn.execute(
                """
                INSERT INTO evidence_log (
                    id, responsibility_id, source, summary, reference_ref, created_by, created_at
                )
                VALUES (?, ?, 'human_confirm', ?, NULL, ?, ?)
                """,
                (
                    f"ev_{uuid.uuid4().hex[:12]}",
                    responsibility_id,
                    f"Verified by @{confirmed_by}",
                    confirmed_by,
                    now,
                ),
            )
            self._reindex_responsibility(conn, responsibility_id)
            conn.commit()
            return self._fetch_responsibility(conn, responsibility_id)

    def flag_stale(
        self,
        *,
        responsibility_id: str,
        flagged_by: str,
        reason: str,
    ) -> Responsibility | None:
        now = _iso(utc_now())
        with self._lock:
            conn = self._connect()
            existing = conn.execute(
                "SELECT * FROM responsibilities WHERE id = ?", (responsibility_id,)
            ).fetchone()
            if not existing:
                return None

            new_conf = min(float(existing["confidence"]), 0.25)
            conn.execute(
                """
                UPDATE responsibilities
                SET status = 'stale', confidence = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_conf, now, responsibility_id),
            )
            conn.execute(
                """
                INSERT INTO evidence_log (
                    id, responsibility_id, source, summary, reference_ref, created_by, created_at
                )
                VALUES (?, ?, 'flagged_stale', ?, NULL, ?, ?)
                """,
                (
                    f"ev_{uuid.uuid4().hex[:12]}",
                    responsibility_id,
                    f"Flagged stale: {reason.strip()}",
                    flagged_by,
                    now,
                ),
            )
            conn.commit()
            return self._fetch_responsibility(conn, responsibility_id)

    def has_evidence(self, *, source: str, reference_ref: str) -> bool:
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT 1 FROM evidence_log WHERE source = ? AND reference_ref = ? LIMIT 1",
                (source, reference_ref),
            ).fetchone()
            return row is not None

    def list_responsibilities(
        self,
        *,
        status: ResponsibilityStatus | None = None,
        person_handle: str | None = None,
        limit: int = 50,
    ) -> list[Responsibility]:
        clauses: list[str] = []
        params: list[object] = []
        if status:
            clauses.append("r.status = ?")
            params.append(status.value)
        if person_handle:
            clauses.append("p.handle = ?")
            params.append(person_handle.strip().lower().lstrip("@"))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                f"""
                SELECT r.*,
                       p.handle AS person_handle,
                       p.name AS person_name,
                       s.slug AS subject_slug,
                       s.name AS subject_name,
                       s.type AS subject_type,
                       (SELECT COUNT(*) FROM evidence_log e WHERE e.responsibility_id = r.id) AS evidence_count,
                       (SELECT e.source FROM evidence_log e WHERE e.responsibility_id = r.id ORDER BY e.created_at DESC LIMIT 1) AS latest_source
                FROM responsibilities r
                JOIN people p ON p.id = r.person_id
                JOIN subjects s ON s.id = r.subject_id
                {where}
                ORDER BY r.updated_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [self._row_to_responsibility(r) for r in rows]

    # ------------------------------------------------------------------
    # Hybrid Search (FTS5 + Vector Cosine + Graph Authority + Freshness)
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
        fts_query = _build_fts_query(query)
        now = utc_now()

        with self._lock:
            conn = self._connect()

            fts_scores: dict[str, float] = {}
            if fts_query:
                try:
                    fts_rows = conn.execute(
                        """
                        SELECT responsibility_id, bm25(responsibilities_fts) AS rank
                        FROM responsibilities_fts
                        WHERE responsibilities_fts MATCH ?
                        ORDER BY rank
                        LIMIT 50
                        """,
                        (fts_query,),
                    ).fetchall()
                    for fr in fts_rows:
                        # SQLite bm25() is negative where lower is better
                        raw_rank = abs(float(fr["rank"]))
                        fts_scores[fr["responsibility_id"]] = 1.0 / (1.0 + raw_rank * 0.25)
                except sqlite3.OperationalError:
                    fts_scores = {}

            clauses: list[str] = ["p.active = 1"]
            params: list[object] = []
            if subject_type:
                clauses.append("s.type = ?")
                params.append(subject_type.value)
            if relation:
                clauses.append("r.relation = ?")
                params.append(relation.value)
            if not include_stale:
                clauses.append("r.status != 'stale'")
            where = "WHERE " + " AND ".join(clauses)

            rows = conn.execute(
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
                       (SELECT e.source FROM evidence_log e WHERE e.responsibility_id = r.id ORDER BY e.created_at DESC LIMIT 1) AS latest_source
                FROM responsibilities r
                JOIN people p ON p.id = r.person_id
                JOIN subjects s ON s.id = r.subject_id
                {where}
                """,
                tuple(params),
            ).fetchall()

            hits: list[SearchHit] = []
            for row in rows:
                resp = self._row_to_responsibility(row)
                kw_score = fts_scores.get(resp.id, 0.0)
                emb = unpack_vector(row["embedding"])
                sem_score = max(0.0, cosine_similarity(query_vec, emb)) if emb else 0.0

                hit = score_search_hit(
                    row=row,
                    resp=resp,
                    query=query,
                    keyword_score=kw_score,
                    semantic_score=sem_score,
                    stale_after_days=self.settings.stale_after_days,
                    now=now,
                )
                if hit is None:
                    continue
                ev_rows = conn.execute(
                    """
                    SELECT * FROM evidence_log
                    WHERE responsibility_id = ?
                    ORDER BY created_at DESC
                    LIMIT 3
                    """,
                    (resp.id,),
                ).fetchall()
                hit.recent_evidence = [self._row_to_evidence(e) for e in ev_rows]
                hits.append(hit)

        hits.sort(key=lambda h: h.score, reverse=True)
        return hits[:limit]

    # ------------------------------------------------------------------
    # Local API Tokens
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
        token_hash = hash_token(raw_token)
        token_prefix = raw_token[:10]
        role_list = roles or ["member"]
        now = _iso(utc_now())

        with self._lock:
            conn = self._connect()
            conn.execute(
                """
                INSERT INTO api_tokens (
                    id, label, handle, roles_json, token_prefix, token_hash, revoked, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (token_id, label.strip(), normalized_handle, json.dumps(role_list), token_prefix, token_hash, now),
            )
            conn.commit()
            row = conn.execute("SELECT * FROM api_tokens WHERE id = ?", (token_id,)).fetchone()

        return row_to_token(row), raw_token

    def verify_token(self, raw_token: str) -> ApiTokenRecord | None:
        token_hash = hash_token(raw_token.strip())
        now_dt = utc_now()
        now = _iso(now_dt)
        with self._lock:
            conn = self._connect()
            row = conn.execute(
                "SELECT * FROM api_tokens WHERE token_hash = ? AND revoked = 0",
                (token_hash,),
            ).fetchone()
            if not row:
                return None
            conn.execute("UPDATE api_tokens SET last_used_at = ? WHERE id = ?", (now, row["id"]))
            conn.commit()
        return row_to_token(row, last_used_at=now_dt)

    def list_tokens(self) -> list[ApiTokenRecord]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute("SELECT * FROM api_tokens ORDER BY created_at DESC").fetchall()
        return [row_to_token(r) for r in rows]

    def revoke_token(self, token_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            cur = conn.execute("UPDATE api_tokens SET revoked = 1 WHERE id = ?", (token_id,))
            conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------------------
    # Architectural Decision Records (ADRs)
    # ------------------------------------------------------------------

    def _fetch_decision(self, conn: sqlite3.Connection, decision_id: str) -> DecisionRecord | None:
        row = conn.execute(
            """
            SELECT d.*, s.slug AS subject_slug, s.name AS subject_name
            FROM decisions d
            JOIN subjects s ON s.id = d.subject_id
            WHERE d.id = ?
            """,
            (decision_id,),
        ).fetchone()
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
        now = _iso(utc_now())
        with self._lock:
            conn = self._connect()
            existing = conn.execute(
                "SELECT id FROM decisions WHERE subject_id = ? AND adr_key = ?",
                (subject.id, key),
            ).fetchone()
            if existing:
                decision_id = existing["id"]
                conn.execute(
                    """
                    UPDATE decisions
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
                conn.execute(
                    """
                    INSERT INTO decisions (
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
            conn.commit()
            rec = self._fetch_decision(conn, decision_id)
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
        params: list[object] = []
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
        params.append(limit)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                f"""
                SELECT d.*, s.slug AS subject_slug, s.name AS subject_name
                FROM decisions d
                JOIN subjects s ON s.id = d.subject_id
                {where}
                ORDER BY d.updated_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [row_to_decision(r) for r in rows]

    def update_decision_status(
        self,
        *,
        decision_id: str,
        status: DecisionStatus,
    ) -> DecisionRecord | None:
        now = _iso(utc_now())
        with self._lock:
            conn = self._connect()
            cur = conn.execute(
                "UPDATE decisions SET status = ?, updated_at = ? WHERE id = ?",
                (status.value, now, decision_id),
            )
            if cur.rowcount == 0:
                return None
            conn.commit()
            return self._fetch_decision(conn, decision_id)

    # ------------------------------------------------------------------
    # Subject-to-Subject Interactions (Topology / Blast Radius)
    # ------------------------------------------------------------------

    def _fetch_interaction(self, conn: sqlite3.Connection, interaction_id: str) -> SubjectInteraction | None:
        row = conn.execute(
            """
            SELECT i.*,
                   src.slug AS source_subject_slug, src.name AS source_subject_name,
                   tgt.slug AS target_subject_slug, tgt.name AS target_subject_name
            FROM subject_interactions i
            JOIN subjects src ON src.id = i.source_subject_id
            JOIN subjects tgt ON tgt.id = i.target_subject_id
            WHERE i.id = ?
            """,
            (interaction_id,),
        ).fetchone()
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
        now = _iso(utc_now())
        with self._lock:
            conn = self._connect()
            existing = conn.execute(
                """
                SELECT * FROM subject_interactions
                WHERE source_subject_id = ? AND target_subject_id = ? AND relation = ?
                """,
                (src.id, tgt.id, relation.value),
            ).fetchone()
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
                conn.execute(
                    """
                    UPDATE subject_interactions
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
                conn.execute(
                    """
                    INSERT INTO subject_interactions (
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
            conn.commit()
            rec = self._fetch_interaction(conn, interaction_id)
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
        params: list[object] = []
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
        params.append(limit)
        with self._lock:
            conn = self._connect()
            rows = conn.execute(
                f"""
                SELECT i.*,
                       src.slug AS source_subject_slug, src.name AS source_subject_name,
                       tgt.slug AS target_subject_slug, tgt.name AS target_subject_name
                FROM subject_interactions i
                JOIN subjects src ON src.id = i.source_subject_id
                JOIN subjects tgt ON tgt.id = i.target_subject_id
                {where}
                ORDER BY i.updated_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            return [row_to_interaction(r) for r in rows]

    def confirm_interaction(
        self,
        *,
        interaction_id: str,
        confirmed_by: str,
        summary: str | None = None,
        protocol: str | None = None,
    ) -> SubjectInteraction | None:
        now = _iso(utc_now())
        with self._lock:
            conn = self._connect()
            existing = conn.execute(
                "SELECT * FROM subject_interactions WHERE id = ?", (interaction_id,)
            ).fetchone()
            if not existing:
                return None
            new_summary = summary.strip() if summary else existing["summary"]
            new_proto = protocol.strip() if protocol else existing["protocol"]
            conn.execute(
                """
                UPDATE subject_interactions
                SET status = 'verified', confidence = 0.95, summary = ?, protocol = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_summary, new_proto, now, interaction_id),
            )
            conn.commit()
            return self._fetch_interaction(conn, interaction_id)

    def flag_interaction_stale(
        self,
        *,
        interaction_id: str,
        flagged_by: str,
        reason: str,
    ) -> SubjectInteraction | None:
        now = _iso(utc_now())
        with self._lock:
            conn = self._connect()
            existing = conn.execute(
                "SELECT confidence FROM subject_interactions WHERE id = ?", (interaction_id,)
            ).fetchone()
            if not existing:
                return None
            new_conf = min(float(existing["confidence"]), 0.25)
            conn.execute(
                """
                UPDATE subject_interactions
                SET status = 'stale', confidence = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_conf, now, interaction_id),
            )
            conn.commit()
            return self._fetch_interaction(conn, interaction_id)

    def get_system_topology(self, subject_name_or_slug: str) -> SystemTopology | None:
        with self._lock:
            conn = self._connect()
            row = self._find_subject_by_name_or_alias(conn, subject_name_or_slug)
            if not row:
                return None
            subject = self._row_to_subject(row)
            subj_rows = conn.execute("SELECT * FROM subjects").fetchall()
            subjects_by_id = {r["id"]: self._row_to_subject(r) for r in subj_rows}
            edge_rows = conn.execute(
                """
                SELECT i.*,
                       src.slug AS source_subject_slug, src.name AS source_subject_name,
                       tgt.slug AS target_subject_slug, tgt.name AS target_subject_name
                FROM subject_interactions i
                JOIN subjects src ON src.id = i.source_subject_id
                JOIN subjects tgt ON tgt.id = i.target_subject_id
                WHERE (i.source_subject_id = ? OR i.target_subject_id = ?) AND i.status != 'stale'
                ORDER BY i.confidence DESC, i.updated_at DESC
                """,
                (subject.id, subject.id),
            ).fetchall()
            interactions = [row_to_interaction(r) for r in edge_rows]
            owner_rows = conn.execute(
                """
                SELECT r.subject_id, p.handle, r.relation
                FROM responsibilities r
                JOIN people p ON p.id = r.person_id
                WHERE r.status != 'stale' AND p.active = 1
                ORDER BY r.confidence DESC
                """
            ).fetchall()
        top_owners: dict[str, list[str]] = {}
        for ow in owner_rows:
            bucket = top_owners.setdefault(ow["subject_id"], [])
            label = f"@{ow['handle']} ({ow['relation']})"
            if label not in bucket and len(bucket) < 3:
                bucket.append(label)
        return build_system_topology(subject, interactions, subjects_by_id, top_owners)
