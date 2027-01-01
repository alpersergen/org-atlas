"""Azure OpenAI embedding provider (supports API key or Entra ID Managed Identity)."""

from __future__ import annotations

from typing import Any

import httpx

from org_atlas.config import Settings
from org_atlas.connectors._common import request_with_retry

_COGNITIVE_SCOPE = "https://cognitiveservices.azure.com/.default"


class AzureOpenAIEmbeddingProvider:
    """Calls an Azure OpenAI embeddings deployment over REST via ``httpx``."""

    name = "azure_openai"

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not settings.azure_openai_endpoint:
            raise ValueError(
                "AzureOpenAIEmbeddingProvider requires ORG_ATLAS_AZURE_OPENAI_ENDPOINT."
            )
        self.settings = settings
        self.endpoint = settings.azure_openai_endpoint.rstrip("/")
        self.deployment = settings.azure_openai_embedding_deployment
        self.api_version = settings.azure_openai_api_version
        self.api_key = settings.azure_openai_api_key
        self.dimensions = settings.embedding_dimensions
        self._client = http_client or httpx.Client(timeout=20.0)
        self._credential: Any = None

    def _auth_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["api-key"] = self.api_key
            return headers

        if self._credential is None:
            try:
                from azure.identity import DefaultAzureCredential
            except ImportError as exc:
                raise RuntimeError(
                    "Set ORG_ATLAS_AZURE_OPENAI_API_KEY or install Managed Identity support: "
                    'pip install "org-atlas[azure]"'
                ) from exc
            self._credential = DefaultAzureCredential()
        token = self._credential.get_token(_COGNITIVE_SCOPE).token
        headers["Authorization"] = f"Bearer {token}"
        return headers

    def embed(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        if self.settings.azure_openai_use_v1_endpoint:
            url = f"{self.endpoint}/openai/v1/embeddings"
        else:
            url = (
                f"{self.endpoint}/openai/deployments/{self.deployment}/embeddings"
                f"?api-version={self.api_version}"
            )
        batch_size = max(1, self.settings.azure_openai_batch_size)
        attempts = max(1, 1 + self.settings.azure_openai_max_retries)
        vectors: list[list[float]] = []
        for start in range(0, len(texts), batch_size):
            chunk = texts[start : start + batch_size]
            body: dict[str, Any] = {"input": chunk}
            if self.settings.azure_openai_use_v1_endpoint:
                body["model"] = self.deployment
            if self.settings.azure_openai_send_dimensions and self.dimensions:
                body["dimensions"] = self.dimensions
            resp = request_with_retry(
                lambda: self._client.post(url, headers=self._auth_headers(), json=body),
                attempts=attempts,
            )
            resp.raise_for_status()
            items = sorted(resp.json()["data"], key=lambda x: x["index"])
            vectors.extend(item["embedding"] for item in items)
        return vectors
