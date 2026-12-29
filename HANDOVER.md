# Org Atlas — Project Handover

## 1. Goal & Problem Statement

**Org Atlas** is a self-hostable Python package and **MCP (Model Context Protocol) server** that helps IT and engineering organizations work asynchronously by maintaining a living map of **who owns, maintains, reviews, or knows what**.

Instead of relying on static org charts or interrupting colleagues to ask *"who owns this service?"*:
- Every teammate connects their AI agent (Antigravity, Cursor, Claude Code, etc.) via a lightweight plugin.
- Before pinging a human, agents query Org Atlas to find ranked owners, confidence/freshness, timezone, and async contact preferences.
- After meaningful work, agents contribute concise, secret-free responsibility updates back to the server.
- Agent-submitted entries default to **`inferred`** (never silently overwriting `verified` ownership) and accumulate evidence over time.

---

## 2. Current State (v0.1.0 — Implemented & Verified)

Everything is built in a clean `src/` Python package layout (`org-atlas`, Python >= 3.11, MCP 2.x `MCPServer`), with **22/22 tests passing** and wheel/sdist builds verified (`dist/org_atlas-0.1.0-py3-none-any.whl` and `.tar.gz`).

### Pluggable 4-Layer Architecture (Python Entry Points)

Third-party or internal company packages can plug in custom providers via `pyproject.toml` entry points without modifying core code:

| Layer | Entry-point group | Built-in providers |
| :--- | :--- | :--- |
| **Auth** | `org_atlas.auth` | `local` (hashed bearer tokens), `oidc` (generic JWT/JWKS), `azure_entra`, `aws_cognito`, `gcp_identity` |
| **Storage** | `org_atlas.storage` | `sqlite` (local zero-setup, FTS5 + vector blobs), `postgres` (`psycopg` + `tsvector` + `pgvector` HNSW) |
| **Search / RAG** | `org_atlas.search` | `store` (delegates to backing store), `azure_ai_search` (hybrid + Semantic Ranker), `aws_opensearch` (BM25 + k-NN, SigV4/API key), `gcp_vertex_search` (Discovery Engine) |
| **Embeddings** | `org_atlas.embeddings` | `local` (zero-dep feature hashing), `azure_openai`, `aws_bedrock` (Titan v2), `gcp_vertex` (`text-embedding-005`) |

### Key Components

- **Core server & MCP tools** — `src/org_atlas/server/app.py`, `src/org_atlas/server/tools.py`
  - Mounts MCP Streamable HTTP at `/mcp` with `ContextVar`-scoped principal authentication.
  - Tools: `who_owns`, `get_org_chart`, `get_person_profile`, `propose_responsibility`, `confirm_responsibility`, `flag_stale`, `update_my_profile`, `list_pending_inferred`.
- **Dual-write sync service** — `src/org_atlas/service.py`
  - Automatically mirrors `OrgStore` writes into any external `SearchIndex` and supports full backfills via `org-atlas reindex`.
- **Lightweight Web UI** — `src/org_atlas/server/static/index.html` (served at `/ui`, zero JS build step)
  - Token bar, **Who Owns?** hybrid search, interactive **Org Chart** with profile drawer, and **Inferred Review Queue** (one-click confirm / flag stale).
- **CLI** — `src/org_atlas/cli.py`
  - `init`, `seed`, `reindex`, `serve`, `providers`, `search`, `org-chart`, `token create|list|revoke`.
- **Antigravity Plugin Bundle** — `plugins/org-atlas/`
  - `plugin.json`, `mcp_config.json`, `skills/org-sync/SKILL.md`, `rules/AGENTS.md`.
- **Packaging & CI/CD** — `pyproject.toml`, `LICENSE` (MIT), `src/org_atlas/py.typed`, `.github/workflows/ci.yml`, `.github/workflows/publish.yml`.

---

## 3. Running Locally

```powershell
uv sync --extra dev
uv run org-atlas seed
uv run org-atlas token create --handle alex --label "My IDE"
uv run org-atlas serve
```

- Web UI: `http://127.0.0.1:8765/ui`
- MCP endpoint: `http://127.0.0.1:8765/mcp`
- Run tests: `uv run pytest -v`
- Inspect providers: `uv run org-atlas providers`
- Build package: `uv build`

---

## 4. Planned Roadmap & Open Decisions

1. **Publish to PyPI (`pip`)**
   - `org-atlas` currently returns 404 from PyPI; recheck availability when publishing.
   - Create the public GitHub repository `alpersergen/org-atlas` (not created yet).
   - Configure PyPI Trusted Publishing for `.github/workflows/publish.yml`, owner `alpersergen`, repository `org-atlas`, and environment `pypi`.
   - Push the matching tag `v0.1.0` to trigger the initial release.
2. **Real-world cloud & Postgres validation**
   - Current tests mock HTTP/DB clients for Azure, AWS, GCP, and Postgres; run integration tests against live/Docker Postgres (`pgvector/pgvector`) and target cloud sandboxes before production rollout.
3. **Passive connectors (optional ingestion)**
   - Add GitHub (`CODEOWNERS`, merged PRs), Linear/Jira, or Slack adapters feeding into `propose_responsibility(..., status="inferred")`.
4. **Trust, RBAC & Hygiene**
   - Role/team-scoped permissions (e.g., restricting `confirm_responsibility` to managers/owners).
   - Scheduled staleness checks and alias merging helpers for duplicate subjects.
5. **UX & Agent Integration**
   - Optional session-end reminder hook in `plugins/org-atlas/` asking whether to log inferred work updates.
   - Multi-tenant workspace support if serving multiple companies from one instance.
