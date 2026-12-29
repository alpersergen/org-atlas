"""Application configuration powered by environment variables and .env files."""

from __future__ import annotations

from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    # Optional comma-separated hosts allowed by MCP DNS rebinding protection
    # (e.g. "org-atlas.internal,org-atlas.company.com").
    allowed_hosts: list[str] = Field(default_factory=list)

    # Pluggable backend selectors (resolved via entry points in pyproject.toml)
    storage_provider: str = "sqlite"
    sqlite_path: Path = Field(default=Path("./data/org_atlas.db"))
    postgres_dsn: str | None = None
    postgres_schema: str = "public"

    # Search / RAG index backend ("store" reuses SQLite FTS5 + vectors; or "azure_ai_search", etc.)
    search_provider: str = "store"

    auth_provider: str = "local"
    allow_anonymous_local: bool = False
    anonymous_handle: str = "local-dev"

    # Generic OIDC / JWT settings (Azure Entra ID, AWS Cognito, GCP Identity Platform, etc.)
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: str | None = None
    oidc_handle_claim: str = "preferred_username"
    oidc_name_claim: str = "name"
    oidc_email_claim: str = "email"

    # Azure Entra ID shortcut settings (used when ORG_ATLAS_AUTH_PROVIDER=azure_entra)
    azure_tenant_id: str | None = None
    azure_client_id: str | None = None

    # Azure AI Search settings (used when ORG_ATLAS_SEARCH_PROVIDER=azure_ai_search)
    azure_search_endpoint: str | None = None
    azure_search_index_name: str = "org-atlas-responsibilities"
    azure_search_api_key: str | None = None
    azure_search_api_version: str = "2024-07-01"
    azure_search_semantic_config: str | None = "org-atlas-semantic"
    azure_search_use_semantic: bool = True

    # Embeddings backend ("local" or "azure_openai" or custom entry point)
    embedding_provider: str = "local"
    embedding_dimensions: int = 256

    # Azure OpenAI Embeddings settings (used when ORG_ATLAS_EMBEDDING_PROVIDER=azure_openai)
    azure_openai_endpoint: str | None = None
    azure_openai_embedding_deployment: str = "text-embedding-3-small"
    azure_openai_api_key: str | None = None
    azure_openai_api_version: str = "2024-06-01"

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
