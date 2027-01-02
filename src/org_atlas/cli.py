"""Command-line interface for running and administering Org Atlas."""

from __future__ import annotations

from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING

import json
import typer
import uvicorn

from org_atlas.config import HookSettings, Settings
from org_atlas.connectors.sync import run_sync
from org_atlas.hooks import (
    install_git_hook,
    submit_hook_update,
    sync_repo_metadata,
    uninstall_git_hook,
)
from org_atlas.models import RelationType, ResponsibilityStatus, SubjectType
from org_atlas.registry import list_providers, load_provider_class
from org_atlas.repo_scan import scan_repository
from org_atlas.seed import seed_demo_data, seed_large_demo_org
from org_atlas.server.app import build_components, create_app
from org_atlas.service import OrgAtlasService

if TYPE_CHECKING:
    from org_atlas.search.base import SearchIndex
    from org_atlas.storage.base import OrgStore

app = typer.Typer(
    name="org-atlas",
    help="Self-hostable org responsibility registry and MCP server.",
    no_args_is_help=True,
)
token_app = typer.Typer(help="Manage local bearer API tokens.")
app.add_typer(token_app, name="token")
hook_app = typer.Typer(help="Manage optional git pre-commit / pre-push hooks.")
app.add_typer(hook_app, name="hook")


@contextmanager
def _open_components() -> Generator[tuple[Settings, OrgStore, SearchIndex], None, None]:
    settings, store, search_index, _, _ = build_components(Settings())
    try:
        yield settings, store, search_index
    finally:
        store.close()


_SETUP_STACKS = ("local", "azure-postgres", "azure-sql", "aws", "gcp", "oidc")


def _format_env_line(key: str, value: str) -> str:
    needs_quote = any(ch.isspace() or ch in ';#="\'' or ch == "\\" for ch in value)
    if needs_quote:
        escaped = value.replace("\\", "\\\\").replace('"', '\\"')
        return f'{key}="{escaped}"'
    return f"{key}={value}"


def _prompt_azure_search(entries: list[tuple[str, str]]) -> None:
    if not typer.confirm("Use Azure AI Search + Azure OpenAI embeddings?", default=False):
        entries.extend(
            [
                ("ORG_ATLAS_SEARCH_PROVIDER", "store"),
                ("ORG_ATLAS_EMBEDDING_PROVIDER", "local"),
            ]
        )
        return
    search_ep = typer.prompt("Azure AI Search endpoint (https://<service>.search.windows.net)")
    aoai_ep = typer.prompt("Azure OpenAI endpoint (https://<resource>.openai.azure.com)")
    deployment = typer.prompt("Azure OpenAI embedding deployment", default="text-embedding-3-small")
    integrated = typer.confirm("Enable integrated vectorization?", default=False)
    entries.extend(
        [
            ("ORG_ATLAS_SEARCH_PROVIDER", "azure_ai_search"),
            ("ORG_ATLAS_AZURE_SEARCH_ENDPOINT", search_ep.strip()),
            ("ORG_ATLAS_AZURE_SEARCH_INTEGRATED_VECTORIZATION", "true" if integrated else "false"),
            ("ORG_ATLAS_EMBEDDING_PROVIDER", "azure_openai"),
            ("ORG_ATLAS_AZURE_OPENAI_ENDPOINT", aoai_ep.strip()),
            ("ORG_ATLAS_AZURE_OPENAI_EMBEDDING_DEPLOYMENT", deployment.strip()),
            ("ORG_ATLAS_AZURE_OPENAI_EMBEDDING_MODEL", deployment.strip()),
        ]
    )


def _prompt_storage_choice(entries: list[tuple[str, str]]) -> str:
    choice = typer.prompt("Storage backend (sqlite or postgres)", default="postgres").strip().lower()
    if choice == "sqlite":
        db_path = typer.prompt("SQLite database path", default="./data/org_atlas.db")
        entries.extend(
            [
                ("ORG_ATLAS_STORAGE_PROVIDER", "sqlite"),
                ("ORG_ATLAS_SQLITE_PATH", db_path.strip()),
            ]
        )
        return "sqlite"
    if choice != "postgres":
        typer.echo(f"Unsupported storage choice '{choice}'. Choose 'sqlite' or 'postgres'.", err=True)
        raise typer.Exit(code=1)
    dsn = typer.prompt("PostgreSQL DSN")
    schema = typer.prompt("PostgreSQL schema", default="public")
    entries.extend(
        [
            ("ORG_ATLAS_STORAGE_PROVIDER", "postgres"),
            ("ORG_ATLAS_POSTGRES_DSN", dsn.strip()),
            ("ORG_ATLAS_POSTGRES_SCHEMA", schema.strip()),
        ]
    )
    return "postgres"


