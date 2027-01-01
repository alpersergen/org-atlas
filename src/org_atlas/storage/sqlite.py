"""SQLite storage backend with FTS5 + vector hybrid search."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import threading
import uuid
from datetime import datetime, timezone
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
_FTS_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+")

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


def slugify(value: str) -> str:
    """Normalize a subject or handle name into a stable slug."""
    return _SLUG_RE.sub("-", value.strip().lower()).strip("-") or "item"


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _parse_dt(raw: str | None) -> datetime | None:
    if not raw:
        return None
    dt = datetime.fromisoformat(raw)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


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
        return Person(
            id=row["id"],
            handle=row["handle"],
            name=row["name"],
            email=row["email"],
            role=row["role"],
            team=row["team"],
            manager_handle=row["manager_handle"],
            timezone=row["timezone"],
            async_prefs=row["async_prefs"],
            active=bool(row["active"]),
            created_at=_parse_dt(row["created_at"]) or utc_now(),
            updated_at=_parse_dt(row["updated_at"]) or utc_now(),
        )

    @staticmethod
    def _row_to_subject(row: sqlite3.Row) -> Subject:
        return Subject(
            id=row["id"],
            slug=row["slug"],
            name=row["name"],
            type=SubjectType(row["type"]),
            description=row["description"] or "",
            aliases=json.loads(row["aliases_json"] or "[]"),
            created_at=_parse_dt(row["created_at"]) or utc_now(),
            updated_at=_parse_dt(row["updated_at"]) or utc_now(),
        )

    @staticmethod
    def _row_to_evidence(row: sqlite3.Row) -> EvidenceRecord:
        return EvidenceRecord(
            id=row["id"],
            responsibility_id=row["responsibility_id"],
            source=row["source"],
            summary=row["summary"],
            reference_ref=row["reference_ref"],
            created_by=row["created_by"],
            created_at=_parse_dt(row["created_at"]) or utc_now(),
        )

    @staticmethod
    def _row_to_responsibility(row: sqlite3.Row) -> Responsibility:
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
            evidence_count=int(row["evidence_count"]),
            latest_source=row["latest_source"] if "latest_source" in row.keys() else None,
            last_verified_at=_parse_dt(row["last_verified_at"]),
            created_at=_parse_dt(row["created_at"]) or utc_now(),
            updated_at=_parse_dt(row["updated_at"]) or utc_now(),
        )

    def _build_index_text(self, person: Person, subject: Subject, relation: str, summary: str) -> str:
        alias_text = " ".join(subject.aliases)
        return " ".join(
            part
            for part in [
                subject.name,
                subject.slug,
                alias_text,
                subject.description,
                relation,
                summary,
                person.name,
                person.handle,
                person.role or "",
                person.team or "",
            ]
            if part
        )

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
            x for x in [row["s_name"], row["s_slug"], " ".join(aliases), row["s_description"]] if x
        )
        full_text = f"{subject_text} {row['relation']} {row['summary']} {person_text}"
        blob = pack_vector(self.embedder.embed(full_text))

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

        by_handle = {p.handle: p for p in people}
        children: dict[str, list[Person]] = {}
        for p in people:
            if p.manager_handle and p.manager_handle in by_handle:
                children.setdefault(p.manager_handle, []).append(p)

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

        def build(person: Person, depth: int, seen: set[str]) -> OrgChartNode:
            if depth >= max_depth or person.handle in seen:
                return OrgChartNode(person=person, top_subjects=top_subjects.get(person.handle, []))
            next_seen = seen | {person.handle}
            reports = [
                build(child, depth + 1, next_seen)
                for child in sorted(children.get(person.handle, []), key=lambda x: x.name)
                if child.handle not in next_seen
            ]
            return OrgChartNode(
                person=person,
                top_subjects=top_subjects.get(person.handle, []),
                reports=reports,
            )

        if root_handle:
            key = root_handle.strip().lower().lstrip("@")
            root = by_handle.get(key) or self.get_person(key)
            if not root:
                return []
            if root.handle not in by_handle:
                # Include all active people so traversal can resolve reports below root
                return self._build_unfiltered_subtree(root, max_depth, top_subjects)
            return [build(root, 0, set())]

        roots = [
            p for p in people if not p.manager_handle or p.manager_handle not in by_handle
        ]
        return [build(r, 0, set()) for r in sorted(roots, key=lambda x: x.name)]

    def _build_unfiltered_subtree(
        self, root: Person, max_depth: int, top_subjects: dict[str, list[str]]
    ) -> list[OrgChartNode]:
        all_people = self.list_people()
        children: dict[str, list[Person]] = {}
        for p in all_people:
            if p.manager_handle:
                children.setdefault(p.manager_handle, []).append(p)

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

        return [build(root, 0, set())]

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
    ) -> Subject:
        now = _iso(utc_now())
        clean_name = name.strip()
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
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        description.strip(),
                        description.strip(),
                        type.value,
                        json.dumps(merged_aliases),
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
                        id, slug, name, type, description, aliases_json, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        subject_id,
                        slugify(clean_name),
                        clean_name,
                        type.value,
                        description.strip(),
                        json.dumps([a.strip() for a in (aliases or []) if a.strip()]),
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
        subject = self.upsert_subject(name=subject_name, type=subject_type)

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
                existing_status = ResponsibilityStatus(existing["status"])
                # Never silently downgrade a verified responsibility back to inferred
                new_status = existing_status
                if existing_status == ResponsibilityStatus.STALE and status != ResponsibilityStatus.STALE:
                    new_status = status
                elif status == ResponsibilityStatus.VERIFIED:
                    new_status = ResponsibilityStatus.VERIFIED

                current_conf = float(existing["confidence"])
                if new_status == ResponsibilityStatus.VERIFIED:
                    new_conf = max(current_conf, 0.92 if confidence is None else confidence)
                else:
                    boost = self.settings.evidence_confidence_boost
                    new_conf = min(self.settings.max_inferred_confidence, max(current_conf + boost, confidence or 0.0))
                # A human-verified summary is only replaced by another verified update
                new_summary = summary.strip()
                if existing_status == ResponsibilityStatus.VERIFIED and status != ResponsibilityStatus.VERIFIED:
                    new_summary = existing["summary"]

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
                init_conf = (
                    confidence
                    if confidence is not None
                    else (
                        0.92
                        if status == ResponsibilityStatus.VERIFIED
                        else self.settings.default_inferred_confidence
                    )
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
        include_stale: bool = True,
    ) -> list[SearchHit]:
        query_vec = self.embedder.embed(query)
        fts_query = _build_fts_query(query)
        now = utc_now()
        stale_days = max(1, self.settings.stale_after_days)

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
                       s.aliases_json AS s_aliases_json, s.created_at AS s_created_at,
                       s.updated_at AS s_updated_at,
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

                relevance = 0.55 * kw_score + 0.45 * sem_score
                if query.strip() and relevance < 0.05:
                    continue

                anchor_dt = resp.last_verified_at or resp.updated_at
                age_days = max(0.0, (now - anchor_dt).total_seconds() / 86400.0)
                is_stale = resp.status == ResponsibilityStatus.STALE or age_days > stale_days
                freshness = max(0.35, 1.0 - (age_days / (stale_days * 2.5)))

                final_score = (
                    (relevance if query.strip() else 1.0)
                    * _RELATION_WEIGHTS.get(resp.relation, 1.0)
                    * _STATUS_WEIGHTS.get(resp.status, 1.0)
                    * (0.5 + 0.5 * resp.confidence)
                    * freshness
                )

                person = Person(
                    id=row["p_id"],
                    handle=row["person_handle"],
                    name=row["person_name"],
                    email=row["p_email"],
                    role=row["p_role"],
                    team=row["p_team"],
                    manager_handle=row["p_manager_handle"],
                    timezone=row["p_timezone"],
                    async_prefs=row["p_async_prefs"],
                    active=bool(row["p_active"]),
                    created_at=_parse_dt(row["p_created_at"]) or utc_now(),
                    updated_at=_parse_dt(row["p_updated_at"]) or utc_now(),
                )
                subject = Subject(
                    id=row["s_id"],
                    slug=row["subject_slug"],
                    name=row["subject_name"],
                    type=SubjectType(row["subject_type"]),
                    description=row["s_description"] or "",
                    aliases=json.loads(row["s_aliases_json"] or "[]"),
                    created_at=_parse_dt(row["s_created_at"]) or utc_now(),
                    updated_at=_parse_dt(row["s_updated_at"]) or utc_now(),
                )
                ev_rows = conn.execute(
                    """
                    SELECT * FROM evidence_log
                    WHERE responsibility_id = ?
                    ORDER BY created_at DESC
                    LIMIT 3
                    """,
                    (resp.id,),
                ).fetchall()
                hits.append(
                    SearchHit(
                        score=round(final_score, 4),
                        keyword_score=round(kw_score, 4),
                        semantic_score=round(sem_score, 4),
                        freshness_factor=round(freshness, 4),
                        is_stale=is_stale,
                        responsibility=resp,
                        person=person,
                        subject=subject,
                        recent_evidence=[self._row_to_evidence(e) for e in ev_rows],
                    )
                )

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
        token_hash = _hash_token(raw_token)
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

        record = ApiTokenRecord(
            id=row["id"],
            label=row["label"],
            handle=row["handle"],
            roles=json.loads(row["roles_json"]),
            token_prefix=row["token_prefix"],
            revoked=bool(row["revoked"]),
            created_at=_parse_dt(row["created_at"]) or utc_now(),
            last_used_at=_parse_dt(row["last_used_at"]),
        )
        return record, raw_token

    def verify_token(self, raw_token: str) -> ApiTokenRecord | None:
        token_hash = _hash_token(raw_token.strip())
        now = _iso(utc_now())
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
        return ApiTokenRecord(
            id=row["id"],
            label=row["label"],
            handle=row["handle"],
            roles=json.loads(row["roles_json"]),
            token_prefix=row["token_prefix"],
            revoked=bool(row["revoked"]),
            created_at=_parse_dt(row["created_at"]) or utc_now(),
            last_used_at=_parse_dt(now),
        )

    def list_tokens(self) -> list[ApiTokenRecord]:
        with self._lock:
            conn = self._connect()
            rows = conn.execute("SELECT * FROM api_tokens ORDER BY created_at DESC").fetchall()
        return [
            ApiTokenRecord(
                id=r["id"],
                label=r["label"],
                handle=r["handle"],
                roles=json.loads(r["roles_json"]),
                token_prefix=r["token_prefix"],
                revoked=bool(r["revoked"]),
                created_at=_parse_dt(r["created_at"]) or utc_now(),
                last_used_at=_parse_dt(r["last_used_at"]),
            )
            for r in rows
        ]

    def revoke_token(self, token_id: str) -> bool:
        with self._lock:
            conn = self._connect()
            cur = conn.execute("UPDATE api_tokens SET revoked = 1 WHERE id = ?", (token_id,))
            conn.commit()
            return cur.rowcount > 0
