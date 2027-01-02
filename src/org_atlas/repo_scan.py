"""Zero-dependency repository scanner for ADRs and subject interactions."""

from __future__ import annotations

import json
import re
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

from org_atlas.connectors.base import DecisionSyncRecord, InteractionSyncRecord
from org_atlas.models import DecisionStatus, InteractionType, SubjectType
from org_atlas.storage.base import slugify

ADR_DIRS = ("docs/adr", "docs/adrs", "adr", "docs/decisions")
MANIFEST_FILENAME = ".org-atlas.json"

_IGNORED_ADR_FILES = {"readme.md", "template.md", "adr-template.md", "index.md"}
_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$", re.MULTILINE)
_META_RE = re.compile(r"^\s*(?:[-*]\s*)?\*{0,2}(status|date|decided|author|authors)\*{0,2}\s*:\s*(.+?)\s*$", re.IGNORECASE)
_ADR_KEY_RE = re.compile(r"(?:^|[^a-z0-9])(adr[-_ ]?\d+|\d{3,5})(?:[^a-z0-9]|$)", re.IGNORECASE)
_DEP_NAME_RE = re.compile(r"^([a-zA-Z0-9][a-zA-Z0-9._-]*)")
_GO_REQUIRE_RE = re.compile(r"^\s*([^\s/]+/[^\s]+|[^\s]+)\s+v[0-9]")

_STATUS_MAP = {
    "proposed": DecisionStatus.PROPOSED,
    "draft": DecisionStatus.PROPOSED,
    "accepted": DecisionStatus.ACCEPTED,
    "approved": DecisionStatus.ACCEPTED,
    "deprecated": DecisionStatus.DEPRECATED,
    "rejected": DecisionStatus.DEPRECATED,
    "superseded": DecisionStatus.SUPERSEDED,
}


def _extract_adr_key(stem: str, title: str) -> str:
    for candidate in (stem, title):
        match = _ADR_KEY_RE.search(candidate)
        if match:
            raw = match.group(1).upper().replace("_", "-").replace(" ", "-")
            return raw if raw.startswith("ADR-") else f"ADR-{raw}"
    return slugify(stem).upper()[:32]


def _parse_status(raw: str | None) -> DecisionStatus:
    if not raw:
        return DecisionStatus.PROPOSED
    lower = raw.strip().lower()
    for token, status in _STATUS_MAP.items():
        if token in lower:
            return status
    return DecisionStatus.PROPOSED


def _parse_sections(body: str) -> dict[str, str]:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in body.splitlines():
        match = _HEADING_RE.match(line)
        if match and len(match.group(1)) >= 2:
            current = match.group(2).strip().lower()
            sections.setdefault(current, [])
            continue
        if current is not None:
            sections[current].append(line)
    return {k: "\n".join(v).strip() for k, v in sections.items()}


def _pick_section(sections: dict[str, str], keys: tuple[str, ...]) -> str:
    for key in keys:
        if sections.get(key):
            return sections[key]
    for sec_name, content in sections.items():
        if content and any(key in sec_name for key in keys):
            return content
    return ""


def parse_adr_markdown(
    text: str,
    *,
    filename: str,
    source_path: str | None = None,
    source_url: str | None = None,
    subject_name: str,
    subject_type: SubjectType = SubjectType.REPO,
) -> DecisionSyncRecord | None:
    """Parse a Nygard/MADR-style markdown ADR into a structured DecisionSyncRecord."""
    if not text.strip():
        return None
    name_lower = Path(filename).name.lower()
    if name_lower in _IGNORED_ADR_FILES:
        return None

    stem = Path(filename).stem
    lines = text.splitlines()
    title = ""
    meta: dict[str, str] = {}
    for line in lines:
        if not title and line.startswith("# "):
            title = line[2:].strip()
            continue
        m = _META_RE.match(line)
        if m:
            meta.setdefault(m.group(1).lower(), m.group(2).strip())

    if not title:
        title = stem.replace("-", " ").replace("_", " ").strip().title()
    adr_key = _extract_adr_key(stem, title)

    sections = _parse_sections(text)
    context = _pick_section(sections, ("context", "context and problem statement", "problem", "background"))
    decision = _pick_section(sections, ("decision", "decision outcome", "chosen option"))
    consequences = _pick_section(sections, ("consequences", "positive consequences", "impact", "trade-offs"))

    if not context and not decision:
        # Fallback for single-body ADRs without standard ## headings
        body_lines = [ln for ln in lines if not ln.startswith("# ") and not _META_RE.match(ln)]
        fallback = "\n".join(body_lines).strip()
        if not fallback:
            return None
        context = fallback[:1000]
        decision = fallback[:1000]
    elif not context:
        context = decision
    elif not decision:
        decision = context

    author_raw = meta.get("author") or meta.get("authors")
    author = author_raw.split(",")[0].strip().lstrip("@") if author_raw else None
    decided_at = meta.get("date") or meta.get("decided")

    return DecisionSyncRecord(
        subject_name=subject_name,
        subject_type=subject_type,
        adr_key=adr_key,
        title=title[:255],
        status=_parse_status(meta.get("status")),
        context=context,
        decision=decision,
        consequences=consequences,
        author_handle=author,
        source_path=source_path,
        source_url=source_url,
        decided_at=decided_at,
    )


