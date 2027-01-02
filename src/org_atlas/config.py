"""Application configuration powered by environment variables and .env files."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Annotated

from pydantic import BeforeValidator, Field
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


def _split_list(value: object) -> object:
    """Accept either a JSON list or a comma-separated string for list settings."""
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("["):
            return json.loads(text)
        return [item.strip() for item in text.split(",") if item.strip()]
    return value


StrList = Annotated[list[str], NoDecode, BeforeValidator(_split_list)]


class Settings(BaseSettings):
    """Configuration for an Org Atlas server instance."""

    model_config = SettingsConfigDict(
        env_prefix="ORG_ATLAS_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    host: str = "127.0.0.1"
    port: int = 8765
    # Seconds to wait for open connections (e.g. MCP SSE / keep-alive) to close on shutdown.
    graceful_shutdown_timeout: int = 3
    # Optional comma-separated hosts allowed by MCP DNS rebinding protection
    # (e.g. "org-atlas.internal,org-atlas.company.com").
    allowed_hosts: StrList = Field(default_factory=list)

    # Pluggable backend selectors (resolved via entry points in pyproject.toml)
    storage_provider: str = "sqlite"
    sqlite_path: Path = Field(default=Path("./data/org_atlas.db"))
    postgres_dsn: str | None = None
    postgres_schema: str = "public"
    # Passwordless Azure Database for PostgreSQL: uses a DefaultAzureCredential token as the
    # password (put user=<entra principal> in the DSN). Defaults sslmode to "require".
    postgres_use_entra_auth: bool = False
    postgres_sslmode: str | None = None
    # Azure SQL Database / SQL Server (install org-atlas[azure-sql], plus [azure] for Entra auth)
    azure_sql_connection_string: str | None = None
    azure_sql_schema: str = "dbo"
    azure_sql_use_entra_auth: bool = False

    # Search / RAG index backend ("store", "azure_ai_search", "aws_opensearch", "gcp_vertex_search")
    search_provider: str = "store"

    auth_provider: str = "local"
    allow_anonymous_local: bool = False
    anonymous_handle: str = "local-dev"

    # Generic OIDC / JWT settings (Azure Entra ID, AWS Cognito, GCP Identity Platform, etc.)
    oidc_issuer: str | None = None
    oidc_audience: str | list[str] | None = None
    oidc_jwks_url: str | None = None
    oidc_handle_claim: str = "preferred_username"
    oidc_name_claim: str = "name"
    oidc_email_claim: str = "email"
    oidc_allow_missing_audience: bool = False

    # Azure Entra ID shortcut settings (used when ORG_ATLAS_AUTH_PROVIDER=azure_entra)
    azure_tenant_id: str | None = None
    azure_client_id: str | None = None
    # Confidential client secret used only for Entra ID On-Behalf-Of (OBO) token exchange
    azure_client_secret: str | None = None
    azure_login_host: str = "https://login.microsoftonline.com"

    # Azure AI Search settings (used when ORG_ATLAS_SEARCH_PROVIDER=azure_ai_search)
    azure_search_endpoint: str | None = None
    azure_search_index_name: str = "org-atlas-responsibilities"
    azure_search_api_key: str | None = None
    azure_search_api_version: str = "2024-07-01"
    azure_search_semantic_config: str | None = "org-atlas-semantic"
    azure_search_use_semantic: bool = True
    azure_search_semantic_fallback: bool = True
    # Optional query-time integrated vectorization: Azure AI Search embeds query text with the
    # Azure OpenAI vectorizer. Documents are still embedded client-side with the same deployment.
    azure_search_integrated_vectorization: bool = False
    azure_search_vectorizer_name: str | None = None
    azure_search_batch_size: int = 200

    # Embeddings backend ("local", "azure_openai", "aws_bedrock", "gcp_vertex")
    embedding_provider: str = "local"
    embedding_dimensions: int = 256

    # Azure OpenAI / Microsoft Foundry Embeddings settings
    azure_openai_endpoint: str | None = None
    azure_openai_embedding_deployment: str = "text-embedding-3-small"
    # Model name for the Azure AI Search integrated vectorizer (ada-002 / 3-small / 3-large)
    azure_openai_embedding_model: str = "text-embedding-3-small"
    azure_openai_api_key: str | None = None
    azure_openai_api_version: str = "2024-06-01"
    azure_openai_send_dimensions: bool = True
    azure_openai_use_v1_endpoint: bool = False
    azure_openai_batch_size: int = 64
    azure_openai_max_retries: int = 3

    # Microsoft Graph org-sync settings (connector: `org-atlas sync microsoft_graph`)
    azure_graph_endpoint: str = "https://graph.microsoft.com/v1.0"
    azure_graph_access_token: str | None = None
    azure_graph_page_size: int = 100
    azure_graph_include_guests: bool = False
    # Fetch mailbox time zones (one extra call per user; needs MailboxSettings.Read)
    azure_graph_include_timezone: bool = False

    # Entra ID access-control discovery (connector: `org-atlas sync azure_entra_access`)
    azure_access_include_apps: bool = True
    azure_access_include_groups: bool = True
    azure_access_group_prefixes: StrList = Field(default_factory=list)
    azure_access_include_packages: bool = True
    azure_access_myaccess_url: str = "https://myaccess.microsoft.com"

    # Azure RBAC access-control discovery (connector: `org-atlas sync azure_rbac`)
    azure_rbac_subscription_ids: StrList = Field(default_factory=list)
    azure_rbac_arm_endpoint: str = "https://management.azure.com"
    azure_rbac_access_token: str | None = None
    azure_rbac_include_resource_groups: bool = True

    # Maps external identities (Jira accountId, ADO descriptor/unique name, CODEOWNERS
    # @handle, ...) to Org Atlas handles. JSON object, e.g. {"5b10ac8d82e05b22cc7d4ef5": "deniz@corp.com"}
    identity_map: dict[str, str] = Field(default_factory=dict)

    # Azure DevOps connector settings (connector: `org-atlas sync azure_devops`)
    azure_devops_org_url: str | None = None  # e.g. https://dev.azure.com/contoso
    azure_devops_pat: str | None = None  # Otherwise DefaultAzureCredential
    azure_devops_projects: StrList = Field(default_factory=list)  # comma-separated or JSON; empty = all
    azure_devops_days: int = 90
    azure_devops_include_work_items: bool = True
    azure_devops_wiql: str | None = None
    azure_devops_max_items: int = 1000
    azure_devops_include_project_admins: bool = False
    # Opt-in remote pull of docs/adr/*.md (and adr/, docs/decisions/) and .org-atlas.json
    azure_devops_include_repo_metadata: bool = False

    # Jira connector settings (connector: `org-atlas sync jira`)
    jira_base_url: str | None = None
    jira_email: str | None = None
    jira_api_token: str | None = None
    jira_bearer_token: str | None = None  # Alternative for Jira Data Center / Server PAT
    jira_jql: str = "updated >= -30d ORDER BY updated DESC"
    jira_api_version: str = "3"  # "3" (Jira Cloud) or "2" (Data Center / Server)
    jira_max_results: int = 100
    jira_projects: StrList = Field(default_factory=list)  # comma-separated or JSON keys; empty = all
    jira_max_issues: int = 1000
    jira_include_project_admins: bool = False

    # Telemetry: "none", "azure_monitor" (org-atlas[azure-monitor]) or "otlp" (org-atlas[otel])
    telemetry_exporter: str = "none"
    # Falls back to the APPLICATIONINSIGHTS_CONNECTION_STRING environment variable
    applicationinsights_connection_string: str | None = None

    # AWS settings (Cognito auth, OpenSearch / OpenSearch Serverless search, Bedrock embeddings)
    aws_region: str = "us-east-1"
    aws_cognito_user_pool_id: str | None = None
    aws_cognito_client_id: str | None = None
    aws_opensearch_endpoint: str | None = None
    aws_opensearch_index_name: str = "org-atlas-responsibilities"
    aws_opensearch_service: str = "es"  # "es" (managed) or "aoss" (Serverless)
    aws_opensearch_api_key: str | None = None
    aws_bedrock_embedding_model_id: str = "amazon.titan-embed-text-v2:0"

    # GCP settings (Identity Platform auth, Vertex AI Search, Vertex AI Embeddings)
    gcp_project_id: str | None = None
    gcp_location: str = "us-central1"
    gcp_access_token: str | None = None  # Optional override; defaults to ADC (google-auth)
    gcp_search_location: str = "global"
    gcp_search_datastore_id: str | None = None
    gcp_search_serving_config: str = "default_search"
    gcp_vertex_embedding_model: str = "text-embedding-005"

    # Knowledge hygiene defaults
    stale_after_days: int = 90
    default_inferred_confidence: float = 0.55
    evidence_confidence_boost: float = 0.08
    max_inferred_confidence: float = 0.85


class HookSettings(BaseSettings):
    """Environment configuration for optional git hook submissions."""

    model_config = SettingsConfigDict(env_prefix="ORG_ATLAS_", extra="ignore")

    url: str = "http://127.0.0.1:8765"
    token: str | None = None
    subject: str | None = None
    summary: str | None = None
