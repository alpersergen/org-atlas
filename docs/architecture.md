# Architecture, Setup Paths & Auth Guide

Overview of how `org_atlas` is structured, the setup path for each deployment
mode, all authentication options, and how admin setup differs from daily
end-user usage.

## Contents

- [Code Structure](#code-structure)
- [Setup Paths by Deployment Version](#setup-paths-by-deployment-version)
- [Authentication & Request Flow](#authentication--request-flow)
- [Admin Setup vs. End-User Usage](#admin-setup-vs-end-user-usage)

---

## Code Structure

```text
src/org_atlas/
|-- config.py          # Settings + HookSettings (all ORG_ATLAS_* env config)
|-- models.py          # Pydantic domain models (Person, Subject, Responsibility, Principal, ...)
|-- registry.py        # Entry-point & "module:Class" dynamic provider loader
|-- context.py         # Request-scoped ContextVar holding the authenticated Principal
|-- service.py         # OrgAtlasService facade (keeps OrgStore + SearchIndex in sync)
|-- telemetry.py       # Optional OpenTelemetry / Azure Monitor spans & metrics
|-- hooks.py           # Optional git pre-commit / pre-push hook installer & submitter
|-- cli.py             # Typer CLI (init, seed, serve, reindex, sync, token, hook, search)
|-- seed.py            # Demo org data generators
|-- server/
|   |-- app.py         # FastAPI factory (create_app, build_components, auth_middleware, REST)
|   |-- tools.py       # 8 MCP tools (who_owns, propose_responsibility, confirm, stale, ...)
|   `-- static/        # Built-in Web UI (index.html)
|-- auth/              # base.py (AuthProvider), local.py, oidc.py (OIDC/Entra/Cognito/GCP)
|-- storage/           # base.py (OrgStore), sqlite.py, postgres.py, azure_sql.py
|-- search/            # base.py (SearchIndex + build_search_hit), store_backed, azure_ai_search, aws_opensearch, gcp_vertex_search
|-- embeddings/        # base.py (EmbeddingProvider), local, azure_openai, aws_bedrock, gcp_vertex
`-- connectors/        # base.py (Connector), sync.py (run_sync), _common.py, microsoft_graph, azure_devops, jira
```

```mermaid
flowchart TD
    CLI["cli.py (Typer CLI)"] --> FACTORY["server/app.py (build_components / create_app)"]
    HTTP["REST /api/* + Web UI /ui"] --> MW["auth_middleware -> context.py ContextVar"]
    MCP["MCP /mcp (server/tools.py)"] --> MW
    LIB["Host Python App (Library)"] --> SVC["service.py (OrgAtlasService)"]
    MW --> SVC
    FACTORY --> REG["registry.py (entry_points)"]
    REG --> AUTH["auth/* (AuthProvider)"]
    REG --> STORE["storage/* (OrgStore)"]
    REG --> SEARCH["search/* (SearchIndex)"]
    REG --> EMB["embeddings/* (EmbeddingProvider)"]
    REG --> CONN["connectors/* (Connector -> run_sync)"]
    SVC --> STORE
    SVC --> SEARCH
    SEARCH --> EMB
    STORE -. "only if search_provider=store" .-> EMB
    CONN --> SVC
```

---

## Setup Paths by Deployment Version

Run `org-atlas setup` (or `org-atlas setup --stack <name>`) to walk through
any server deployment path interactively, write `.env`, and optionally
initialize storage and start the server.

### Version A: Embedded Python Library (No Server)

Pull `org-atlas` into an existing Python service, script, or agent framework.
Auth is handled by your host app; you pass `created_by` / `confirmed_by` handles
directly to `OrgAtlasService`. See [library-usage.md](./library-usage.md).

```mermaid
flowchart LR
    APP["Your Python App"] --> CFG["Settings(_env_file=None, ...)"]
    CFG --> STORE["SQLiteOrgStore / PostgresOrgStore / AzureSqlOrgStore"]
    STORE --> IDX["StoreBackedSearchIndex or Cloud SearchIndex"]
    IDX --> SVC["OrgAtlasService(store, search_index)"]
    SVC --> OPS["upsert_person / propose_responsibility / search_owners / run_sync"]
```

- **Install:** `uv add org-atlas` (plus optional `[postgres]`, `[azure-sql]`,
  `[azure]`, `[aws]`, `[gcp]`).

### Version B: Local / Small-Team Standalone Server (SQLite + Local Tokens)

Zero external infrastructure on a single machine or single container.

```mermaid
flowchart LR
    ADMIN["Admin CLI"] --> SEED["1. org-atlas init or seed"]
    SEED --> TOK["2. org-atlas token create --handle alice"]
    TOK --> SRV["3. org-atlas serve (127.0.0.1:8765)"]
    SRV --> DB["SQLite + FTS5 + BLOB vectors (./data/org_atlas.db)"]
    USER["Teammate / IDE"] -->|"Bearer oa_..."| SRV
```

- **Install:** `uv tool install org-atlas` (or Docker).
- **Defaults:** `storage_provider="sqlite"`, `search_provider="store"`,
  `embedding_provider="local"`, `auth_provider="local"`.

### Version C: Azure Enterprise Stack (Passwordless Managed Identity)

Run with **Azure PostgreSQL + pgvector** or **Azure SQL Database**. Add
**Azure AI Search** when you want managed HNSW + semantic ranking. See
[providers.md](./providers.md) and [deploy-azure.md](./deploy-azure.md).

```mermaid
flowchart TD
    MI["Azure Managed Identity (DefaultAzureCredential)"]
    ENTRA["Microsoft Entra ID App Registration"]
    USERS["Users / MCP Clients (Entra JWT)"] -->|"Bearer JWT"| APP["Container App: org-atlas serve"]
    APP -->|"Validate JWKS + aud + iss"| ENTRA
    APP -->|"Token auth (no passwords)"| DB["Azure PostgreSQL + pgvector OR Azure SQL Database"]
    APP -->|"Optional: search_provider=azure_ai_search"| AIS["Azure AI Search + Azure OpenAI Embeddings"]
    JOBS["Scheduled Jobs: org-atlas sync"] -->|"Graph + Azure DevOps"| APP_SVC["OrgAtlasService -> DB + Search"]
    MI -. "Acquires tokens for DB, Search, OpenAI, Graph, ADO" .-> APP
    MI -.-> JOBS
```

- **Install:** `uv add "org-atlas[postgres,oidc,azure,azure-monitor]"` (or
  `azure-sql` instead of `postgres`).
- **No double-embedding:** When `search_provider="azure_ai_search"`, the SQL
  store skips computing embeddings (`embedding = NULL`).

### Version D: AWS / GCP / Generic OIDC Enterprise Stack

```mermaid
flowchart LR
    subgraph AWS["AWS Stack (org-atlas[oidc,aws,postgres])"]
        A1["Cognito JWT"] --> A2["OrgAtlas Server"]
        A2 --> A3["Postgres / SQLite"]
        A2 --> A4["OpenSearch + Bedrock (SigV4)"]
    end
    subgraph GCP["GCP Stack (org-atlas[oidc,gcp,postgres])"]
        G1["Identity Platform JWT"] --> G2["OrgAtlas Server"]
        G2 --> G3["Postgres / SQLite"]
        G2 --> G4["Vertex AI Search (ADC, server-side embed)"]
    end
    subgraph OIDC["Generic OIDC (Okta / Auth0 / Keycloak)"]
        O1["OIDC JWKS + aud"] --> O2["OrgAtlas Server"]
        O2 --> O3["Any Store + Jira Connector"]
    end
```

---

## Authentication & Request Flow

Every HTTP and MCP request passes through `auth_middleware` in
`src/org_atlas/server/app.py`:

```mermaid
flowchart LR
    REQ["Incoming HTTP / MCP Request"] --> PUB{"Path in /, /ui, /health, /docs, /openapi.json, /redoc?"}
    PUB -->|Yes| NEXT["Pass through (no auth)"]
    PUB -->|No| EXT["extract_bearer_token(headers)"]
    EXT --> PROV["AuthProvider.authenticate(headers)"]
    PROV -->|Failure| ERR["401 JSON + record_auth_failure metric"]
    PROV -->|Success| CTX["Bind Principal to context.py ContextVar + request.state"]
    CTX --> HANDLER["REST endpoint or MCP tool (get_current_principal)"]
    HANDLER --> RESET["finally: reset_current_principal"]
```

### Auth Providers Compared

| `ORG_ATLAS_AUTH_PROVIDER` | Token type | Validation | Handle source | Roles source | Required config |
| --- | --- | --- | --- | --- | --- |
| `local` (default) | `oa_<random>` API key | SHA-256 hash lookup in `api_tokens` (`revoked = 0`) | Token record `handle` | Token record (`member` or `member, admin`) | None (created via CLI) |
| `local` + `allow_anonymous_local=true` | None (**dev only**) | Bypasses header check when missing | `anonymous_handle` (`local-dev`) | `["member", "admin"]` | `ORG_ATLAS_ALLOW_ANONYMOUS_LOCAL=true` |
| `oidc` | RS256 / ES256 JWT | `PyJWKClient(oidc_jwks_url)`, validates `iss` and `aud` | `oidc_handle_claim` (`preferred_username`) -> `email` -> `sub` | `roles` or `groups` claim (default `["member"]`) | `oidc_issuer`, `oidc_jwks_url`, `oidc_audience` (or `oidc_allow_missing_audience=true`) |
| `azure_entra` | Entra ID JWT | Presets issuer + JWKS URL from tenant + `azure_login_host` | `preferred_username` -> `email` -> `sub` | Entra app `roles` / `groups` claim | `azure_tenant_id`, `azure_client_id` |
| `aws_cognito` | Cognito JWT | Presets issuer + `.well-known/jwks.json` from region + pool ID | `cognito:username` -> `email` -> `sub` | `roles` / `groups` claim | `aws_region`, `aws_cognito_user_pool_id`, `aws_cognito_client_id` |
| `gcp_identity` | Firebase / Identity Platform JWT | Presets `securetoken.google.com/<project>` + Google JWK URL | `preferred_username` -> `email` -> `sub` | `roles` / `groups` claim | `gcp_project_id` |

---

## Admin Setup vs. End-User Usage

```mermaid
sequenceDiagram
    actor Admin
    participant Infra as CLI / Cloud Infra / IdP
    participant Atlas as Org Atlas Server + Store
    actor User
    participant Agent as IDE / MCP Client / Web UI

    Note over Admin,Atlas: Phase 1 - Admin Setup (One-time + Scheduled)
    Admin->>Infra: Choose auth, storage, search, embeddings
    Admin->>Atlas: org-atlas init (or seed for demo) + org-atlas reindex
    alt Local auth
        Admin->>Atlas: org-atlas token create --handle user --label "IDE"
        Admin-->>User: Deliver bearer token out-of-band
    else Enterprise OIDC / Entra / Cognito / GCP
        Admin->>Infra: Register API app + set tenant/client/issuer env vars
    end
    Admin->>Infra: Schedule org-atlas sync (microsoft_graph / azure_devops / jira)
    Admin->>Infra: Optional CI PR-merge webhook -> POST /api/responsibilities/pr-merge

    Note over User,Atlas: Phase 2 - Daily End-User Usage
    User->>Agent: Configure /mcp URL + Bearer token (or paste token in /ui)
    User->>Agent: "Who owns billing webhooks?"
    Agent->>Atlas: MCP who_owns(query="billing webhooks")
    Atlas-->>Agent: Ranked owners, status, confidence, async prefs, evidence
    Agent-->>User: Answer with owner + contact preference
    User->>Agent: Confirm / flag stale / finish PR work
    Agent->>Atlas: confirm_responsibility / flag_stale / propose_responsibility
    Atlas->>Atlas: Update store + append evidence + sync search index
```

### Responsibilities & Current RBAC Status

- **Admin-only today (CLI / infra level, not exposed over HTTP/MCP):**
  - Schema init, demo seeding, and reindexing (`org-atlas init`, `seed`, `reindex`)
  - Creating, listing, and revoking local tokens (`org-atlas token create|list|revoke`)
  - Running scheduled syncs and deactivating departed users (`org-atlas sync ... --deactivate-missing`)
  - Configuring IdP settings, `ORG_ATLAS_ALLOWED_HOSTS`, `ORG_ATLAS_IDENTITY_MAP`, and database / Managed Identity roles
- **Authenticated users (via MCP, REST, Web UI, or git hooks):**
  - Read: `who_owns`, `get_org_chart`, `get_person_profile`, `list_pending_inferred`, `/api/me`, `/api/stats`, `/api/subjects`
  - Write: `update_my_profile` (scoped to `principal.handle`), `propose_responsibility` (always written as `inferred` with `created_by = principal.handle`), `confirm_responsibility`, and `flag_stale`
- **RBAC note:** `Principal.is_admin` (`"admin" in principal.roles`) is already
  parsed for both `local` (`--admin`) and OIDC/Entra JWTs (`roles`/`groups`),
  but HTTP/MCP endpoints do not enforce `is_admin` yet. Any authenticated user
  can currently call `confirm_responsibility`, `flag_stale`, or propose updates
  for another `person_handle`.
