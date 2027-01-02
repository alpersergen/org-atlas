# Python Library Usage Guide

Use `org-atlas` directly inside another Python service, script, or application
without running the standalone CLI. For Azure, AWS, GCP, PostgreSQL, OIDC, Jira,
and Telemetry setup, see the [providers & connectors guide](./providers.md). For
code structure, deployment diagrams, and auth flows, see the
[architecture & auth guide](./architecture.md).

## 1. Install as a dependency

```bash
uv add org-atlas
# or
pip install org-atlas
```

Install optional provider extras as needed:

```bash
uv add "org-atlas[postgres]"
uv add "org-atlas[oidc,azure]"
uv add "org-atlas[oidc,aws]"
uv add "org-atlas[oidc,gcp]"
uv add "org-atlas[azure-monitor]"   # or [otel]
```

Combine extras in a single install, for example `uv add "org-atlas[postgres,oidc,azure]"`.

## 2. Embedded usage (no HTTP server)

Create a store, a search index, and `OrgAtlasService` directly. Always pass an
explicit `sqlite_path` and `_env_file=None` inside a host app so `Settings` does
not read `./.env` or create `./data/org_atlas.db` relative to your working directory.

```python
from pathlib import Path

from org_atlas.config import Settings
from org_atlas.models import RelationType, ResponsibilityStatus, SubjectType
from org_atlas.search.store_backed import StoreBackedSearchIndex
from org_atlas.service import OrgAtlasService
from org_atlas.storage.sqlite import SQLiteOrgStore

settings = Settings(sqlite_path=Path("./var/org_atlas.db"), _env_file=None)
store = SQLiteOrgStore(settings=settings)
search_index = StoreBackedSearchIndex(settings=settings, store=store)
service = OrgAtlasService(store, search_index)

try:
    service.upsert_person(
        handle="maya@corp.com",
        name="Maya Chen",
        role="Staff Engineer",
        team="Payments",
        timezone="Europe/Berlin",
    )

    resp, evidence = service.propose_responsibility(
        person_handle="maya@corp.com",
        subject_name="billing-webhooks",
        subject_type=SubjectType.SERVICE,
        relation=RelationType.OWNS,
        summary="Owns Stripe webhook retries and idempotency.",
        source="my_app:sync",
        reference_ref="service:billing-webhooks:owner",
        created_by="my_app",
        status=ResponsibilityStatus.INFERRED,
    )

    # Promote to verified or flag outdated without deleting evidence history
    service.confirm_responsibility(
        responsibility_id=resp.id,
        confirmed_by="maya@corp.com",
    )
    # service.flag_stale(responsibility_id=resp.id, flagged_by="maya@corp.com", reason="Moved team")

    hits = service.search_owners("billing webhooks", limit=5)
    for hit in hits:
        print(hit.score, hit.person.handle, hit.subject.name, hit.responsibility.status.value)

    profile = service.get_person_profile("maya@corp.com")
    roots = service.get_org_chart()
finally:
    store.close()
```

For unit tests or ephemeral runs, pass `db_path=":memory:"`:

```python
store = SQLiteOrgStore(settings=Settings(_env_file=None), db_path=":memory:")
```

## 3. Config-driven wiring with `build_components`

Use `build_components()` when your host app wants to swap storage, search, auth,
or embedding backends purely through `Settings`:

```python
from org_atlas.config import Settings
from org_atlas.server.app import build_components
from org_atlas.service import OrgAtlasService

cfg = Settings(
    storage_provider="sqlite",
    search_provider="store",
    auth_provider="local",
    embedding_provider="local",
    sqlite_path="./var/org_atlas.db",
    _env_file=None,
)
settings, store, search_index, auth_provider, embedder = build_components(cfg)
service = OrgAtlasService(store, search_index)

try:
    hits = service.search_owners("billing")
finally:
    store.close()
```

You can also pass explicit overrides to `build_components()` (`store=`,
`search_index=`, `auth_provider=`, `embedder=`) to replace only one layer.
For Azure, AWS, GCP, and PostgreSQL configurations, see
[docs/providers.md](./providers.md).

## 4. Embed the FastAPI + MCP app (`create_app`)

`create_app()` builds a FastAPI application with REST endpoints under `/api/*`,
the web UI at `/ui`, `/health`, and the Streamable HTTP MCP server at `/mcp`.
Its FastAPI `lifespan` closes the store on shutdown.

```python
from fastapi.testclient import TestClient

from org_atlas.config import Settings
from org_atlas.search.store_backed import StoreBackedSearchIndex
from org_atlas.server.app import create_app
from org_atlas.storage.sqlite import SQLiteOrgStore

settings = Settings(_env_file=None, allow_anonymous_local=False)
store = SQLiteOrgStore(settings=settings, db_path=":memory:")
search_index = StoreBackedSearchIndex(settings=settings, store=store)

app = create_app(
    settings=settings,
    store=store,
    search_index=search_index,
    stateless_mcp=True,
)
# Also accepts auth_provider=... and embedder=...

with TestClient(app) as client:
    print(client.get("/health").json())
```