def _prompt_stack_entries(selected: str) -> tuple[list[tuple[str, str]], list[str]]:
    """Prompt stack-specific settings and return (env_entries, required_extras)."""
    entries: list[tuple[str, str]] = []
    extras: list[str] = []

    if selected == "local":
        db_path = typer.prompt("SQLite database path", default="./data/org_atlas.db").strip()
        entries.extend(
            [
                ("ORG_ATLAS_AUTH_PROVIDER", "local"),
                ("ORG_ATLAS_STORAGE_PROVIDER", "sqlite"),
                ("ORG_ATLAS_SQLITE_PATH", db_path),
                ("ORG_ATLAS_SEARCH_PROVIDER", "store"),
                ("ORG_ATLAS_EMBEDDING_PROVIDER", "local"),
            ]
        )
    elif selected in {"azure-postgres", "azure-sql"}:
        extras = ["postgres" if selected == "azure-postgres" else "azure-sql", "oidc", "azure"]
        tenant_id = typer.prompt("Azure Entra tenant ID").strip()
        client_id = typer.prompt("Azure Entra API client ID").strip()
        entries.extend(
            [
                ("ORG_ATLAS_AUTH_PROVIDER", "azure_entra"),
                ("ORG_ATLAS_AZURE_TENANT_ID", tenant_id),
                ("ORG_ATLAS_AZURE_CLIENT_ID", client_id),
            ]
        )
        if selected == "azure-postgres":
            dsn = typer.prompt("Azure PostgreSQL DSN").strip()
            use_entra = typer.confirm("Use passwordless Entra ID auth for PostgreSQL?", default=True)
            schema = typer.prompt("PostgreSQL schema", default="public").strip()
            entries.extend(
                [
                    ("ORG_ATLAS_STORAGE_PROVIDER", "postgres"),
                    ("ORG_ATLAS_POSTGRES_DSN", dsn),
                    ("ORG_ATLAS_POSTGRES_USE_ENTRA_AUTH", "true" if use_entra else "false"),
                    ("ORG_ATLAS_POSTGRES_SCHEMA", schema),
                ]
            )
        else:
            conn_str = typer.prompt("Azure SQL ODBC connection string").strip()
            use_entra = typer.confirm("Use passwordless Entra ID auth for Azure SQL?", default=True)
            schema = typer.prompt("Azure SQL schema", default="dbo").strip()
            entries.extend(
                [
                    ("ORG_ATLAS_STORAGE_PROVIDER", "azure_sql"),
                    ("ORG_ATLAS_AZURE_SQL_CONNECTION_STRING", conn_str),
                    ("ORG_ATLAS_AZURE_SQL_USE_ENTRA_AUTH", "true" if use_entra else "false"),
                    ("ORG_ATLAS_AZURE_SQL_SCHEMA", schema),
                ]
            )
        _prompt_azure_search(entries)
    elif selected == "aws":
        extras = ["oidc", "aws"]
        region = typer.prompt("AWS region", default="us-east-1").strip()
        pool_id = typer.prompt("AWS Cognito user pool ID").strip()
        client_id = typer.prompt("AWS Cognito app client ID").strip()
        entries.extend(
            [
                ("ORG_ATLAS_AUTH_PROVIDER", "aws_cognito"),
                ("ORG_ATLAS_AWS_REGION", region),
                ("ORG_ATLAS_AWS_COGNITO_USER_POOL_ID", pool_id),
                ("ORG_ATLAS_AWS_COGNITO_CLIENT_ID", client_id),
            ]
        )
        if _prompt_storage_choice(entries) == "postgres":
            extras.append("postgres")
        if typer.confirm("Use Amazon OpenSearch + Bedrock embeddings?", default=False):
            os_ep = typer.prompt("OpenSearch endpoint").strip()
            os_svc = typer.prompt("OpenSearch service (es or aoss)", default="es").strip()
            model_id = typer.prompt(
                "Bedrock embedding model ID",
                default="amazon.titan-embed-text-v2:0",
            ).strip()
            entries.extend(
                [
                    ("ORG_ATLAS_SEARCH_PROVIDER", "aws_opensearch"),
                    ("ORG_ATLAS_AWS_OPENSEARCH_ENDPOINT", os_ep),
                    ("ORG_ATLAS_AWS_OPENSEARCH_SERVICE", os_svc),
                    ("ORG_ATLAS_EMBEDDING_PROVIDER", "aws_bedrock"),
                    ("ORG_ATLAS_AWS_BEDROCK_EMBEDDING_MODEL_ID", model_id),
                ]
            )
        else:
            entries.extend(
                [
                    ("ORG_ATLAS_SEARCH_PROVIDER", "store"),
                    ("ORG_ATLAS_EMBEDDING_PROVIDER", "local"),
                ]
            )
    elif selected == "gcp":
        extras = ["oidc", "gcp"]
        project_id = typer.prompt("GCP project ID").strip()
        location = typer.prompt("GCP location", default="us-central1").strip()
        entries.extend(
            [
                ("ORG_ATLAS_AUTH_PROVIDER", "gcp_identity"),
                ("ORG_ATLAS_GCP_PROJECT_ID", project_id),
                ("ORG_ATLAS_GCP_LOCATION", location),
            ]
        )
        if _prompt_storage_choice(entries) == "postgres":
            extras.append("postgres")
        if typer.confirm("Use Vertex AI Search (Discovery Engine)?", default=False):
            ds_id = typer.prompt("Vertex AI Search datastore ID").strip()
            search_loc = typer.prompt("Vertex AI Search location", default="global").strip()
            entries.extend(
                [
                    ("ORG_ATLAS_SEARCH_PROVIDER", "gcp_vertex_search"),
                    ("ORG_ATLAS_GCP_SEARCH_DATASTORE_ID", ds_id),
                    ("ORG_ATLAS_GCP_SEARCH_LOCATION", search_loc),
                    ("ORG_ATLAS_EMBEDDING_PROVIDER", "local"),
                ]
            )
        else:
            entries.extend(
                [
                    ("ORG_ATLAS_SEARCH_PROVIDER", "store"),
                    ("ORG_ATLAS_EMBEDDING_PROVIDER", "local"),
                ]
            )
    elif selected == "oidc":
        extras = ["oidc"]
        issuer = typer.prompt("OIDC issuer URL").strip()
        jwks_url = typer.prompt("OIDC JWKS URL").strip()
        audience = typer.prompt("OIDC audience").strip()
        entries.extend(
            [
                ("ORG_ATLAS_AUTH_PROVIDER", "oidc"),
                ("ORG_ATLAS_OIDC_ISSUER", issuer),
                ("ORG_ATLAS_OIDC_JWKS_URL", jwks_url),
                ("ORG_ATLAS_OIDC_AUDIENCE", audience),
            ]
        )
        if _prompt_storage_choice(entries) == "postgres":
            extras.append("postgres")
        entries.extend(
            [
                ("ORG_ATLAS_SEARCH_PROVIDER", "store"),
                ("ORG_ATLAS_EMBEDDING_PROVIDER", "local"),
            ]
        )

    return entries, extras


