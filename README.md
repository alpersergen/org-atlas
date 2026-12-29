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

## Requirements and installation

Python **3.11 or newer** is required. Once the package is published to PyPI:

```bash
python -m pip install org-atlas
```

For a source checkout, install the package in a virtual environment instead:

```bash
python -m pip install -e .
```

The commands below assume `org-atlas` is available in your active environment.
Developers using `uv` can run them as `uv run org-atlas ...` after
`uv sync --extra dev`.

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
`/api/people/{handle}`, and `/api/responsibilities`. See `/docs` on your
running server for parameters and response schemas. Avoid putting real tokens
in shell history or shared scripts.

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
python -m pip install "org-atlas[postgres]"
python -m pip install "org-atlas[oidc,azure]"
python -m pip install "org-atlas[oidc,aws]"
python -m pip install "org-atlas[oidc,gcp]"
```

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
`org_atlas.search`, or `org_atlas.embeddings` Python entry-point groups.

## Security and deployment

- The server binds to `127.0.0.1` by default. Configure appropriate transport
  security, access controls, and network protections before exposing it.
- Local tokens grant access to data endpoints. Current confirmation and stale
  operations are not restricted to managers or owners by role.
- `--allow-anonymous` is for local development only and must not be used in
  production.
- OIDC audience verification is disabled if no audience is configured; set an
  appropriate audience for your identity provider.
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

### Releasing to PyPI

The GitHub Actions workflow builds distributions and publishes `v*` tags
using PyPI Trusted Publishing. Before the first release:

1. Confirm the PyPI project name is available and the intended public repository
   is `alpersergen/org-atlas`.
2. Add a pending publisher in PyPI with owner `alpersergen`, repository
   `org-atlas`, workflow filename `publish.yml`, and environment `pypi`.
   A pending publisher does not reserve the project name.
3. Verify that `pyproject.toml` and `src/org_atlas/__init__.py` contain the
   release version and that the GitHub workflow is present on the release
   commit. Push a matching tag such as `v0.1.0`, then check the Actions run.
4. For subsequent releases, update both version declarations and push a new
   matching tag. See [PyPI's Trusted Publisher documentation](https://docs.pypi.org/trusted-publishers/creating-a-project-through-oidc/).

## License

[MIT](https://github.com/alpersergen/org-atlas/blob/main/LICENSE).
