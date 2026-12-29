# Org Atlas

Self-hostable **MCP server** and **Python package** for async org responsibility mapping, ownership discovery, and agent-contributed team knowledge.

Each teammate connects their AI agent (Antigravity, Cursor, Claude Code, etc.) via a lightweight plugin. Agents can:
- Look up **who owns or knows** a service, repo, or domain (`who_owns`) before interrupting people async
- Traverse the **org chart** (`get_org_chart`) and inspect profiles (`get_person_profile`)
- Automatically record **inferred** responsibility updates (`propose_responsibility`) based on what the user worked on — backed by an append-only evidence log
- Confirm inferred edges (`confirm_responsibility`) or flag stale ones (`flag_stale`)

## Quickstart (Local SQLite)

```bash
# Install with uv
uv sync --extra dev

# Initialize local SQLite DB and seed a demo team
uv run org-atlas seed

# Create a personal bearer token for your agent plugin
uv run org-atlas token create --handle alice --label "Alice laptop"

# Start the MCP + REST server
uv run org-atlas serve
```

Server endpoints:
- Web UI (org chart, lookup, inferred review queue): `http://127.0.0.1:8765/ui`
- MCP Streamable HTTP: `http://127.0.0.1:8765/mcp`
- Health check: `http://127.0.0.1:8765/health`
- REST org chart: `http://127.0.0.1:8765/api/org-chart`
- REST search: `http://127.0.0.1:8765/api/search?q=payments`
- REST pending inferred queue: `http://127.0.0.1:8765/api/responsibilities?status=inferred`

## Plugin Bundle (Antigravity)

A ready-to-customize plugin lives at [`plugins/org-atlas/`](plugins/org-atlas/) containing:
- `plugin.json` — manifest and starter prompts
- `mcp_config.json` — Streamable HTTP MCP connection with server URL and bearer token variables
- `skills/org-sync/SKILL.md` — teaches agents when to look up owners and log inferred updates
- `rules/AGENTS.md` — privacy guardrails (summaries only, never secrets or raw source code)

## Pluggable Architecture (Python Entry Points)

Org Atlas separates **4 pluggable layers** so you can run 100% locally today or mix-and-match cloud services (Azure AI Search, Azure OpenAI, Entra ID, AWS OpenSearch/Bedrock, GCP Vertex AI, Postgres/`pgvector`):

```toml
[project.entry-points."org_atlas.auth"]
local        = "org_atlas.auth.local:LocalApiKeyAuthProvider"
oidc         = "org_atlas.auth.oidc:OidcJwtAuthProvider"
azure_entra  = "org_atlas.auth.oidc:AzureEntraAuthProvider"
aws_cognito  = "org_atlas.auth.oidc:AwsCognitoAuthProvider"
gcp_identity = "org_atlas.auth.oidc:GcpIdentityAuthProvider"

[project.entry-points."org_atlas.storage"]
sqlite       = "org_atlas.storage.sqlite:SQLiteOrgStore"
postgres     = "org_atlas.storage.postgres:PostgresOrgStore"

[project.entry-points."org_atlas.search"]
store             = "org_atlas.search.store_backed:StoreBackedSearchIndex"
azure_ai_search   = "org_atlas.search.azure_ai_search:AzureAISearchIndex"
aws_opensearch    = "org_atlas.search.aws_opensearch:AwsOpenSearchIndex"
gcp_vertex_search = "org_atlas.search.gcp_vertex_search:GcpVertexSearchIndex"

[project.entry-points."org_atlas.embeddings"]
local        = "org_atlas.embeddings.local:LocalHashEmbeddingProvider"
azure_openai = "org_atlas.embeddings.azure_openai:AzureOpenAIEmbeddingProvider"
aws_bedrock  = "org_atlas.embeddings.aws_bedrock:AwsBedrockEmbeddingProvider"
gcp_vertex   = "org_atlas.embeddings.gcp_vertex:GcpVertexEmbeddingProvider"
```

### Cloud Presets (Mix & Match)

