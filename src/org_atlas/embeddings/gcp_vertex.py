"""Google Cloud Vertex AI text embeddings provider (REST via ``httpx``).

Supports explicit bearer token via ``ORG_ATLAS_GCP_ACCESS_TOKEN`` or
Application Default Credentials via ``pip install "org-atlas[gcp]"``.
"""

from __future__ import annotations

from typing import Any

import httpx

from org_atlas.config import Settings

_GCP_CLOUD_SCOPE = "https://www.googleapis.com/auth/cloud-platform"


class GcpVertexEmbeddingProvider:
    """Calls Vertex AI ``:predict`` endpoint for text embeddings."""

    name = "gcp_vertex"

    def __init__(
        self,
        settings: Settings,
        *,
        http_client: httpx.Client | None = None,
    ) -> None:
        if not settings.gcp_project_id:
            raise ValueError(
                "GcpVertexEmbeddingProvider requires ORG_ATLAS_GCP_PROJECT_ID."
            )
        self.settings = settings
        self.project_id = settings.gcp_project_id.strip()
        self.location = settings.gcp_location.strip()
        self.model = settings.gcp_vertex_embedding_model.strip()
        self.dimensions = settings.embedding_dimensions
        self.access_token = settings.gcp_access_token
        self._client = http_client or httpx.Client(timeout=20.0)
        self._credentials: Any = None

    def _auth_headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.access_token:
            headers["Authorization"] = f"Bearer {self.access_token}"
            return headers

        try:
            import google.auth
            from google.auth.transport.requests import Request as GoogleAuthRequest
        except ImportError as exc:
            raise RuntimeError(
                "Set ORG_ATLAS_GCP_ACCESS_TOKEN or install GCP ADC support: "
                'pip install "org-atlas[gcp]"'
            ) from exc

        if self._credentials is None:
            self._credentials, _ = google.auth.default(scopes=[_GCP_CLOUD_SCOPE])
        if not self._credentials.valid:
            self._credentials.refresh(GoogleAuthRequest())
        headers["Authorization"] = f"Bearer {self._credentials.token}"
        return headers

    def embed(self, text: str) -> list[float]:
        return self.embed_batch([text])[0]

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        if not texts:
            return []
        url = (
            f"https://{self.location}-aiplatform.googleapis.com/v1"
            f"/projects/{self.project_id}/locations/{self.location}"
            f"/publishers/google/models/{self.model}:predict"
        )
        body: dict[str, Any] = {
            "instances": [{"content": text} for text in texts],
        }
        if self.dimensions:
            body["parameters"] = {"outputDimensionality": self.dimensions}
        resp = self._client.post(url, headers=self._auth_headers(), json=body)
        resp.raise_for_status()
        predictions = resp.json()["predictions"]
        return [list(pred["embeddings"]["values"]) for pred in predictions]