@app.command()
def setup(
    stack: str | None = typer.Option(
        None,
        "--stack",
        help="Deployment stack: local, azure-postgres, azure-sql, aws, gcp, oidc.",
    ),
    env_file: Path = typer.Option(Path(".env"), "--env-file", help="Path to write configuration file."),
    force: bool = typer.Option(False, "--force", help="Overwrite existing .env without prompting."),
    no_serve: bool = typer.Option(False, "--no-serve", help="Skip starting the server at the end."),
) -> None:
    """Interactive setup wizard to generate .env, initialize storage, and optionally serve."""
    if stack is None:
        typer.echo("Select a deployment stack:")
        for idx, name in enumerate(_SETUP_STACKS, start=1):
            typer.echo(f"  {idx}. {name}")
        raw_choice = typer.prompt("Stack (number or name)", default="local").strip().lower()
        if raw_choice.isdigit() and 1 <= int(raw_choice) <= len(_SETUP_STACKS):
            selected = _SETUP_STACKS[int(raw_choice) - 1]
        else:
            selected = raw_choice
    else:
        selected = stack.strip().lower()

    if selected not in _SETUP_STACKS:
        typer.echo(
            f"Unknown stack '{selected}'. Choose one of: {', '.join(_SETUP_STACKS)}",
            err=True,
        )
        raise typer.Exit(code=1)

    if env_file.exists() and not force:
        if not typer.confirm(f"{env_file} already exists. Overwrite?", default=False):
            typer.echo("Setup cancelled; existing configuration left unchanged.")
            return

    host = typer.prompt("Bind host", default="127.0.0.1").strip()
    port = typer.prompt("Port", default=8765, type=int)
    stack_entries, extras = _prompt_stack_entries(selected)
    entries: list[tuple[str, str]] = [
        ("ORG_ATLAS_HOST", host),
        ("ORG_ATLAS_PORT", str(port)),
        *stack_entries,
    ]

    env_file.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(_format_env_line(k, v) for k, v in entries) + "\n"
    env_file.write_text(content, encoding="utf-8", newline="\n")
    typer.echo(f"Wrote {selected} configuration to {env_file}")

    if extras:
        typer.echo(f'Ensure required extras are installed: uv add "org-atlas[{",".join(extras)}]"')

    initialized = False
    if typer.confirm("Initialize database and search index now?", default=(selected == "local")):
        cfg = Settings(_env_file=env_file)
        _, store, search_index, _, _ = build_components(cfg)
        try:
            store.initialize()
            search_index.ensure_index()
            initialized = True
            seeded = False
            if selected == "local":
                if not store.list_people() and typer.confirm("Seed demo org data?", default=True):
                    seed_demo_data(store)
                    OrgAtlasService(store, search_index).reindex_all(ensure_index=False)
                    seeded = True
                    typer.echo("Seeded demo org data.")
                if typer.confirm("Create an initial local bearer token?", default=True):
                    default_handle = "alex" if seeded else "admin"
                    handle = typer.prompt("Token handle", default=default_handle).strip()
                    label = typer.prompt("Token label", default="My IDE").strip()
                    is_admin = typer.confirm("Grant admin role?", default=True)
                    roles = ["member", "admin"] if is_admin else ["member"]
                    record, raw_token = store.create_token(label=label, handle=handle, roles=roles)
                    typer.echo(f"Created token {record.id} for @{record.handle} ({record.label})")
                    typer.echo(f"Token (save now, shown once): {raw_token}")
                    typer.echo(f"Web UI: http://{cfg.host}:{cfg.port}/ui")
                    typer.echo(
                        f"MCP endpoint: http://{cfg.host}:{cfg.port}/mcp "
                        f"(Authorization: Bearer {raw_token})"
                    )
        finally:
            store.close()

    if not no_serve and typer.confirm("Start the Org Atlas server now?", default=(selected == "local")):
        cfg = Settings(_env_file=env_file)
        fastapi_app = create_app(cfg)
        typer.echo(f"Org Atlas listening on http://{cfg.host}:{cfg.port}")
        uvicorn.run(
            fastapi_app,
            host=cfg.host,
            port=cfg.port,
            timeout_graceful_shutdown=cfg.graceful_shutdown_timeout,
        )
        return

    typer.echo("Next steps:")
    if not initialized:
        typer.echo("  org-atlas init")
    typer.echo("  org-atlas serve")


