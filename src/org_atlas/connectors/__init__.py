"""Passive ingestion connectors (Microsoft Graph, Azure DevOps, Jira, ...)."""

from org_atlas.connectors.base import Connector, OwnershipRecord, PersonRecord, SyncReport
from org_atlas.connectors.sync import run_sync

__all__ = ["Connector", "OwnershipRecord", "PersonRecord", "SyncReport", "run_sync"]