| Cloud | Auth (`ORG_ATLAS_AUTH_PROVIDER`) | Search (`ORG_ATLAS_SEARCH_PROVIDER`) | Embeddings (`ORG_ATLAS_EMBEDDING_PROVIDER`) | Optional Extra |
| :--- | :--- | :--- | :--- | :--- |
| **Local** | `local` | `store` (SQLite FTS5 + vectors) | `local` | none |
| **Azure** | `azure_entra` | `azure_ai_search` (hybrid + semantic ranker) | `azure_openai` | `org-atlas[oidc,azure]` |
| **AWS** | `aws_cognito` | `aws_opensearch` (BM25 + k-NN, SigV4 / API key) | `aws_bedrock` (Titan v2) | `org-atlas[oidc,aws]` |
| **GCP** | `gcp_identity` | `gcp_vertex_search` (Discovery Engine) | `gcp_vertex` (`text-embedding-005`) | `org-atlas[oidc,gcp]` |

### Example: Running with Azure AI Search + Azure OpenAI + Entra ID

```bash
pip install "org-atlas[oidc,azure]"

ORG_ATLAS_AUTH_PROVIDER=azure_entra
ORG_ATLAS_AZURE_TENANT_ID=<tenant-guid>
ORG_ATLAS_AZURE_CLIENT_ID=<api-app-client-id>

ORG_ATLAS_SEARCH_PROVIDER=azure_ai_search
ORG_ATLAS_AZURE_SEARCH_ENDPOINT=https://<service>.search.windows.net
ORG_ATLAS_AZURE_SEARCH_INDEX_NAME=org-atlas-responsibilities
ORG_ATLAS_AZURE_SEARCH_USE_SEMANTIC=true
# Optional: omit to use DefaultAzureCredential (Managed Identity / az login)
ORG_ATLAS_AZURE_SEARCH_API_KEY=<key>

ORG_ATLAS_EMBEDDING_PROVIDER=azure_openai
ORG_ATLAS_AZURE_OPENAI_ENDPOINT=https://<resource>.openai.azure.com
ORG_ATLAS_AZURE_OPENAI_EMBEDDING_DEPLOYMENT=text-embedding-3-small
ORG_ATLAS_EMBEDDING_DIMENSIONS=1536
```

Then create/backfill the Azure AI Search index with one command:

```bash
uv run org-atlas reindex
```

Every subsequent `propose_responsibility`, `confirm_responsibility`, `flag_stale`, and `update_my_profile` call automatically syncs to the active `SearchIndex`.

Select any built-in or third-party provider via environment variables (see `.env.example`):
- `ORG_ATLAS_AUTH_PROVIDER=local|oidc|azure_entra|aws_cognito|gcp_identity|module:ClassName`
- `ORG_ATLAS_STORAGE_PROVIDER=sqlite|postgres|module:ClassName`
- `ORG_ATLAS_SEARCH_PROVIDER=store|azure_ai_search|aws_opensearch|gcp_vertex_search|module:ClassName`
- `ORG_ATLAS_EMBEDDING_PROVIDER=local|azure_openai|aws_bedrock|gcp_vertex|module:ClassName`

## Publishing to PyPI (`pip`)

The package is structured for standard PyPI distribution with `hatchling` and includes `py.typed`, bundled static UI assets, and GitHub Actions workflows (`.github/workflows/ci.yml` and `.github/workflows/publish.yml`).

```bash
# Build wheel + source distribution locally
uv build

# Verify metadata & upload with TestPyPI first (optional)
uv publish --publish-url https://test.pypi.org/legacy/
```

Release checklist before publishing:
1. Confirm `org-atlas` is available on PyPI and create the public repository at `https://github.com/alpersergen/org-atlas`.
2. Configure **PyPI Trusted Publishing** for GitHub owner `alpersergen`, repository `org-atlas`, workflow `.github/workflows/publish.yml`, and environment `pypi`.
3. Ensure the version in `pyproject.toml` and `src/org_atlas/__init__.py` matches the release tag, then push that tag (the initial release is `v0.1.0`).
4. For later releases, bump both version declarations and push a matching new `v*` tag.