@app.command()
def init() -> None:
    """Initialize the configured Org Atlas storage backend."""
    with _open_components() as (settings, store, search_index):
        store.initialize()
        search_index.ensure_index()
    storage_label = (
        f"{settings.storage_provider} ({settings.sqlite_path})"
        if settings.storage_provider == "sqlite"
        else settings.storage_provider
    )
    typer.echo(f"Initialized storage={storage_label} and search={search_index.name}")


@app.command()
def seed(
    people: int | None = typer.Option(
        None,
        "--people",
        "-n",
        min=4,
        max=500,
        help="Populate a larger demo org of N engineers (e.g. --people 50).",
    ),
) -> None:
    """Seed the local database with a demo engineering org."""
    with _open_components() as (settings, store, search_index):
        if people is not None:
            summary = seed_large_demo_org(store, count=people)
            count = OrgAtlasService(store, search_index).reindex_all(ensure_index=True)
            typer.echo(
                f"Seeded large demo org into {settings.sqlite_path}: "
                f"{summary['people']} people, {summary['subjects']} subjects, "
                f"{summary['responsibilities']} responsibilities (indexed {count} entries)"
            )
            return
        seed_demo_data(store)
        count = OrgAtlasService(store, search_index).reindex_all(ensure_index=True)
    typer.echo(f"Seeded demo org data into {settings.sqlite_path} (indexed {count} entries)")


