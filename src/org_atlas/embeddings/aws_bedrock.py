"""Amazon Bedrock embedding provider (Titan Text Embeddings v2 by default).

Requires ``pip install "org-atlas[aws]"`` unless a custom ``bedrock_client`` is injected.
"""

from __future__ import annotations

import json
from typing import Any

from org_atlas.config import Settings


class AwsBedrockEmbeddingProvider:
    """Generates embeddings using AWS Bedrock ``bedrock-runtime:invoke_model``."""

    name = "aws_bedrock"

    def __init__(
        self,
        settings: Settings,
        *,
        bedrock_client: Any = None,
    ) -> None:
        self.settings = settings
        self.region = settings.aws_region
        self.model_id = settings.aws_bedrock_embedding_model_id
        self.dimensions = settings.embedding_dimensions
        self._client = bedrock_client

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                import boto3
            except ImportError as exc:
                raise RuntimeError(
                    'AWS Bedrock embeddings require: pip install "org-atlas[aws]"'
                ) from exc
            self._client = boto3.client("bedrock-runtime", region_name=self.region)
        return self._client

    def embed(self, text: str) -> list[float]:
        client = self._get_client()
        payload: dict[str, Any] = {"inputText": text}
        if "titan-embed-text-v2" in self.model_id and self.dimensions:
            payload["dimensions"] = self.dimensions
            payload["normalize"] = True

        resp = client.invoke_model(
            modelId=self.model_id,
            contentType="application/json",
            accept="application/json",
            body=json.dumps(payload).encode("utf-8"),
        )
        raw_body = resp["body"].read() if hasattr(resp["body"], "read") else resp["body"]
        data = json.loads(raw_body)
        return list(data["embedding"])

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(text) for text in texts]
