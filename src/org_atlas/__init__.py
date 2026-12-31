"""Org Atlas — self-hostable org responsibility registry and MCP server."""

from org_atlas.config import Settings
from org_atlas.models import (
    EvidenceRecord,
    OrgChartNode,
    Person,
    RelationType,
    Responsibility,
    ResponsibilityStatus,
    SearchHit,
    Subject,
    SubjectType,
)

__version__ = "0.2.0"

__all__ = [
    "__version__",
    "Settings",
    "Person",
    "Subject",
    "SubjectType",
    "Responsibility",
    "RelationType",
    "ResponsibilityStatus",
    "EvidenceRecord",
    "SearchHit",
    "OrgChartNode",
]