@app.command()
def reindex() -> None:
    """Ensure the active SearchIndex schema exists and backfill all responsibilities."""
    with _open_components() as (_settings, store, search_index):
        count = OrgAtlasService(store, search_index).reindex_all(ensure_index=True)
    typer.echo(f"Reindexed {count} responsibilities into search provider '{search_index.name}'")


@app.command()
def serve(
    host: str | None = typer.Option(None, help="Bind address (overrides ORG_ATLAS_HOST)."),
    port: int | None = typer.Option(None, help="Port to listen on (overrides ORG_ATLAS_PORT)."),
    allow_anonymous: bool = typer.Option(
        False,
        "--allow-anonymous",
        help="Allow unauthenticated local dev calls (do not use in production).",
    ),
) -> None:
    """Start the Org Atlas MCP + REST server."""
    settings = Settings()
    if host:
        settings.host = host
    if port:
        settings.port = port
    if allow_anonymous:
        settings.allow_anonymous_local = True

    fastapi_app = create_app(settings)
    typer.echo(
        f"Org Atlas listening on http://{settings.host}:{settings.port} "
        f"(MCP: /mcp, Auth: {settings.auth_provider}, Storage: {settings.storage_provider}, "
        f"Search: {settings.search_provider}, Embeddings: {settings.embedding_provider})"
    )
    uvicorn.run(
        fastapi_app,
        host=settings.host,
        port=settings.port,
        timeout_graceful_shutdown=settings.graceful_shutdown_timeout,
    )


@app.command()
def providers() -> None:
    """List discovered pluggable auth, storage, search, and embedding providers."""
    payload = {
        "auth": list_providers("org_atlas.auth"),
        "storage": list_providers("org_atlas.storage"),
        "search": list_providers("org_atlas.search"),
        "embeddings": list_providers("org_atlas.embeddings"),
        "connectors": list_providers("org_atlas.connectors"),
    }
    typer.echo(json.dumps(payload, indent=2))


