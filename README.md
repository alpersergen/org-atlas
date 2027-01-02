# Org Atlas

Org Atlas is a self-hostable Python library, CLI, and Model Context Protocol
(MCP) server for finding who owns, maintains, reviews, or knows about a system.
It combines a responsibility registry, hybrid search, an organization chart, and
an append-only evidence log for async team workflows.

> **Alpha software:** The local SQLite workflow is tested end-to-end; cloud
> providers and PostgreSQL are tested against mocks/fakes. Review the
> [security notes](#security-and-deployment) before using real org data.

## Documentation

| Guide | What it covers |
| --- | --- |
| [Architecture & auth](https://github.com/alpersergen/org-atlas/blob/main/docs/architecture.md) | Code layout, setup diagrams per mode, auth providers, admin vs. user flow |
| [Python library usage](https://github.com/alpersergen/org-atlas/blob/main/docs/library-usage.md) | Embedded `OrgAtlasService`, `build_components`, `create_app`, custom connectors & providers |
| [Providers & connectors](https://github.com/alpersergen/org-atlas/blob/main/docs/providers.md) | Azure (Entra, Postgres, AI Search, OpenAI, Graph, ADO), AWS, GCP, PostgreSQL, OIDC, Jira, telemetry |
| [Push triggers](https://github.com/alpersergen/org-atlas/blob/main/docs/push-triggers.md) | CI/CD PR-merge API, git hooks, and agent pre-push hooks |
| [Azure deployment](https://github.com/alpersergen/org-atlas/blob/main/docs/deploy-azure.md) | Container Apps, Managed Identity, Entra-only Postgres, and Bicep templates |

## What it does

- Search responsibilities by keyword and embedding similarity with status,
  confidence, freshness decay, and async contact preferences.
- Browse the organization chart and individual profiles via MCP, REST, CLI, or Web UI.
- Record `inferred` updates with evidence; promote to `verified` or flag `stale`
  without deleting history.
- Sync people and ownership signals from Microsoft Graph, Azure DevOps, Jira, or
  custom connectors.
- Swap storage, search, auth, and embedding backends via `ORG_ATLAS_*` settings
  or Python entry points.

## How it works

```mermaid
flowchart LR
    subgraph Clients
        A[AI agents / IDEs<br/>MCP clients]
        U[Web UI]
        R[Scripts / CI<br/>REST clients]
    end

    subgraph Server["Org Atlas server"]
        AUTH[Auth provider<br/>local / OIDC / Entra ID]
        MCP["/mcp<br/>MCP tools"]
        API["/api<br/>REST"]
        SVC[OrgAtlasService]
    end

    subgraph Backends["Pluggable backends"]
        STORE[(Storage<br/>SQLite / Postgres + pgvector)]
        SEARCH[(Search index<br/>store / Azure AI Search /<br/>OpenSearch / Vertex AI Search)]
        EMB[Embeddings<br/>local / Azure OpenAI /<br/>Bedrock / Vertex AI]
    end

    subgraph Sources["External sources"]
        GRAPH[Microsoft Graph]
        ADO[Azure DevOps]
        JIRA[Jira]
    end

    A --> AUTH
    U --> AUTH
    R --> AUTH
    AUTH --> MCP & API
    MCP & API --> SVC
    SVC --> STORE
    SVC --> SEARCH
    SEARCH --> EMB
    Sources -->|org-atlas sync| SVC
```

The store is the system of record; external search indexes are derived and can
be rebuilt with `org-atlas reindex`. Every responsibility links a person to a
subject (`owns`, `maintains`, `reviews`, `knows`, or `escalation`) and moves
between `inferred`, `verified`, and `stale` while keeping its full evidence log.

## Installation

Requires Python **3.11+**.

```bash
# As a Python library
uv add org-atlas

# As a standalone CLI tool
uv tool install org-atlas

# From source
uv sync --all-extras
```

Add provider extras as needed (for example `"org-atlas[postgres,oidc,azure]"` or
`[aws]`, `[gcp]`, `[otel]`, `[azure-monitor]`). See the
[Python library usage guide](https://github.com/alpersergen/org-atlas/blob/main/docs/library-usage.md)
for embedding Org Atlas directly in Python code.

## Local quickstart

Run the interactive setup wizard for any stack (`local`, `azure-postgres`,
`azure-sql`, `aws`, `gcp`, or `oidc`):

```bash
org-atlas setup
```

Or run the manual local commands (defaults use SQLite at `./data/org_atlas.db`,
local embeddings, and bearer-token auth; in a source checkout, prefix commands
with `uv run`):

```bash
org-atlas seed                                          # or `org-atlas init` for empty DB
org-atlas token create --handle alex --label "My IDE"   # token is printed once
org-atlas serve                                         # http://127.0.0.1:8765
```

- Web UI: [http://127.0.0.1:8765/ui](http://127.0.0.1:8765/ui) (paste token, search `auth-service`)
- Health check (public): [http://127.0.0.1:8765/health](http://127.0.0.1:8765/health)
- OpenAPI docs (public): [http://127.0.0.1:8765/docs](http://127.0.0.1:8765/docs)
- CLI queries: `org-atlas search "auth-service"`, `org-atlas org-chart`

## MCP & HTTP API

Connect MCP clients via **Streamable HTTP** to `http://127.0.0.1:8765/mcp` with
`Authorization: Bearer <token>`. See
[`plugins/org-atlas`](https://github.com/alpersergen/org-atlas/tree/main/plugins/org-atlas)
for an example client bundle (included in git/sdist, not the wheel).

| MCP Tool | Purpose |
| --- | --- |
| `who_owns` | Hybrid search for people associated with a topic (optional `relation` filter) |
| `who_grants_access` | Find who holds access controls or approves requests (`grants_access`) |
| `get_decisions` / `record_decision` | Search or record structured ADRs (Context, Decision, Consequences) |
| `get_system_interactions` / `propose_interaction` | Inspect upstream/downstream topology and blast radius with owners |
| `get_org_chart` / `get_person_profile` | Browse reporting structure and profiles |
| `propose_responsibility` | Record an `inferred` edge with evidence |
| `confirm_responsibility` | Promote an entry to `verified` |
| `flag_stale` | Mark an entry as `stale` (preserves history) |
| `update_my_profile` | Update the caller's profile and async preferences |
| `list_pending_inferred` | List entries awaiting review |

REST endpoints use the same bearer token:

```bash
curl -H "Authorization: Bearer YOUR_TOKEN" "http://127.0.0.1:8765/api/search?q=auth-service"
```

Key routes: `/api/me`, `/api/org-chart`, `/api/people`, `/api/people/{handle}`,
`/api/responsibilities` (`GET`/`POST`), `/api/responsibilities/pr-merge`,
`/api/decisions`, `/api/interactions`, `/api/subjects/{slug}/topology`, and
`/api/sync/azure_devops` (Entra ID On-Behalf-Of sync).
Run `org-atlas scan [repo]` to scan local ADRs, `.org-atlas.json`, and internal dependencies.
For CI/CD, git hooks, and agent pre-push hooks, see the
[push triggers guide](https://github.com/alpersergen/org-atlas/blob/main/docs/push-triggers.md).

## Providers & connectors

Settings use `ORG_ATLAS_` env vars or `.env` (see
[`.env.example`](https://github.com/alpersergen/org-atlas/blob/main/.env.example)):

| Layer | Selector | Built-in values |
| --- | --- | --- |
| Auth | `ORG_ATLAS_AUTH_PROVIDER` | `local` (default), `oidc`, `azure_entra`, `aws_cognito`, `gcp_identity` |
| Storage | `ORG_ATLAS_STORAGE_PROVIDER` | `sqlite` (default), `postgres`, `azure_sql` |
| Search | `ORG_ATLAS_SEARCH_PROVIDER` | `store` (default), `azure_ai_search`, `aws_opensearch`, `gcp_vertex_search` |
| Embeddings | `ORG_ATLAS_EMBEDDING_PROVIDER` | `local` (default), `azure_openai`, `aws_bedrock`, `gcp_vertex` |

Built-in sync connectors: `microsoft_graph`, `azure_entra_access`, `azure_rbac`, `azure_devops`, `jira`
(`org-atlas sync <connector> --dry-run`). Run `org-atlas providers` to list
all discovered entry points. See the
[providers & connectors guide](https://github.com/alpersergen/org-atlas/blob/main/docs/providers.md)
for Python and env examples covering **Azure**, **AWS**, **GCP**,
**PostgreSQL + pgvector**, **generic OIDC**, **Jira**, and **OpenTelemetry / Azure Monitor**.

## Docker & Azure deployment

```bash
docker build -t org-atlas .
docker run -p 8765:8765 -v org-atlas-data:/data org-atlas
```

For Azure Container Apps with Managed Identity, Entra-only PostgreSQL, AI Search,
scheduled sync jobs, and Application Insights, see the
[Azure deployment guide](https://github.com/alpersergen/org-atlas/blob/main/docs/deploy-azure.md)
and [`deploy/azure/main.bicep`](https://github.com/alpersergen/org-atlas/blob/main/deploy/azure/main.bicep).

## Security and deployment

- Binds to `127.0.0.1` by default; configure TLS, access controls, and
  `ORG_ATLAS_ALLOWED_HOSTS` before exposing it remotely.
- Local tokens grant access to data endpoints; confirm/stale operations are not
  role-restricted yet (see [architecture & auth](https://github.com/alpersergen/org-atlas/blob/main/docs/architecture.md#admin-setup-vs-end-user-usage)).
- `--allow-anonymous` is for local development only.
- OIDC requires `ORG_ATLAS_OIDC_AUDIENCE` by default (only set
  `ORG_ATLAS_OIDC_ALLOW_MISSING_AUDIENCE=true` intentionally).
- Treat evidence, profiles, tokens, DB files, and search indexes as sensitive.

## Development

```bash
uv sync --all-extras
uv run ty check
uv run ruff check src tests
uv run pytest -v
uv build
uv run python scripts/release.py current --dry-run  # or patch | minor | major | X.Y.Z
```

## License

[MIT](https://github.com/alpersergen/org-atlas/blob/main/LICENSE).
