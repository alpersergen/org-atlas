"""Tests for pluggable auth providers and entry-point discovery."""

import pytest

from org_atlas.auth.base import AuthenticationError
from org_atlas.auth.local import LocalApiKeyAuthProvider
from org_atlas.auth.oidc import OidcJwtAuthProvider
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


def test_oidc_requires_audience_unless_explicitly_allowed():
    base = dict(
        oidc_issuer="https://idp.example.com",
        oidc_jwks_url="https://idp.example.com/jwks",
    )
    with pytest.raises(ValueError, match="ORG_ATLAS_OIDC_AUDIENCE"):
        OidcJwtAuthProvider(Settings(**base))

    provider = OidcJwtAuthProvider(Settings(**base, oidc_allow_missing_audience=True))
    assert provider.settings.oidc_audience is None


def test_oidc_preserves_full_upn_and_normalizes_plain_handle(monkeypatch):
    def _make_provider(claims: dict):
        provider = OidcJwtAuthProvider(
            Settings(
                oidc_issuer="https://idp.example.com",
                oidc_jwks_url="https://idp.example.com/jwks",
                oidc_audience="api://org-atlas",
            )
        )

        class _FakeKey:
            key = "fake-key"

        class _FakeJwks:
            def get_signing_key_from_jwt(self, _token):
                return _FakeKey()

        class _FakeJwt:
            def decode(self, _token, _key, **_kwargs):
                return claims

        monkeypatch.setattr(provider, "_get_jwt_modules", lambda: (_FakeJwt(), _FakeJwks()))
        return provider

    upn_provider = _make_provider({"preferred_username": "Alice@Corp.com", "name": "Alice"})
    assert upn_provider.authenticate({"Authorization": "Bearer fake"}).handle == "alice@corp.com"

    plain_provider = _make_provider({"preferred_username": "@Alice", "name": "Alice"})
    assert plain_provider.authenticate({"Authorization": "Bearer fake"}).handle == "alice"