def parse_org_atlas_manifest(
    raw_json: str,
    *,
    default_subject: str,
    default_subject_type: SubjectType = SubjectType.REPO,
) -> list[InteractionSyncRecord]:
    """Parse an optional ``.org-atlas.json`` manifest describing subject interactions."""
    data = json.loads(raw_json)
    if not isinstance(data, dict):
        raise ValueError(".org-atlas.json must be a JSON object.")

    source_name = str(data.get("subject") or default_subject).strip()
    raw_src_type = data.get("subject_type")
    source_type = SubjectType(raw_src_type) if raw_src_type else default_subject_type
    records: list[InteractionSyncRecord] = []

    for item in data.get("interactions") or []:
        if not isinstance(item, dict):
            continue
        target = str(item.get("target") or "").strip()
        if not target or slugify(target) == slugify(source_name):
            continue
        rel = InteractionType(str(item.get("relation") or "depends_on").strip().lower())
        tgt_type_raw = item.get("target_type")
        tgt_type = SubjectType(tgt_type_raw) if tgt_type_raw else SubjectType.SERVICE
        protocol = str(item["protocol"]).strip() if item.get("protocol") else None
        summary = str(item.get("summary") or f"{source_name} {rel.value} {target}").strip()
        records.append(
            InteractionSyncRecord(
                source_subject_name=source_name,
                source_subject_type=source_type,
                target_subject_name=target,
                target_subject_type=tgt_type,
                relation=rel,
                protocol=protocol,
                summary=summary,
                reference_ref=f"manifest:{slugify(source_name)}:{rel.value}:{slugify(target)}",
                confidence=0.85,
            )
        )
    return records


def _extract_pyproject_deps(path: Path) -> list[str]:
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    deps: list[str] = []
    project = data.get("project") or {}
    raw_deps = list(project.get("dependencies") or [])
    for group in (project.get("optional-dependencies") or {}).values():
        if isinstance(group, list):
            raw_deps.extend(group)
    for spec in raw_deps:
        if isinstance(spec, str):
            m = _DEP_NAME_RE.match(spec.strip())
            if m:
                deps.append(m.group(1))
    return deps


def _extract_package_json_deps(path: Path) -> list[str]:
    data = json.loads(path.read_text(encoding="utf-8"))
    deps: list[str] = []
    for key in ("dependencies", "peerDependencies"):
        section = data.get(key)
        if isinstance(section, dict):
            deps.extend(str(name) for name in section)
    return deps


def _extract_go_mod_deps(path: Path) -> list[str]:
    deps: list[str] = []
    in_block = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if line.startswith("require ("):
            in_block = True
            continue
        if in_block and line == ")":
            in_block = False
            continue
        candidate = line[len("require "):].strip() if line.startswith("require ") else (line if in_block else "")
        m = _GO_REQUIRE_RE.match(candidate)
        if m:
            deps.append(m.group(1).rsplit("/", 1)[-1])
    return deps


def _extract_csproj_deps(path: Path) -> tuple[list[str], list[str]]:
    """Return (internal_project_refs, package_refs) from a .csproj file."""
    root = ET.fromstring(path.read_text(encoding="utf-8"))
    project_refs: list[str] = []
    package_refs: list[str] = []
    for elem in root.iter():
        tag = elem.tag.rsplit("}", 1)[-1]
        inc = elem.attrib.get("Include")
        if not inc:
            continue
        if tag == "ProjectReference":
            project_refs.append(Path(inc.replace("\\", "/")).stem)
        elif tag == "PackageReference":
            package_refs.append(inc.strip())
    return project_refs, package_refs


