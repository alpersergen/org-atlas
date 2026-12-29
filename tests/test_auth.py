"""Tests for pluggable auth providers and entry-point discovery."""

import pytest

from org_atlas.auth.base import AuthenticationError
from org_atlas.auth.local import LocalApiKeyAuthProvider
from org_atlas.config import Settings
from org_atlas.registry import list_providers, load_provider_class
from org_atlas.storage.sqlite import SQLiteOrgStore


def test_entry_point_discovery():
    assert "local" in list_providers("org_atlas.auth")
    assert "oidc" in list_providers("org_atlas.auth")
    assert "sqlite" in list_providers("org_atlas.storage")
    assert "local" in list_providers("org_atlas.embeddings")
    assert load_provider_class("org_atlas.auth", "local") is LocalApiKeyAuthProvider


def test_local_auth_enforces_bearer_token(tmp_path):
    cfg = Settings(sqlite_path=tmp_path / "auth.db", allow_anonymous_local=False)
    store = SQLiteOrgStore(settings=cfg)
    store.upsert_person(handle="alice", name="Alice Example")
    _, token = store.create_token(label="dev", handle="alice")

    auth = LocalApiKeyAuthProvider(cfg, store)

    with pytest.raises(AuthenticationError):
        auth.authenticate({})

    with pytest.raises(AuthenticationError):
        auth.authenticate({"Authorization": "Bearer oa_invalid"})

    principal = auth.authenticate({"authorization": f"Bearer {token}"})
    assert principal.handle == "alice"
    assert principal.display_name == "Alice Example"
    store.close()


def test_local_auth_anonymous_dev_mode(tmp_path):
    cfg = Settings(
        sqlite_path=tmp_path / "anon.db",
        allow_anonymous_local=True,
        anonymous_handle="sandbox",
    )
    store = SQLiteOrgStore(settings=cfg)
    auth = LocalApiKeyAuthProvider(cfg, store)

    principal = auth.authenticate({})
    assert principal.handle == "sandbox"
    assert principal.is_admin is True
    store.close()
