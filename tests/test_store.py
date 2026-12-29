"""Tests for SQLiteOrgStore, alias merging, hybrid search, org chart, and tokens."""

from org_atlas.config import Settings
from org_atlas.models import RelationType, ResponsibilityStatus, SubjectType
from org_atlas.seed import seed_demo_data
from org_atlas.storage.sqlite import SQLiteOrgStore


def _make_store(tmp_path) -> SQLiteOrgStore:
    cfg = Settings(sqlite_path=tmp_path / "test.db")
    return SQLiteOrgStore(settings=cfg)


def test_alias_resolution_and_evidence_accumulation(tmp_path):
    store = _make_store(tmp_path)
    store.upsert_subject(
        name="auth-service",
        type=SubjectType.SERVICE,
        description="OAuth2 token issuer and session refresh",
        aliases=["Authentication API", "auth-svc"],
    )

    resp1, ev1 = store.propose_responsibility(
        person_handle="sam",
        person_name="Sam Patel",
        subject_name="Authentication API",  # resolves via alias!
        relation=RelationType.MAINTAINS,
        summary="Fixed OAuth2 refresh race condition",
        reference_ref="pr#10",
        created_by="sam",
    )
    assert resp1.subject_slug == "auth-service"
    assert resp1.status == ResponsibilityStatus.INFERRED
    assert resp1.evidence_count == 1
    assert ev1.source == "agent_update"

    resp2, _ = store.propose_responsibility(
        person_handle="sam",
        subject_name="auth-svc",  # resolves to same subject & edge
        relation=RelationType.MAINTAINS,
        summary="Added jitter to token refresh backoff",
        reference_ref="pr#11",
        created_by="sam",
    )
    assert resp2.id == resp1.id
    assert resp2.evidence_count == 2
    assert resp2.confidence > resp1.confidence

    # Confirming promotes status to verified, and subsequent inferred updates don't downgrade it
    confirmed = store.confirm_responsibility(responsibility_id=resp2.id, confirmed_by="maya")
    assert confirmed is not None
    assert confirmed.status == ResponsibilityStatus.VERIFIED
    assert confirmed.confidence >= 0.9

    resp3, _ = store.propose_responsibility(
        person_handle="sam",
        subject_name="auth-service",
        relation=RelationType.MAINTAINS,
        summary="Updated token expiry metrics",
        created_by="sam",
        status=ResponsibilityStatus.INFERRED,
    )
    assert resp3.status == ResponsibilityStatus.VERIFIED
    assert resp3.evidence_count == 4  # 2 updates + confirm + 1 update
    store.close()


def test_hybrid_search_and_stale_flag(tmp_path):
    store = _make_store(tmp_path)
    seed_demo_data(store)

    # Exact + domain search
    hits = store.search_owners("webhook retry queue")
    assert hits
    assert hits[0].person.handle == "deniz"
    assert hits[0].subject.slug == "billing-webhooks"

    # Fuzzy / alias search
    auth_hits = store.search_owners("OIDC session refresh")
    assert any(h.person.handle == "sam" for h in auth_hits)

    # Flagging stale lowers ranking / excludes when requested
    target_id = hits[0].responsibility.id
    flagged = store.flag_stale(responsibility_id=target_id, flagged_by="maya", reason="Moved teams")
    assert flagged is not None
    assert flagged.status == ResponsibilityStatus.STALE

    active_only = store.search_owners("webhook retry queue", include_stale=False)
    assert all(h.responsibility.id != target_id for h in active_only)
    store.close()


def test_org_chart_and_cycle_safety(tmp_path):
    store = _make_store(tmp_path)
    seed_demo_data(store)

    roots = store.get_org_chart()
    assert len(roots) == 1
    assert roots[0].person.handle == "maya"
    report_handles = {r.person.handle for r in roots[0].reports}
    assert report_handles == {"alex", "deniz"}
    alex_node = next(r for r in roots[0].reports if r.person.handle == "alex")
    assert [r.person.handle for r in alex_node.reports] == ["sam"]

    # Cycle safety check
    store.upsert_person(handle="a", name="A", manager_handle="b")
    store.upsert_person(handle="b", name="B", manager_handle="a")
    subtree = store.get_org_chart(root_handle="a", max_depth=5)
    assert len(subtree) == 1
    assert subtree[0].reports[0].person.handle == "b"
    assert subtree[0].reports[0].reports == []
    store.close()


def test_token_lifecycle(tmp_path):
    store = _make_store(tmp_path)
    record, raw = store.create_token(label="laptop", handle="alice", roles=["member"])
    assert raw.startswith("oa_")
    assert raw not in record.model_dump_json()

    verified = store.verify_token(raw)
    assert verified is not None
    assert verified.handle == "alice"

    assert store.verify_token("oa_wrong") is None
    assert store.revoke_token(record.id) is True
    assert store.verify_token(raw) is None
    store.close()