@app.command()
def sync(
    connector: str = typer.Argument(..., help="Connector name, e.g. 'microsoft_graph'."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Show changes without writing."),
    deactivate_missing: bool = typer.Option(
        False,
        "--deactivate-missing",
        help="Deactivate people in the synced email domains that the source no longer returns.",
    ),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Print every change."),
) -> None:
    """Pull people and ownership signals from an external system (run on a schedule)."""
    with _open_components() as (settings, store, search_index):
        try:
            source = load_provider_class("org_atlas.connectors", connector)(settings)
        except ValueError as exc:
            typer.echo(str(exc), err=True)
            raise typer.Exit(code=1) from exc
        report = run_sync(
            OrgAtlasService(store, search_index),
            source,
            dry_run=dry_run,
            deactivate_missing=deactivate_missing,
        )
    if verbose or dry_run:
        for line in report.changes:
            typer.echo(line)
    prefix = "[dry-run] " if dry_run else ""
    typer.echo(
        f"{prefix}{report.connector}: people +{report.people_created} ~{report.people_updated} "
        f"-{report.people_deactivated} ={report.people_unchanged}; "
        f"ownership +{report.ownership_proposed} (skipped {report.ownership_skipped} already ingested)"
    )
    if report.warnings:
        typer.echo(f"{len(report.warnings)} identities could not be mapped (set ORG_ATLAS_IDENTITY_MAP):")
        for line in report.warnings[: None if verbose else 10]:
            typer.echo(f"  {line}")


@app.command()
def search(query: str, limit: int = 5) -> None:
    """Run a quick ownership search via the active SearchIndex."""
    with _open_components() as (_settings, store, search_index):
        hits = OrgAtlasService(store, search_index).search_owners(query, limit=limit)
    if not hits:
        typer.echo("No matching responsibilities found.")
        return
    for hit in hits:
        typer.echo(
            f"[{hit.score:.2f}] @{hit.person.handle} ({hit.responsibility.relation.value}, "
            f"{hit.responsibility.status.value}) -> {hit.subject.name}: {hit.responsibility.summary}"
        )


@app.command("org-chart")
def org_chart(team: str | None = None, root: str | None = None) -> None:
    """Print the org chart as an indented tree."""
    with _open_components() as (_settings, store, _search_index):
        roots = store.get_org_chart(root_handle=root, team=team)

    def render(node, indent: int = 0) -> None:
        prefix = "  " * indent + ("- " if indent else "")
        role = f" — {node.person.role}" if node.person.role else ""
        subjects = f" [{', '.join(node.top_subjects)}]" if node.top_subjects else ""
        typer.echo(f"{prefix}{node.person.name} (@{node.person.handle}){role}{subjects}")
        for report in node.reports:
            render(report, indent + 1)

    for r in roots:
        render(r)


@token_app.command("create")
def token_create(
    handle: str = typer.Option(..., "--handle", "-h", help="Person handle this token acts as."),
    label: str = typer.Option(..., "--label", "-l", help="Short label (e.g. 'Alice laptop')."),
    admin: bool = typer.Option(False, "--admin", help="Grant admin role."),
) -> None:
    """Create a local bearer API token (printed once)."""
    roles = ["member", "admin"] if admin else ["member"]
    with _open_components() as (_settings, store, _search_index):
        record, raw_token = store.create_token(label=label, handle=handle, roles=roles)
    typer.echo(f"Created token {record.id} for @{record.handle} ({record.label})")
    typer.echo(f"Token (save now, shown once): {raw_token}")


@token_app.command("list")
def token_list() -> None:
    """List local API token metadata (secrets are never stored)."""
    with _open_components() as (_settings, store, _search_index):
        tokens = store.list_tokens()
    if not tokens:
        typer.echo("No tokens found.")
        return
    for tok in tokens:
        state = "REVOKED" if tok.revoked else "active"
        typer.echo(
            f"{tok.id}  @{tok.handle:<14}  {tok.token_prefix}...  [{state}]  {tok.label}"
        )


@token_app.command("revoke")
def token_revoke(token_id: str) -> None:
    """Revoke a local API token by ID."""
    with _open_components() as (_settings, store, _search_index):
        ok = store.revoke_token(token_id)
    if not ok:
        typer.echo(f"Token not found: {token_id}")
        raise typer.Exit(code=1)
    typer.echo(f"Revoked token {token_id}")


@hook_app.command("submit")
def hook_submit(
    url: str | None = typer.Option(None, help="Org Atlas server URL (or ORG_ATLAS_URL)."),
    token: str | None = typer.Option(None, help="Bearer token (or ORG_ATLAS_TOKEN)."),
    subject: str | None = typer.Option(None, help="Subject name (defaults to repo name)."),
    subject_type: SubjectType = typer.Option(SubjectType.REPO, "--subject-type", help="Subject type."),
    relation: RelationType = typer.Option(RelationType.MAINTAINS, help="Relation type."),
    label: str | None = typer.Option(
        None,
        help="Special source label (e.g. git_hook:pre_commit, git_hook:pre_push, agent_pre_push).",
    ),
    summary: str | None = typer.Option(
        None,
        help="Concise, secret-free summary (or ORG_ATLAS_SUMMARY). Auto-built from git metadata if omitted.",
    ),
    ref: str | None = typer.Option(None, help="Deduplication reference_ref."),
    handle: str | None = typer.Option(None, help="Target person handle (defaults to token owner)."),
    staged: bool = typer.Option(False, "--staged", help="Inspect staged changes (pre-commit mode)."),
    sync_repo: bool = typer.Option(
        True,
        "--sync-repo/--no-sync-repo",
        help="Also scan and sync repo ADRs and interactions when present.",
    ),
    strict: bool = typer.Option(False, "--strict", help="Exit non-zero if submission fails or token is missing."),
    repo: Path = typer.Option(Path("."), help="Git repository path."),
) -> None:
    """Submit an inferred responsibility update from a git hook (fail-open unless --strict)."""
    try:
        result = submit_hook_update(
            repo_dir=repo,
            url=url,
            token=token,
            subject_name=subject,
            subject_type=subject_type,
            relation=relation,
            label=label,
            summary=summary,
            reference_ref=ref,
            person_handle=handle,
            staged=staged,
            strict=strict,
            sync_repo=sync_repo,
        )
    except RuntimeError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc

    if result.get("sent"):
        dedup = result.get("response", {}).get("deduplicated", False)
        status = "deduplicated" if dedup else "recorded"
        typer.echo(f"Org Atlas hook update {status} (source={result['source']})")
    else:
        typer.echo(f"Org Atlas hook skipped: {result.get('reason')}")


@hook_app.command("install")
def hook_install(
    hook: str = typer.Option("pre-commit", "--hook", help="Hook type: pre-commit or pre-push."),
    label: str | None = typer.Option(None, help="Custom source label recorded by this hook."),
    repo: Path = typer.Option(Path("."), help="Git repository path."),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing non-Org-Atlas hook."),
) -> None:
    """Install a managed optional Org Atlas git hook."""
    try:
        path = install_git_hook(repo, hook_name=hook, label=label, force=force)
    except (ValueError, FileExistsError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    typer.echo(f"Installed Org Atlas {hook} hook at {path}")


@hook_app.command("uninstall")
def hook_uninstall(
    hook: str = typer.Option("pre-commit", "--hook", help="Hook type: pre-commit or pre-push."),
    repo: Path = typer.Option(Path("."), help="Git repository path."),
) -> None:
    """Uninstall a managed Org Atlas git hook."""
    try:
        removed = uninstall_git_hook(repo, hook_name=hook)
    except ValueError as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if not removed:
        typer.echo(f"No managed Org Atlas {hook} hook found.")
        return
    typer.echo(f"Removed Org Atlas {hook} hook.")


@app.command()
def scan(
    repo: Path = typer.Argument(Path("."), help="Path to local repository to scan."),
    subject: str | None = typer.Option(None, "--subject", help="Subject name (defaults to folder name)."),
    subject_type: SubjectType = typer.Option(SubjectType.REPO, "--subject-type", help="Subject type."),
    url: str | None = typer.Option(None, "--url", help="Remote Org Atlas URL (pushes over HTTP if set)."),
    token: str | None = typer.Option(None, "--token", help="Bearer token for --url (or ORG_ATLAS_TOKEN)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print discovered items without saving."),
) -> None:
    """Scan a repository for structured ADRs, .org-atlas.json, and internal dependencies."""
    resolved = repo.resolve()
    name = (subject or resolved.name).strip()
    if url:
        resolved_token = token or HookSettings().token
        if not resolved_token:
            typer.echo("Missing bearer token: pass --token or set ORG_ATLAS_TOKEN.", err=True)
            raise typer.Exit(code=1)
        if dry_run:
            decisions, interactions = scan_repository(resolved, subject_name=name, subject_type=subject_type)
            typer.echo(f"[dry-run] {name}: {len(decisions)} decision(s), {len(interactions)} interaction(s)")
            return
        res = sync_repo_metadata(
            repo_dir=resolved,
            url=url,
            token=resolved_token,
            subject_name=name,
            subject_type=subject_type,
            strict=True,
        )
        typer.echo(
            f"Synced {name} to {url}: {res['decisions_sent']} decision(s), "
            f"{res['interactions_sent']} interaction(s)"
        )
        return

    with _open_components() as (_settings, store, _search_index):
        known = {s.name for s in store.list_subjects()}
        decisions, interactions = scan_repository(
            resolved,
            subject_name=name,
            subject_type=subject_type,
            known_subjects=known,
        )
        if not dry_run:
            for dec in decisions:
                store.upsert_decision(
                    subject_name=dec.subject_name,
                    subject_type=dec.subject_type,
                    adr_key=dec.adr_key,
                    title=dec.title,
                    context=dec.context,
                    decision=dec.decision,
                    consequences=dec.consequences,
                    status=dec.status,
                    author_handle=dec.author_handle,
                    source="cli:scan",
                    source_path=dec.source_path,
                    source_url=dec.source_url,
                    decided_at=dec.decided_at,
                )
            for inter in interactions:
                store.propose_interaction(
                    source_subject_name=inter.source_subject_name,
                    source_subject_type=inter.source_subject_type,
                    target_subject_name=inter.target_subject_name,
                    target_subject_type=inter.target_subject_type,
                    relation=inter.relation,
                    summary=inter.summary,
                    protocol=inter.protocol,
                    source="cli:scan",
                    reference_ref=inter.reference_ref,
                    created_by="cli:scan",
                    status=ResponsibilityStatus.INFERRED,
                    confidence=inter.confidence,
                )
    prefix = "[dry-run] " if dry_run else ""
    typer.echo(f"{prefix}{name}: {len(decisions)} decision(s), {len(interactions)} interaction(s)")
