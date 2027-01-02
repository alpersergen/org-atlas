"""Org Atlas - self-hostable org responsibility registry and MCP server."""

from importlib.metadata import version as _pkg_version
from pathlib import Path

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

def _load_version() -> str:
    root = Path(__file__).resolve().parents[2]
    version_file = root / "VERSION"
    if version_file.is_file() and (root / "pyproject.toml").is_file():
        return version_file.read_text(encoding="utf-8").strip()
    return _pkg_version("org-atlas")


__version__ = _load_version()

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
