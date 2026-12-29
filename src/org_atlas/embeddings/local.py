"""Zero-dependency local embedding provider using signed feature hashing.

Gives fast, deterministic semantic/fuzzy matching offline without model downloads.
Swap in OpenAI, Azure OpenAI, AWS Bedrock, or GCP Vertex AI by registering an
entry point under ``org_atlas.embeddings``.
"""

from __future__ import annotations

import hashlib
import math
import re

from org_atlas.config import Settings

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_STOPWORDS = frozenset(
    {
        "a",
        "an",
        "and",
        "are",
        "as",
        "at",
        "be",
        "by",
        "for",
        "from",
        "in",
        "is",
        "it",
        "of",
        "on",
        "or",
        "that",
        "the",
        "to",
        "with",
    }
)


class LocalHashEmbeddingProvider:
    """Signed feature-hashing embedder over tokens, bigrams, and character n-grams."""

    name = "local"

    def __init__(self, settings: Settings | None = None, dimensions: int | None = None) -> None:
        self.dimensions = dimensions or (settings.embedding_dimensions if settings else 256)

    def _hash_feature(self, feature: str, weight: float, vec: list[float]) -> None:
        digest = hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest()
        bucket = int.from_bytes(digest[:4], "little") % self.dimensions
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[bucket] += sign * weight

    def embed(self, text: str) -> list[float]:
        vec = [0.0] * self.dimensions
        tokens = [t for t in _TOKEN_RE.findall(text.lower()) if t not in _STOPWORDS]
        if not tokens:
            return vec

        for token in tokens:
            self._hash_feature(f"w:{token}", 1.5, vec)
            # Subword character trigrams catch typos and stem variants (e.g. auth/authentication)
            if len(token) >= 4:
                padded = f"<{token}>"
                for i in range(len(padded) - 2):
                    self._hash_feature(f"c:{padded[i : i + 3]}", 0.35, vec)

        for a, b in zip(tokens, tokens[1:], strict=False):
            self._hash_feature(f"b:{a}_{b}", 1.0, vec)

        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [v / norm for v in vec]
        return vec

    def embed_batch(self, texts: list[str]) -> list[list[float]]:
        return [self.embed(text) for text in texts]
