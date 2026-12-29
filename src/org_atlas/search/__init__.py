"""Pluggable search / RAG index backends (SQLite, Azure AI Search, OpenSearch, etc.)."""

from org_atlas.search.aws_opensearch import AwsOpenSearchIndex
from org_atlas.search.azure_ai_search import AzureAISearchIndex
from org_atlas.search.base import SearchDocument, SearchIndex
from org_atlas.search.gcp_vertex_search import GcpVertexSearchIndex
from org_atlas.search.store_backed import StoreBackedSearchIndex

__all__ = [
    "SearchDocument",
    "SearchIndex",
    "StoreBackedSearchIndex",
    "AzureAISearchIndex",
    "AwsOpenSearchIndex",
    "GcpVertexSearchIndex",
]
