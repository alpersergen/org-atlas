# Providers & Connectors Guide

Library and configuration reference for every built-in cloud provider, database
backend, connector, and telemetry exporter in `org-atlas`. For core local
library patterns (`SQLiteOrgStore`, `OrgAtlasService`, custom providers), see
the [Python library usage guide](./library-usage.md). For code structure,
deployment diagrams, and auth flows, see the
[architecture & auth guide](./architecture.md).

## Contents

- [Azure (Full Stack)](#azure-full-stack)
- [AWS (Cognito, OpenSearch, Bedrock)](#aws-cognito-opensearch-bedrock)
- [GCP (Identity Platform, Vertex AI)](#gcp-identity-platform-vertex-ai)
- [PostgreSQL + pgvector](#postgresql--pgvector)
- [Generic OIDC & Jira Connector](#generic-oidc--jira-connector)
- [Telemetry (OpenTelemetry & Azure Monitor)](#telemetry-opentelemetry--azure-monitor)

> **Validation note:** Cloud and PostgreSQL providers are tested against fake
> or mocked clients in CI. Validate credentials, roles, and indexes against
> your own live services before production rollout.

## How Storage, Search, and Embeddings Interact

When `ORG_ATLAS_SEARCH_PROVIDER=store` (default), the SQL store computes and
stores embeddings for hybrid search. When you configure an **external** search
provider (`azure_ai_search`, `aws_opensearch`, or `gcp_vertex_search`), all 3
SQL stores automatically **skip computing and storing embeddings** (`embedding =
NULL`), so SQL stays purely relational and paid embedding APIs are never called
twice.

### Storage backends (`ORG_ATLAS_STORAGE_PROVIDER`)

| Provider | Native embedding column (when `search_provider="store"`) | Keyword & vector execution | Auth model | Best fit |
| --- | --- | --- | --- | --- |
| `sqlite` | Packed float32 `BLOB` | SQLite FTS5 + Python cosine | Local file | Single-node / dev / <1,000 people |
| `postgres` | `pgvector` `vector(N)` + HNSW index | In-DB `tsvector` + `<=>` cosine | DSN password or Entra ID token | Default cloud store; portable across clouds |
| `azure_sql` | Packed float32 `VARBINARY(MAX)` | Keyword overlap + Python cosine | ODBC string or Entra ID token (`SQL_COPT_SS_ACCESS_TOKEN`) | Existing Azure SQL / MSSQL environments |

### Search backends (`ORG_ATLAS_SEARCH_PROVIDER`)

| Provider | Where vectors live | Write-time embedding | Query-time embedding | Ranking & extras |
| --- | --- | --- | --- | --- |
| `store` | Inside SQL store | Store calls `embedder` once | Store calls `embedder` once | Hybrid keyword + vector + freshness/status/relation weights |
| `azure_ai_search` | Azure AI Search `summary_vector` (HNSW) | `AzureAISearchIndex` calls `embedder` (SQL store skips) | Client-side `embedder`, or server-side when `integrated_vectorization=True` | BM25 + vector + optional semantic ranker (auto-fallback) |
| `aws_opensearch` | OpenSearch `knn_vector` (HNSW) | `AwsOpenSearchIndex` calls `embedder` (SQL store skips) | `AwsOpenSearchIndex` calls `embedder` | `multi_match` + k-NN hybrid DSL |
| `gcp_vertex_search` | Discovery Engine data store | None client-side (Vertex indexes `search_text`; SQL store skips) | None client-side (server-side expansion) | Vertex relevance score + auto query expansion/spell check |

### Embedding providers (`ORG_ATLAS_EMBEDDING_PROVIDER`)

| Provider | Auth | Batching | Dimension control | Notes |
| --- | --- | --- | --- | --- |
| `local` | None | Per-item hashing | `embedding_dimensions` (default `256`) | Zero-cost default; sufficient when using `gcp_vertex_search` |
| `azure_openai` | API key or `DefaultAzureCredential` | Batched (`azure_openai_batch_size`, default `64`) | `embedding_dimensions` (toggle with `azure_openai_send_dimensions`) | Supports classic deployment URL and v1 endpoint (`azure_openai_use_v1_endpoint`) |
| `aws_bedrock` | `boto3` IAM chain | Sequential (`invoke_model`) | `embedding_dimensions` (for Titan v2) | Inject custom `bedrock_client=` for tests |
| `gcp_vertex` | `gcp_access_token` or ADC (`google-auth`) | Single `:predict` request | `outputDimensionality` from `embedding_dimensions` | Used when pairing with a non-Vertex index or SQL store |

---

## Azure (Full Stack)

Install the Azure, PostgreSQL, OIDC, and Azure Monitor extras:

```bash
uv add "org-atlas[postgres,oidc,azure,azure-monitor]"
```

Without API keys or static tokens, Azure services authenticate via
`DefaultAzureCredential` (Managed Identity, Workload Identity, or `az login`).

### Config-driven stack (`build_components` / `create_app`)

```python
from org_atlas.config import Settings
from org_atlas.server.app import build_components
from org_atlas.service import OrgAtlasService

settings = Settings(
    # Auth: Microsoft Entra ID (Azure AD)
    auth_provider="azure_entra",
    azure_tenant_id="<tenant-id>",
    azure_client_id="<api-app-client-id>",
    # Storage: Azure Database for PostgreSQL (passwordless Entra token auth)
    storage_provider="postgres",
    postgres_dsn="host=myserver.postgres.database.azure.com dbname=org_atlas user=<managed-identity-name>",
    postgres_use_entra_auth=True,
    postgres_sslmode="verify-full",
    # Embeddings: Azure OpenAI
    embedding_provider="azure_openai",
    azure_openai_endpoint="https://<resource>.openai.azure.com",
    azure_openai_embedding_deployment="text-embedding-3-small",
    azure_openai_embedding_model="text-embedding-3-small",
    # Search: Azure AI Search (hybrid + semantic ranker + optional integrated vectorization)
    search_provider="azure_ai_search",
    azure_search_endpoint="https://<service>.search.windows.net",
    azure_search_index_name="org-atlas-responsibilities",
    azure_search_integrated_vectorization=True,
    _env_file=None,
)

cfg, store, search_index, auth_provider, embedder = build_components(settings)
service = OrgAtlasService(store, search_index)

try:
    indexed = service.reindex_all(ensure_index=True)
    hits = service.search_owners("billing webhooks", limit=5)
finally:
    store.close()
```

Notes:

- With `azure_search_integrated_vectorization=True`, Azure AI Search embeds
  query text server-side using the same Azure OpenAI deployment. Without an
  Azure OpenAI API key, the search service's managed identity needs the
  **Cognitive Services OpenAI User** role on the Azure OpenAI resource.
- If the semantic ranker is unavailable on your tier and
  `azure_search_semantic_fallback=True` (default), queries fall back to plain
  hybrid search automatically.
- External search writes are separate from store writes: if indexing fails
  after a store write, call `service.reindex_all()` (or `org-atlas reindex`) to
  resync.

### Direct provider instantiation (explicit `httpx.Client` lifecycle)

```python
import httpx

from org_atlas.auth.oidc import AzureEntraAuthProvider
from org_atlas.config import Settings
from org_atlas.embeddings.azure_openai import AzureOpenAIEmbeddingProvider
from org_atlas.search.azure_ai_search import AzureAISearchIndex
from org_atlas.service import OrgAtlasService
from org_atlas.storage.postgres import PostgresOrgStore

settings = Settings(
    azure_tenant_id="<tenant-id>",
    azure_client_id="<api-app-client-id>",
    postgres_dsn="host=myserver.postgres.database.azure.com dbname=org_atlas user=<identity>",
    postgres_use_entra_auth=True,
    azure_openai_endpoint="https://<resource>.openai.azure.com",
    azure_search_endpoint="https://<service>.search.windows.net",
    _env_file=None,
)

with httpx.Client(timeout=20.0) as http_client:
    auth = AzureEntraAuthProvider(settings)
    embedder = AzureOpenAIEmbeddingProvider(settings, http_client=http_client)
    store = PostgresOrgStore(settings=settings, embedder=embedder)
    search_index = AzureAISearchIndex(
        settings=settings,
        store=store,
        embedder=embedder,
        http_client=http_client,
    )
    service = OrgAtlasService(store, search_index)
    try:
        hits = service.search_owners("auth service")
    finally:
        store.close()
```

### Azure connectors (`MicrosoftGraphConnector`, `AzureDevOpsConnector`)

Run connectors programmatically with `run_sync` (or via `org-atlas sync <name>`):

```python
import httpx

from org_atlas.config import Settings
from org_atlas.connectors.azure_devops import AzureDevOpsConnector
from org_atlas.connectors.microsoft_graph import MicrosoftGraphConnector
from org_atlas.connectors.sync import run_sync

settings = Settings(
    azure_devops_org_url="https://dev.azure.com/contoso",
    azure_devops_projects=["Platform"],
    azure_graph_include_guests=False,
    azure_graph_include_timezone=False,
    _env_file=None,
)

with httpx.Client(timeout=30.0) as http_client:
    graph_report = run_sync(service, MicrosoftGraphConnector(settings, http_client=http_client))
    ado_report = run_sync(service, AzureDevOpsConnector(settings, http_client=http_client))
```

**Microsoft Graph (`microsoft_graph`)** syncs Entra ID users (`displayName`,
`mail`, `jobTitle` -> role, `department` -> team, `manager`, `accountEnabled`
-> active, and optional mailbox timezone). Grant `User.Read.All` (plus
`MailboxSettings.Read` when `azure_graph_include_timezone=True`). A manager
removed in Entra ID is not cleared in Org Atlas because sync only writes
fields the source provides.

| Setting | Env var | Default | Purpose |
| --- | --- | --- | --- |
| `azure_graph_access_token` | `ORG_ATLAS_AZURE_GRAPH_ACCESS_TOKEN` | unset | Optional static token; otherwise `DefaultAzureCredential` |
| `azure_graph_endpoint` | `ORG_ATLAS_AZURE_GRAPH_ENDPOINT` | `https://graph.microsoft.com/v1.0` | National clouds use their Graph endpoint |
| `azure_graph_include_guests` | `ORG_ATLAS_AZURE_GRAPH_INCLUDE_GUESTS` | `false` | Include B2B guest accounts |
| `azure_graph_include_timezone` | `ORG_ATLAS_AZURE_GRAPH_INCLUDE_TIMEZONE` | `false` | Extra call per user for mailbox timezone |

**Azure DevOps (`azure_devops`)** infers ownership from Repos and Boards:

| Signal | Relation | Subject |
| --- | --- | --- |
| `CODEOWNERS` (`/`, `/.azuredevops/`, `/.github/`, `/docs/`) root rule `*` | `owns` (0.75) | repository |
| Other `CODEOWNERS` rules | `maintains` | repository |
| Completed PR author | `maintains` | repository |
| PR reviewer who approved (vote 5 or 10) | `reviews` | repository |
| Work item assignee (WIQL) | `knows` | area path (domain) |

Authenticate with `azure_devops_pat` or omit it to use `DefaultAzureCredential`
(add the managed identity as a user in the Azure DevOps organization).

| Setting | Env var | Default | Purpose |
| --- | --- | --- | --- |
| `azure_devops_org_url` | `ORG_ATLAS_AZURE_DEVOPS_ORG_URL` | unset | For example, `https://dev.azure.com/contoso` |
| `azure_devops_projects` | `ORG_ATLAS_AZURE_DEVOPS_PROJECTS` | all | List or comma-separated project names |
| `azure_devops_days` | `ORG_ATLAS_AZURE_DEVOPS_DAYS` | `90` | Lookback window for PRs and work items |
| `azure_devops_include_work_items` | `ORG_ATLAS_AZURE_DEVOPS_INCLUDE_WORK_ITEMS` | `true` | Include Boards work items |
| `azure_devops_wiql` | `ORG_ATLAS_AZURE_DEVOPS_WIQL` | recent assigned | Custom WIQL query |
| `azure_devops_max_items` | `ORG_ATLAS_AZURE_DEVOPS_MAX_ITEMS` | `1000` | Cap on PRs and work items per project |

For full Azure Container Apps + Managed Identity + Bicep deployment, see the
[Azure deployment guide](./deploy-azure.md).

### Azure SQL Database (alternative to PostgreSQL)

If your organization standardizes on Azure SQL Database / SQL Server instead of
PostgreSQL, install `org-atlas[azure-sql]` (add `azure` for passwordless Entra
ID token auth via `DefaultAzureCredential` and `SQL_COPT_SS_ACCESS_TOKEN`):

```bash
uv add "org-atlas[azure-sql,azure]"
```

```python
from org_atlas.config import Settings
from org_atlas.storage.azure_sql import AzureSqlOrgStore

settings = Settings(
    storage_provider="azure_sql",
    azure_sql_connection_string=(
        "Driver={ODBC Driver 18 for SQL Server};"
        "Server=myserver.database.windows.net,1433;"
        "Database=org_atlas;"
        "Encrypt=yes;TrustServerCertificate=no;"
    ),
    azure_sql_schema="dbo",
    azure_sql_use_entra_auth=True,
    _env_file=None,
)
store = AzureSqlOrgStore(settings=settings)
try:
    people = store.list_people()
finally:
    store.close()
```

Notes:

- Requires the Microsoft ODBC Driver for SQL Server on the host machine (for
  example, ODBC Driver 18).
- With `azure_sql_use_entra_auth=True`, `AzureSqlOrgStore` fetches a token for
  `https://database.windows.net/.default`, packs it as UTF-16-LE, and refreshes
  it automatically on reconnect.
- Works standalone with `search_provider="store"` (keyword overlap + packed
  float32 cosine similarity) or paired with `search_provider="azure_ai_search"`.

---

## AWS (Cognito, OpenSearch, Bedrock)

Install the AWS and OIDC extras:

```bash
uv add "org-atlas[oidc,aws]"
```

Config-driven wiring:

```python
from org_atlas.config import Settings
from org_atlas.server.app import build_components

settings = Settings(
    auth_provider="aws_cognito",
    aws_region="us-east-1",
    aws_cognito_user_pool_id="<user-pool-id>",
    aws_cognito_client_id="<app-client-id>",
    embedding_provider="aws_bedrock",
    aws_bedrock_embedding_model_id="amazon.titan-embed-text-v2:0",
    search_provider="aws_opensearch",
    aws_opensearch_endpoint="https://<domain>.us-east-1.es.amazonaws.com",
    aws_opensearch_index_name="org-atlas-responsibilities",
    aws_opensearch_service="es",  # "es" (managed) or "aoss" (Serverless)
    _env_file=None,
)

cfg, store, search_index, auth_provider, embedder = build_components(settings)
```

Direct instantiation (useful when injecting a preconfigured `boto3` client or
managed `httpx.Client`):

```python
import httpx

from org_atlas.auth.oidc import AwsCognitoAuthProvider
from org_atlas.embeddings.aws_bedrock import AwsBedrockEmbeddingProvider
from org_atlas.search.aws_opensearch import AwsOpenSearchIndex

auth = AwsCognitoAuthProvider(settings)
embedder = AwsBedrockEmbeddingProvider(settings)  # optional: bedrock_client=...
with httpx.Client(timeout=15.0) as http_client:
    search_index = AwsOpenSearchIndex(
        settings=settings,
        store=store,
        embedder=embedder,
        http_client=http_client,
    )
```

Without `aws_opensearch_api_key`, `AwsOpenSearchIndex` signs requests with AWS
SigV4 via `botocore` (IAM roles, IRSA, or SSO).

---

## GCP (Identity Platform, Vertex AI)

Install the GCP and OIDC extras:

```bash
uv add "org-atlas[oidc,gcp]"
```

Config-driven wiring:

```python
from org_atlas.config import Settings
from org_atlas.server.app import build_components

settings = Settings(
    auth_provider="gcp_identity",
    gcp_project_id="<project-id>",
    gcp_location="us-central1",
    embedding_provider="gcp_vertex",
    gcp_vertex_embedding_model="text-embedding-005",
    search_provider="gcp_vertex_search",
    gcp_search_location="global",
    gcp_search_datastore_id="<datastore-id>",
    gcp_search_serving_config="default_search",
    _env_file=None,
)

cfg, store, search_index, auth_provider, embedder = build_components(settings)
```

Direct instantiation:

```python
import httpx

from org_atlas.auth.oidc import GcpIdentityAuthProvider
from org_atlas.embeddings.gcp_vertex import GcpVertexEmbeddingProvider
from org_atlas.search.gcp_vertex_search import GcpVertexSearchIndex

auth = GcpIdentityAuthProvider(settings)
with httpx.Client(timeout=20.0) as http_client:
    embedder = GcpVertexEmbeddingProvider(settings, http_client=http_client)
    search_index = GcpVertexSearchIndex(
        settings=settings,
        store=store,
        embedder=embedder,
        http_client=http_client,
    )
```

Without `gcp_access_token`, both Vertex providers use Application Default
Credentials (`google-auth`).

---

## PostgreSQL + pgvector

Install `org-atlas[postgres]` (add `azure` for passwordless Entra auth):

```bash
uv add "org-atlas[postgres]"
# Passwordless Azure Database for PostgreSQL:
uv add "org-atlas[postgres,azure]"
```

Standard connection:

```python
from org_atlas.config import Settings
from org_atlas.storage.postgres import PostgresOrgStore

settings = Settings(
    storage_provider="postgres",
    postgres_dsn="postgresql://user:pass@localhost:5432/org_atlas",
    postgres_schema="public",
    _env_file=None,
)
store = PostgresOrgStore(settings=settings)
try:
    people = store.list_people()
finally:
    store.close()
```

Passwordless Azure Database for PostgreSQL (`DefaultAzureCredential` fetches a
token for `https://ossrdbms-aad.database.windows.net/.default` on connect and
reconnect, defaulting `sslmode` to `"require"`):

```bash
ORG_ATLAS_STORAGE_PROVIDER=postgres
ORG_ATLAS_POSTGRES_DSN="host=myserver.postgres.database.azure.com dbname=org_atlas user=org-atlas-identity"
ORG_ATLAS_POSTGRES_USE_ENTRA_AUTH=true
ORG_ATLAS_POSTGRES_SSLMODE=verify-full
```

For tests or custom connection pools, pass `conn=` directly to
`PostgresOrgStore(settings=settings, conn=conn)`.

---

## Generic OIDC & Jira Connector

### Generic OIDC (Okta, Auth0, Keycloak)

```python
from org_atlas.auth.oidc import OidcJwtAuthProvider
from org_atlas.config import Settings

settings = Settings(
    auth_provider="oidc",
    oidc_issuer="https://idp.example.com",
    oidc_jwks_url="https://idp.example.com/.well-known/jwks.json",
    oidc_audience="api://org-atlas",
    oidc_handle_claim="preferred_username",
    oidc_name_claim="name",
    oidc_email_claim="email",
    _env_file=None,
)
auth = OidcJwtAuthProvider(settings)
```

Audience verification is required unless you explicitly set
`oidc_allow_missing_audience=True`.

### Jira Connector (`jira`)

Supports Jira Cloud (REST v3, default) and Jira Data Center / Server (REST v2):

```python
import httpx

from org_atlas.config import Settings
from org_atlas.connectors.jira import JiraConnector
from org_atlas.connectors.sync import run_sync

settings = Settings(
    jira_base_url="https://corp.atlassian.net",
    jira_email="bot@corp.com",
    jira_api_token="<api-token>",
    jira_projects=["CORE", "PAY"],
    jira_api_version="3",
    identity_map={"5b10ac8d82e05b22cc7d4ef5": "deniz@corp.com"},
    _env_file=None,
)

with httpx.Client(timeout=30.0) as http_client:
    report = run_sync(service, JiraConnector(settings, http_client=http_client))
```

| Setting | Env var | Default | Purpose |
| --- | --- | --- | --- |
| `jira_base_url` | `ORG_ATLAS_JIRA_BASE_URL` | unset | For example, `https://corp.atlassian.net` |
| `jira_email` + `jira_api_token` | `ORG_ATLAS_JIRA_EMAIL` / `ORG_ATLAS_JIRA_API_TOKEN` | unset | Jira Cloud basic auth |
| `jira_bearer_token` | `ORG_ATLAS_JIRA_BEARER_TOKEN` | unset | Data Center / Server personal access token |
| `jira_projects` | `ORG_ATLAS_JIRA_PROJECTS` | all | List or comma-separated project keys |
| `jira_jql` | `ORG_ATLAS_JIRA_JQL` | `updated >= -30d ORDER BY updated DESC` | Issues to scan |
| `jira_max_issues` | `ORG_ATLAS_JIRA_MAX_ISSUES` | `1000` | Cap on issues per run |
| `jira_include_project_admins` | `ORG_ATLAS_JIRA_INCLUDE_PROJECT_ADMINS` | `false` | Opt-in: emit `grants_access` for `Administrators` role users |

**Identity mapping:** Connectors resolve people by email. When a source hides
emails (common in Jira Cloud) or uses non-email IDs (`DOMAIN\user`, handles),
map them via `identity_map` (or `ORG_ATLAS_IDENTITY_MAP` JSON). Unresolved
identities are skipped and listed in `report.warnings` (or `org-atlas sync -v`).

---

## Access-Control Connectors

Org Atlas tracks who can grant or approve access (never individual user
permission dumps, secrets, or keys) using the `grants_access` relation and
optional `access_request_url` / `approval_group` metadata on subjects.

| Connector | Source | Signals (`grants_access`) | Auth / permissions |
| --- | --- | --- | --- |
| `azure_entra_access` | Microsoft Graph | Enterprise App owners, prefix-filtered Security Group owners, Access Package approvers (skips on 403/404) | `ORG_ATLAS_AZURE_GRAPH_ACCESS_TOKEN` or `DefaultAzureCredential` (`Application.Read.All`, `Group.Read.All`, `User.Read.All`, optional `EntitlementManagement.Read.All`) |
| `azure_rbac` | Azure ARM REST | `Owner` and `User Access Administrator` user assignments at subscription and optional RG scopes | `ORG_ATLAS_AZURE_RBAC_ACCESS_TOKEN` or `DefaultAzureCredential` (`Reader` / `Authorization Reader` on `ORG_ATLAS_AZURE_RBAC_SUBSCRIPTION_IDS`) |
| `azure_devops` (opt-in) | Azure DevOps | Team admins when `ORG_ATLAS_AZURE_DEVOPS_INCLUDE_PROJECT_ADMINS=true` | Existing ADO PAT or Entra auth |
| `jira` (opt-in) | Jira REST | Project `Administrators` users when `ORG_ATLAS_JIRA_INCLUDE_PROJECT_ADMINS=true` | Existing Jira credentials |

Query via MCP `who_grants_access(query)` or `who_owns(query, relation="grants_access")`,
REST `GET /api/search?q=<topic>&relation=grants_access`, or the **Access controls only**
toggle in the Web UI.

---

## ADRs, Interactions & Azure DevOps Auth Strategy

Every project or repo (`Subject`) can store structured Architectural Decision
Records (`Context`, `Decision`, `Consequences`) and directed interactions
(`calls`, `publishes_to`, `consumes_from`, `depends_on`, `reads_from`,
`writes_to`, `part_of`).

### 3-Tier Auth Strategy (Live Users vs. CI & Cron)

| Trigger | Recommended Auth | Endpoint / Command |
| --- | --- | --- |
| Live user sync | Entra ID On-Behalf-Of (OBO) | `POST /api/sync/azure_devops` (`use_obo=true`, requires `ORG_ATLAS_AZURE_CLIENT_SECRET` + delegated `Azure DevOps -> user_impersonation`) |
| Per-repo CI / local git hook | Repo-scoped Org Atlas token (no org-wide ADO PAT) | `org-atlas scan . --url <org-atlas-url>` or `org-atlas hook submit` |
| Scheduled central cron | Managed Identity / `DefaultAzureCredential` (or read-only PAT) | `org-atlas sync azure_devops` (with optional `ORG_ATLAS_AZURE_DEVOPS_INCLUDE_REPO_METADATA=true`) |

### Repo Metadata Formats (zero extra dependencies)

- **ADRs:** Markdown files in `docs/adr/`, `docs/adrs/`, `adr/`, or
  `docs/decisions/` with `# Title`, `Status:`, `Date:`, `Author:`, and
  `## Context`, `## Decision`, `## Consequences`.
- **Interactions (`.org-atlas.json`):**

```json
{
  "subject": "orders-api",
  "interactions": [
    {
      "target": "billing-events",
      "target_type": "service",
      "relation": "publishes_to",
      "protocol": "Service Bus",
      "summary": "Publishes order.created events"
    }
  ]
}
```

- **Auto-detected internal dependencies:** `pyproject.toml`, `package.json`,
  `go.mod`, and `*.csproj` (`ProjectReference` always; package deps filtered
  to known Org Atlas subjects).

---

## Telemetry (OpenTelemetry & Azure Monitor)

Install `org-atlas[azure-monitor]` or `org-atlas[otel]`:

```python
from org_atlas.config import Settings
from org_atlas.telemetry import configure_telemetry

configure_telemetry(
    Settings(
        telemetry_exporter="azure_monitor",  # or "otlp"
        applicationinsights_connection_string="InstrumentationKey=...;IngestionEndpoint=...",
        _env_file=None,
    )
)
```

For `telemetry_exporter="otlp"`, configure standard `OTEL_EXPORTER_OTLP_*`
environment variables. Org Atlas exports one span per MCP tool call plus:

- `org_atlas.mcp.tool.duration` (ms, by `tool` and `outcome`)
- `org_atlas.auth.failures` (by `provider` and `reason`)
- `org_atlas.search.sync_errors` (store/search dual-write failures)

If your host application already configures OpenTelemetry globally, leave
`telemetry_exporter="none"` (the default).