In production, pass `app` directly to an ASGI server (e.g. `uvicorn`).

## 5. Run connectors programmatically (`run_sync`)

Implement the `Connector` protocol (`name`, `fetch_people()`, `fetch_ownership()`)
and pass it to `run_sync()` to apply people and inferred ownership signals
idempotently:

```python
from collections.abc import Iterable

from org_atlas.config import Settings
from org_atlas.connectors.base import OwnershipRecord, PersonRecord
from org_atlas.connectors.sync import run_sync
from org_atlas.models import RelationType, SubjectType
from org_atlas.search.store_backed import StoreBackedSearchIndex
from org_atlas.service import OrgAtlasService
from org_atlas.storage.sqlite import SQLiteOrgStore


class MyDirectoryConnector:
    name = "my_directory"

    def fetch_people(self) -> Iterable[PersonRecord]:
        yield PersonRecord(handle="deniz@corp.com", name="Deniz Yilmaz", team="Platform")

    def fetch_ownership(self) -> Iterable[OwnershipRecord]:
        yield OwnershipRecord(
            person_handle="deniz@corp.com",
            subject_name="payments-api",
            subject_type=SubjectType.REPO,
            relation=RelationType.MAINTAINS,
            summary="Primary maintainer in internal catalog.",
            reference_ref="catalog:payments-api:deniz",
        )


store = SQLiteOrgStore(settings=Settings(_env_file=None), db_path=":memory:")
service = OrgAtlasService(store, StoreBackedSearchIndex(store=store))

try:
    report = run_sync(service, MyDirectoryConnector(), dry_run=False, deactivate_missing=False)
    print(report.model_dump())
finally:
    store.close()
```

Repeated runs skip already-ingested `(source, reference_ref)` pairs and never
overwrite `verified` responsibilities.

## 6. Extend with custom providers

Org Atlas discovers providers through Python entry points or direct
`"module:ClassName"` dotted paths:

| Entry-point group | Protocol | Module |
| --- | --- | --- |
| `org_atlas.auth` | `AuthProvider` | `org_atlas.auth.base` |
| `org_atlas.storage` | `OrgStore` | `org_atlas.storage.base` |
| `org_atlas.search` | `SearchIndex` | `org_atlas.search.base` |
| `org_atlas.embeddings` | `EmbeddingProvider` | `org_atlas.embeddings.base` |
| `org_atlas.connectors` | `Connector` | `org_atlas.connectors.base` |

Register a provider in your own package's `pyproject.toml`:

```toml
[project.entry-points."org_atlas.storage"]
my_store = "my_pkg.storage:MyOrgStore"
```

Or select it directly without packaging an entry point:

```python
settings = Settings(storage_provider="my_pkg.storage:MyOrgStore", _env_file=None)
```

Use `org_atlas.registry.load_provider_class(group, name)` and
`org_atlas.registry.list_providers(group)` to inspect or load providers manually.

## 7. Integration caveats

- **Implicit CWD defaults:** `Settings()` loads `./.env` from the current working
  directory and defaults `sqlite_path` to `./data/org_atlas.db`. Pass explicit
  values (and `_env_file=None`) when embedding inside another app.
- **Explicit cleanup:** `SQLiteOrgStore`, `PostgresOrgStore`, and
  `OrgAtlasService` do not implement `__enter__`/`__exit__` yet. Call
  `store.close()` in a `finally` block. When instantiating cloud providers
  directly, pass a managed `httpx.Client` if you need deterministic socket cleanup.
- **Sub-path mounting:** Avoid mounting `create_app()` under a prefix (for
  example `host_app.mount("/atlas", create_app(...))`) as-is. `auth_middleware`
  checks `request.url.path` directly for public paths (`/`, `/ui`, `/health`,
  `/docs`, `/openapi.json`, `/redoc`), and `/` redirects to `"/ui"`. Run it as a
  standalone ASGI app (or handle routing/auth in your host app).
- **Global telemetry:** `configure_telemetry(cfg)` mutates process-wide
  OpenTelemetry tracer and meter providers once per process when
  `telemetry_exporter != "none"`. If your host app already configures
  OpenTelemetry, leave `telemetry_exporter="none"`.
- **Optional vs core dependencies:** `import org_atlas` does not import
  `fastapi` or `uvicorn` eagerly, though `fastapi`, `mcp`, `typer`, and
  `uvicorn` are installed as core dependencies of `org-atlas`.