def has_repo_metadata(repo_dir: Path) -> bool:
    """Return True if the repo has ADRs, .org-atlas.json, or supported dependency manifests."""
    if (repo_dir / MANIFEST_FILENAME).is_file():
        return True
    for rel in ADR_DIRS:
        adr_dir = repo_dir / rel
        if adr_dir.is_dir() and any(
            p.name.lower() not in _IGNORED_ADR_FILES for p in adr_dir.glob("*.md")
        ):
            return True
    for manifest in ("pyproject.toml", "package.json", "go.mod"):
        if (repo_dir / manifest).is_file():
            return True
    return any(repo_dir.glob("*.csproj"))


def detect_manifest_dependencies(
    repo_dir: Path,
    *,
    subject_name: str,
    subject_type: SubjectType = SubjectType.REPO,
    known_subjects: set[str] | None = None,
) -> list[InteractionSyncRecord]:
    """Detect internal dependencies from standard manifests (filtering by known_subjects)."""
    self_slug = slugify(subject_name)
    known_map = {slugify(s): s for s in (known_subjects or set())}
    results: list[InteractionSyncRecord] = []
    seen_targets: set[str] = set()

    def add_edge(target: str, proto: str, summary: str, *, require_known: bool = True) -> None:
        t_slug = slugify(target)
        if not t_slug or t_slug == self_slug or t_slug in seen_targets:
            return
        if require_known and t_slug not in known_map:
            return
        resolved_target = known_map.get(t_slug, target)
        seen_targets.add(t_slug)
        results.append(
            InteractionSyncRecord(
                source_subject_name=subject_name,
                source_subject_type=subject_type,
                target_subject_name=resolved_target,
                target_subject_type=SubjectType.REPO,
                relation=InteractionType.DEPENDS_ON,
                protocol=proto,
                summary=summary,
                reference_ref=f"manifest_dep:{self_slug}:{t_slug}",
                confidence=0.65,
            )
        )

    pyproject = repo_dir / "pyproject.toml"
    if pyproject.is_file():
        for dep in _extract_pyproject_deps(pyproject):
            add_edge(dep, "Python package", f"Depends on {dep} (pyproject.toml)")

    pkg_json = repo_dir / "package.json"
    if pkg_json.is_file():
        for dep in _extract_package_json_deps(pkg_json):
            add_edge(dep, "npm package", f"Depends on {dep} (package.json)")

    go_mod = repo_dir / "go.mod"
    if go_mod.is_file():
        for dep in _extract_go_mod_deps(go_mod):
            add_edge(dep, "Go module", f"Depends on {dep} (go.mod)")

    for csproj in sorted(repo_dir.glob("*.csproj")):
        proj_refs, pkg_refs = _extract_csproj_deps(csproj)
        for dep in proj_refs:
            add_edge(dep, ".NET project", f"Project reference to {dep} ({csproj.name})", require_known=False)
        for dep in pkg_refs:
            add_edge(dep, "NuGet package", f"Depends on {dep} ({csproj.name})")

    return results


def scan_repository(
    repo_dir: Path,
    *,
    subject_name: str | None = None,
    subject_type: SubjectType = SubjectType.REPO,
    known_subjects: set[str] | None = None,
) -> tuple[list[DecisionSyncRecord], list[InteractionSyncRecord]]:
    """Scan a local repository for ADRs, .org-atlas.json, and internal dependencies."""
    resolved = repo_dir.resolve()
    name = (subject_name or resolved.name).strip()
    decisions: list[DecisionSyncRecord] = []
    interactions: list[InteractionSyncRecord] = []

    seen_keys: set[str] = set()
    for rel in ADR_DIRS:
        adr_dir = resolved / rel
        if not adr_dir.is_dir():
            continue
        for md in sorted(adr_dir.glob("*.md")):
            text = md.read_text(encoding="utf-8", errors="replace")
            rec = parse_adr_markdown(
                text,
                filename=md.name,
                source_path=f"{rel}/{md.name}",
                subject_name=name,
                subject_type=subject_type,
            )
            if rec is not None and rec.adr_key not in seen_keys:
                seen_keys.add(rec.adr_key)
                decisions.append(rec)

    manifest = resolved / MANIFEST_FILENAME
    if manifest.is_file():
        interactions.extend(
            parse_org_atlas_manifest(
                manifest.read_text(encoding="utf-8"),
                default_subject=name,
                default_subject_type=subject_type,
            )
        )

    existing_targets = {slugify(i.target_subject_name) for i in interactions}
    for dep in detect_manifest_dependencies(
        resolved,
        subject_name=name,
        subject_type=subject_type,
        known_subjects=known_subjects,
    ):
        if slugify(dep.target_subject_name) not in existing_targets:
            interactions.append(dep)

    return decisions, interactions
