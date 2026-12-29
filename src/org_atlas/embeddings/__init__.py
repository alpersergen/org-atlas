"""Pluggable embedding providers for semantic responsibility lookup."""

from org_atlas.embeddings.aws_bedrock import AwsBedrockEmbeddingProvider
from org_atlas.embeddings.azure_openai import AzureOpenAIEmbeddingProvider
from org_atlas.embeddings.base import EmbeddingProvider, cosine_similarity
from org_atlas.embeddings.gcp_vertex import GcpVertexEmbeddingProvider
from org_atlas.embeddings.local import LocalHashEmbeddingProvider

__all__ = [
    "EmbeddingProvider",
    "LocalHashEmbeddingProvider",
    "AzureOpenAIEmbeddingProvider",
    "AwsBedrockEmbeddingProvider",
    "GcpVertexEmbeddingProvider",
    "cosine_similarity",
]
