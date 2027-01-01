# Org Atlas

Org Atlas is a self-hostable Python package and Model Context Protocol (MCP)
server for finding who owns, maintains, reviews, or knows about a system.
It combines a responsibility registry, search, an organization chart, and an
evidence log so teams and their agents can find the right person asynchronously.

> **Alpha software:** The local SQLite workflow is tested, but cloud providers
> and PostgreSQL have not yet been validated against live services. Review the
> [security and deployment notes](#security-and-deployment) before using real
> organizational data.

## What it does

- Search responsibilities by keyword and embedding similarity, including status,
  confidence, freshness, and contact preferences.
- Browse an organization chart and individual profiles.
- Let MCP clients propose responsibility updates as `inferred` and attach evidence.
- Confirm or flag responsibilities as stale without deleting their history.
- Run locally with SQLite or configure separate storage, search, authentication,
  and embedding providers.

An inferred result is a lead, not proof of ownership. Agents can submit updates
through MCP, but your client and its instructions determine when those tools run.

## How it works

```mermaid
flowchart LR
    subgraph Clients
        A[AI agents / IDEs<br/>MCP clients]
        U[Web UI]
        R[Scripts<br/>REST clients]
    end

    subgraph Server["Org Atlas server"]
        AUTH[Auth provider<br/>local tokens / OIDC / Entra ID]
        MCP["/mcp<br/>MCP tools"]
        API["/api<br/>REST"]
        SVC[Service layer]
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

The store is the system of record. The search index is derived from it and can
be rebuilt at any time with `org-atlas reindex`.

Every responsibility links a person to a subject (`owns`, `maintains`,
`reviews`, `knows`, or `escalation`) and moves through these statuses:

```mermaid
stateDiagram-v2
    direction LR
    [*] --> inferred: propose_responsibility<br/>(agent or connector)
    inferred --> verified: confirm_responsibility
    inferred --> stale: flag_stale
    verified --> stale: flag_stale
    stale --> verified: confirm_responsibility
```

Each change keeps its evidence, so history is never deleted.

### Asking a question

When someone asks their AI assistant who to talk to, the assistant calls the
`who_owns` MCP tool. Org Atlas retrieves ranked people and evidence, and the
assistant writes the answer from that data:

```mermaid
sequenceDiagram
    autonumber
    actor User
    participant Agent as AI assistant<br/>(MCP client)
    participant Atlas as Org Atlas<br/>/mcp
    participant Emb as Embeddings
    participant Index as Search index
    participant Store as Store

    User->>Agent: "Who owns the billing webhooks?"
    Agent->>Atlas: who_owns(query="billing webhooks")<br/>Authorization: Bearer token
    Atlas->>Atlas: Authenticate caller
    alt Client-side embeddings
        Atlas->>Emb: Embed query
        Emb-->>Atlas: Query vector
        Atlas->>Index: Hybrid search (keywords + vector)
    else Azure AI Search integrated vectorization
        Atlas->>Index: Hybrid search (keywords + query text)
        Index->>Emb: Embed query (Azure OpenAI vectorizer)
    end
    Index-->>Atlas: Ranked responsibilities
    Atlas->>Store: Load person profiles
    Store-->>Atlas: Name, role, team, timezone, contact preferences
    Atlas->>Atlas: Apply freshness decay and stale flags
    Atlas-->>Agent: Results with score, relation, status,<br/>confidence, evidence summary
    Agent-->>User: "Maya (Payments) owns it - verified.<br/>Deniz maintains it - inferred from PRs."

    opt User knows better
        User->>Agent: "Deniz is the real owner now"
        Agent->>Atlas: confirm_responsibility / flag_stale /<br/>propose_responsibility
        Atlas->>Store: Update status + append evidence
        Atlas->>Index: Re-index responsibility
    end
```

Org Atlas does the retrieval, and your assistant's model writes the final
answer. Org Atlas itself never calls a chat model. With the default `store`
search provider, the store (SQLite FTS5 or Postgres full-text search and
pgvector) also acts as the search index.

## Requirements and installation

Python **3.11 or newer** and [uv](https://docs.astral.sh/uv/) are required.
Install the `org-atlas` command-line tool:

```bash
uv tool install org-atlas
```

To add it to an existing uv project instead, run `uv add org-atlas`. To try it
without installing, use `uvx org-atlas --help`.

For a source checkout:

```bash
uv sync
uv run org-atlas --help
```

The commands below assume `org-atlas` is on your `PATH` (from
`uv tool install`). In a source checkout, prefix them with `uv run`.

## Quickstart

The default setup uses a local SQLite database at `./data/org_atlas.db`, local
embeddings, and bearer-token authentication. The path is relative to the
directory where you run the command.

1. Add sample data to a new local database:

   ```bash
   org-atlas seed
   ```

   This writes demo people and responsibilities to the configured store. To
   start empty instead, run `org-atlas init`. Do not seed an existing
   production database.

2. Create a token for the demo user Alex:

   ```bash
   org-atlas token create --handle alex --label "My IDE"
   ```

   Save the printed token securely: it is shown only once. Manage tokens with
   `org-atlas token list` and `org-atlas token revoke TOKEN_ID`.

3. Start the server:

   ```bash
   org-atlas serve
   ```

4. Open [http://127.0.0.1:8765/ui](http://127.0.0.1:8765/ui), enter the
   token in the token bar, and search for `auth-service`. The UI stores the
   token in your browser's local storage; use its **Clear** button to remove it.
   The unauthenticated health endpoint is at
   [http://127.0.0.1:8765/health](http://127.0.0.1:8765/health).

You can also query the configured store without starting the server:

```bash
org-atlas search "auth-service"
org-atlas org-chart
```

## Connect an MCP client

Configure your MCP client to use **Streamable HTTP**, the endpoint
`http://127.0.0.1:8765/mcp`, and the HTTP header
`Authorization: Bearer <your-token>`. Configuration syntax varies by client;
the [Antigravity plugin bundle](https://github.com/alpersergen/org-atlas/tree/main/plugins/org-atlas)
contains an example. It is included in the repository and source distribution,
not the Python wheel. Keep tokens out of committed configuration files.

The server exposes these MCP tools:

| Tool | Purpose |
| --- | --- |
| `who_owns` | Search for people associated with a topic. |
| `get_org_chart` / `get_person_profile` | Browse the reporting structure and profiles. |
| `propose_responsibility` | Record an inferred responsibility and supporting evidence. |
| `confirm_responsibility` | Mark a responsibility as verified. |
| `flag_stale` | Mark a responsibility as outdated. |
| `update_my_profile` | Update the authenticated caller's profile. |
| `list_pending_inferred` | List responsibilities awaiting review. |

Use concise summaries and non-sensitive references; do not submit credentials,
raw source code, or private customer information.

## HTTP API

The UI, `/health`, and API documentation at `/docs` are public. MCP and REST
data endpoints require authentication by default. REST requests use the same
bearer token as MCP, for example:

```bash
curl -H "Authorization: Bearer YOUR_TOKEN" "http://127.0.0.1:8765/api/search?q=auth-service"
```

Other endpoints include `/api/me`, `/api/org-chart`, `/api/people`,
`/api/people/{handle}`, and `/api/responsibilities` (`GET` and `POST`, plus
`POST /api/responsibilities/pr-merge` for CI/CD pipelines). See `/docs` on
your running server for parameters and response schemas. Avoid putting real
tokens in shell history or shared scripts.

### Push triggers (optional)

To keep ownership fresh automatically alongside scheduled syncs, Org Atlas
supports three opt-in push workflows (every update is stored as `inferred` with
a visible `source` label and deduplicated on `(source, reference_ref)`):

1. **CI/CD PR-merge REST API** (`ci:pr_merge`) — `POST /api/responsibilities`
   and `POST /api/responsibilities/pr-merge`.
2. **Git pre-commit / pre-push hooks** (`git_hook:pre_commit`,
   `git_hook:pre_push`) — `org-atlas hook install|submit|uninstall` and
   `.pre-commit-hooks.yaml` (fail-open by default).
3. **Agent pre-push summary hook** (`agent_pre_push`) — opt-in
   `plugins/org-atlas/hooks.json` that prompts your agent to log a concise,
   secret-free summary before `git push`.

See the [push triggers guide](https://github.com/alpersergen/org-atlas/blob/main/docs/push-triggers.md)
for GitHub Actions, Azure Pipelines, `pre-commit`, Antigravity, and Claude Code
examples.

## Configuration and providers

Settings use `ORG_ATLAS_` environment variables or a `.env` file in the
working directory. See the [example configuration](https://github.com/alpersergen/org-atlas/blob/main/.env.example)
for the complete sample; keep real credentials in your environment or a
protected `.env`, not in version control.

| Layer | Selector | Built-in values |
| --- | --- | --- |
| Authentication | `ORG_ATLAS_AUTH_PROVIDER` | `local` (default), `oidc`, `azure_entra`, `aws_cognito`, `gcp_identity` |
| Storage | `ORG_ATLAS_STORAGE_PROVIDER` | `sqlite` (default), `postgres` |
| Search | `ORG_ATLAS_SEARCH_PROVIDER` | `store` (default), `azure_ai_search`, `aws_opensearch`, `gcp_vertex_search` |
| Embeddings | `ORG_ATLAS_EMBEDDING_PROVIDER` | `local` (default), `azure_openai`, `aws_bedrock`, `gcp_vertex` |

Install optional provider dependencies as needed:

```bash
uv tool install "org-atlas[postgres]"
uv tool install "org-atlas[oidc,azure]"
uv tool install "org-atlas[oidc,aws]"
uv tool install "org-atlas[oidc,gcp]"
uv tool install "org-atlas[azure-monitor]"   # or [otel]
```

Combine extras in a single install, for example
`uv tool install "org-atlas[postgres,oidc,azure]"`. Add `--force` to reinstall
with different extras. In a uv project, use `uv add "org-atlas[postgres]"`, and
in a source checkout use `uv sync --extra postgres`.

These are alternatives, not requirements for local SQLite. Each provider also
requires the relevant settings and external infrastructure. Provider
implementations are tested with fakes or mocks; validate them with your own
services before deployment.

To select an external search provider, configure it and then run
`org-atlas reindex` to create/ensure its index and backfill existing
responsibilities. Subsequent service-mediated responsibility and profile
updates are sent to the configured index, but the store and external index
are separate writes: an indexing failure can leave them out of sync. Reindex
as needed. `org-atlas providers` lists discovered providers; third-party
implementations can register the `org_atlas.auth`, `org_atlas.storage`,
`org_atlas.search`, `org_atlas.embeddings`, or `org_atlas.connectors` Python
entry-point groups.

### Azure Database for PostgreSQL (passwordless)

Use a Microsoft Entra ID token instead of a password, for example from a
Managed Identity or `az login`. Install `org-atlas[postgres,azure]`, put the
Entra principal name in the DSN, and enable token auth:

```bash
ORG_ATLAS_STORAGE_PROVIDER=postgres
ORG_ATLAS_POSTGRES_DSN="host=myserver.postgres.database.azure.com dbname=org_atlas user=org-atlas-identity"
ORG_ATLAS_POSTGRES_USE_ENTRA_AUTH=true
# Optional; defaults to "require" when Entra auth is enabled
ORG_ATLAS_POSTGRES_SSLMODE=verify-full
```

A token is fetched for the scope
`https://ossrdbms-aad.database.windows.net/.default` whenever a connection
opens. If the connection drops, a new token is fetched on reconnect.

## Syncing from external systems

Connectors pull people and ownership signals from other systems. Run them on a
schedule, such as a cron job or Container Apps Job:

```bash
org-atlas sync microsoft_graph --dry-run      # preview changes
org-atlas sync microsoft_graph                # apply
org-atlas sync microsoft_graph --deactivate-missing
```

```mermaid
flowchart LR
    SRC[Source system<br/>Graph / Azure DevOps / Jira] --> CONN[Connector]
    CONN -->|people| DIFF{Changed?}
    DIFF -->|yes| UP[Upsert person]
    DIFF -->|no| SKIP1[Skip]
    CONN -->|ownership signals| ID{Identity<br/>resolved?}
    ID -->|no| WARN[Warning in sync report]
    ID -->|yes| SEEN{Source reference<br/>already ingested?}
    SEEN -->|yes| SKIP2[Skip]
    SEEN -->|no| PROP[Propose as inferred<br/>+ evidence]
    UP & PROP --> STORE[(Store + search index)]
```

Sync rules:

- People are matched by handle. The source writes only the fields it provides,
  and people with no changes are skipped.
- Ownership signals are always recorded as `inferred`. Each source reference
  is ingested only once, so repeated runs are safe. Verified responsibilities
  keep their status and summary.
- `--deactivate-missing` only deactivates email-style handles in the domains
  the source returned. Locally created handles are never touched.

**Microsoft Graph (`microsoft_graph`)** syncs the Entra ID / Microsoft 365 org
chart. Each person's handle is their lowercase UPN, and the connector syncs
`displayName`, `mail`, `jobTitle` → role, `department` → team, `manager`,
`accountEnabled` → active, and optionally the mailbox time zone. Install
`org-atlas[azure]` and grant the app or Managed Identity the Graph application
permission `User.Read.All`. Timezone sync also needs `MailboxSettings.Read`.

| Setting | Default | Purpose |
| --- | --- | --- |
| `ORG_ATLAS_AZURE_GRAPH_ACCESS_TOKEN` | unset | Optional static token; otherwise `DefaultAzureCredential` |
| `ORG_ATLAS_AZURE_GRAPH_ENDPOINT` | `https://graph.microsoft.com/v1.0` | National clouds use their Graph endpoint |
| `ORG_ATLAS_AZURE_GRAPH_INCLUDE_GUESTS` | `false` | Include B2B guest accounts |
| `ORG_ATLAS_AZURE_GRAPH_INCLUDE_TIMEZONE` | `false` | One extra call per user to read the mailbox time zone (Windows time zone names) |

A manager removed in Entra ID is not cleared in Org Atlas yet. Sync only
writes values the source provides.

**Azure DevOps (`azure_devops`)** adds inferred ownership signals from Azure
Repos and Boards, similar to GitHub `CODEOWNERS`:

| Signal | Relation | Subject |
| --- | --- | --- |
| `CODEOWNERS` (`/`, `/.azuredevops/`, `/.github/`, `/docs/`) root rule `*` | `owns` (0.75) | repository |
| Other `CODEOWNERS` rules | `maintains` | repository |
| Completed PR author | `maintains` | repository |
| PR reviewer who approved (vote 5 or 10) | `reviews` | repository |
| Work item assignee (WIQL) | `knows` | area path (domain) |

Authenticate with `ORG_ATLAS_AZURE_DEVOPS_PAT`, or omit it to use
`DefaultAzureCredential` (`org-atlas[azure]`). With a Managed Identity, add the
identity as a user in the Azure DevOps organization.

| Setting | Default | Purpose |
| --- | --- | --- |
| `ORG_ATLAS_AZURE_DEVOPS_ORG_URL` | unset | For example, `https://dev.azure.com/contoso` |
| `ORG_ATLAS_AZURE_DEVOPS_PROJECTS` | all | Comma-separated project names |
| `ORG_ATLAS_AZURE_DEVOPS_DAYS` | `90` | How far back to read completed PRs and changed work items |
| `ORG_ATLAS_AZURE_DEVOPS_INCLUDE_WORK_ITEMS` | `true` | Also read Boards work items |
| `ORG_ATLAS_AZURE_DEVOPS_WIQL` | recent assigned items | Custom WIQL query |
| `ORG_ATLAS_AZURE_DEVOPS_MAX_ITEMS` | `1000` | Cap on PRs and work items per project |

**Jira (`jira`)** supports Jira Cloud (REST v3, the default) and Jira Data
Center/Server (set `ORG_ATLAS_JIRA_API_VERSION=2`). The project lead `owns` the
project, a component lead `maintains` the component, and the assignee of a
recently updated issue `knows` its components (or the project if the issue has
none).

| Setting | Default | Purpose |
| --- | --- | --- |
| `ORG_ATLAS_JIRA_BASE_URL` | unset | For example, `https://corp.atlassian.net` |
| `ORG_ATLAS_JIRA_EMAIL` + `ORG_ATLAS_JIRA_API_TOKEN` | unset | Jira Cloud basic auth |
| `ORG_ATLAS_JIRA_BEARER_TOKEN` | unset | Data Center/Server personal access token |
| `ORG_ATLAS_JIRA_PROJECTS` | all | Comma-separated project keys |
| `ORG_ATLAS_JIRA_JQL` | `updated >= -30d ORDER BY updated DESC` | Which issues to read |
| `ORG_ATLAS_JIRA_MAX_ISSUES` | `1000` | Cap on issues per run |

**Identity mapping.** Connectors resolve people by email. When a source hides
emails, as Jira Cloud often does, or uses other IDs (Azure DevOps on-prem
`DOMAIN\user` names, team handles), map them explicitly:

```bash
ORG_ATLAS_IDENTITY_MAP='{"5b10ac8d82e05b22cc7d4ef5": "deniz@corp.com", "CONTOSO\\maya": "maya@corp.com"}'
```

Identities that cannot be resolved are skipped and listed as warnings in the
sync output (use `-v` to see all of them).

### Azure-native retrieval

For Azure, use **Azure AI Search** (`ORG_ATLAS_SEARCH_PROVIDER=azure_ai_search`)
with **Azure OpenAI** embeddings (`ORG_ATLAS_EMBEDDING_PROVIDER=azure_openai`).
Queries are hybrid (BM25 + vectors) and use the semantic ranker when
`ORG_ATLAS_AZURE_SEARCH_SEMANTIC_CONFIG` is set. If the ranker is unavailable on
your tier, Org Atlas falls back to non-semantic queries. Without API keys, both
services use `DefaultAzureCredential`.

Set `ORG_ATLAS_AZURE_SEARCH_INTEGRATED_VECTORIZATION=true` to add an Azure
OpenAI vectorizer to the index. Azure AI Search then embeds query text itself.
Documents are still embedded by Org Atlas with the same deployment
(`ORG_ATLAS_AZURE_OPENAI_EMBEDDING_DEPLOYMENT` and
`ORG_ATLAS_AZURE_OPENAI_EMBEDDING_MODEL`). Without an API key, the search
service's managed identity needs the **Cognitive Services OpenAI User** role on
the Azure OpenAI resource. Run `org-atlas reindex` after changing index
settings.

### Telemetry (OpenTelemetry / Azure Monitor)

```bash
uv tool install "org-atlas[azure-monitor]"   # or org-atlas[otel] for any OTLP backend
ORG_ATLAS_TELEMETRY_EXPORTER=azure_monitor
APPLICATIONINSIGHTS_CONNECTION_STRING="InstrumentationKey=...;IngestionEndpoint=..."
# or: ORG_ATLAS_TELEMETRY_EXPORTER=otlp with the standard OTEL_EXPORTER_OTLP_* variables
```

The server then exports a span for each MCP tool call, plus these metrics:
`org_atlas.mcp.tool.duration` (ms, by `tool` and `outcome`),
`org_atlas.auth.failures` (by `provider` and `reason`), and
`org_atlas.search.sync_errors` (failed writes from the store to the search
index). Telemetry is off by default.

### Docker and Azure deployment

The repository includes a multi-stage [`Dockerfile`](https://github.com/alpersergen/org-atlas/blob/main/Dockerfile)
that runs as a non-root user with a `/health` check. Its entry point is
`org-atlas`, so the same image runs `serve` (the default) or `sync <connector>`:

```bash
docker build -t org-atlas .
docker run -p 8765:8765 -v org-atlas-data:/data org-atlas
```

For Azure Container Apps with a Managed Identity, Entra-only PostgreSQL and
pgvector, scheduled sync jobs, Application Insights, and optional AI Search and
Azure OpenAI role assignments, see the
[Azure deployment guide](https://github.com/alpersergen/org-atlas/blob/main/docs/deploy-azure.md)
and [`deploy/azure/main.bicep`](https://github.com/alpersergen/org-atlas/blob/main/deploy/azure/main.bicep).

```mermaid
flowchart LR
    CLIENT[MCP clients<br/>with Entra ID tokens] -->|HTTPS| APP

    subgraph ACA["Azure Container Apps environment"]
        APP[Org Atlas app<br/>org-atlas serve]
        JOBS[Scheduled jobs<br/>org-atlas sync ...]
    end

    MI{{User-assigned<br/>Managed Identity}}
    APP -.uses.-> MI
    JOBS -.uses.-> MI

    MI -->|Entra token auth| PG[(PostgreSQL Flexible Server<br/>+ pgvector)]
    MI -->|optional| AIS[(Azure AI Search)]
    MI -->|optional| AOAI[Azure OpenAI]
    MI -->|User.Read.All| GRAPH[Microsoft Graph]
    MI -->|optional| ADO[Azure DevOps]
    AIS -.integrated vectorizer.-> AOAI
    APP -->|OpenTelemetry| AI[Application Insights]
```

## Security and deployment

- The server binds to `127.0.0.1` by default. Configure appropriate transport
  security, access controls, and network protections before exposing it.
- Local tokens grant access to data endpoints. Current confirmation and stale
  operations are not restricted to managers or owners by role.
- `--allow-anonymous` is for local development only and must not be used in
  production.
- OIDC audience verification requires `ORG_ATLAS_OIDC_AUDIENCE` (or the
  provider's client ID) by default; only set
  `ORG_ATLAS_OIDC_ALLOW_MISSING_AUDIENCE=true` if you intentionally want to
  disable audience verification.
- Treat evidence, profile information, tokens, database files, and external
  search indexes as potentially sensitive. Protect and back up your data.

## Development

From a source checkout with [uv](https://docs.astral.sh/uv/) installed:

```bash
uv sync --extra dev
uv run pytest -v
uv build
```

The test suite includes local SQLite and MCP/HTTP tests. Cloud and PostgreSQL
tests use mocked or fake clients, not live integrations.

## License

[MIT](https://github.com/alpersergen/org-atlas/blob/main/LICENSE).
