"""Turning Altium files into snapshots, text and change lists."""

from __future__ import annotations

import hashlib
import tempfile
from collections import Counter

from altium_visual_diff.altium import (
    SCH,
    Change,
    NotAltiumError,
    _kind_of,
    _load,
    _write_temp,
    candidate_kind,
    diff_snapshots,
    dump_snapshot,
    snapshot_pcb,
    snapshot_schematic,
)
from altium_visual_diff.libraries import HEADER, changed_parts, lib_kind, library_text, part_digests
from altium_visual_diff.textdocs import normalized_text, snapshot_text, text_kind

from . import rules
from .sources import LIBRARY, TEXT, AltiumMcpError, Source

MAX_LIMIT = 500
_CACHE_SIZE = 6
_snapshots: dict[tuple[str, str], tuple[str, dict]] = {}


def _digest(source: Source) -> tuple[str, str]:
    return hashlib.sha1(source.data).hexdigest(), source.name.rsplit(".", 1)[-1].lower()


def snapshot(source: Source) -> dict[str, dict[str, dict]]:
    """{section: {key: {"label": str, "props": {name: str}}}} of any supported file (parsed once, then cached)."""
    key = _digest(source)
    if key not in _snapshots:
        if len(_snapshots) >= _CACHE_SIZE:
            _snapshots.pop(next(iter(_snapshots)))
        _snapshots[key] = _build_snapshot(source)
    return _snapshots[key]


def _build_snapshot(source: Source) -> dict:
    try:
        if source.family == TEXT:
            return snapshot_text(source.data, source.name)
        if source.family == LIBRARY:
            parts = sorted(name for name in part_digests(source.data) if name)
            return {"parts": {name: {"label": name, "props": {}} for name in parts}}
        return _document_snapshot(source)
    except NotAltiumError as exc:
        raise AltiumMcpError(str(exc)) from exc
    except AltiumMcpError:
        raise
    except Exception as exc:
        raise AltiumMcpError(f"Could not parse {source.label}: {exc}") from exc


_documents: dict[tuple[str, str], tuple[str, object]] = {}


def open_document(source: Source) -> tuple[str, object]:
    """(kind, parsed schematic/PCB) of a document; the last two are kept because a check needs the same board as the snapshot."""
    key = _digest(source)
    if key not in _documents:
        if len(_documents) >= 2:
            _documents.pop(next(iter(_documents)))
        kind = _kind_of(source.data, source.name)
        with tempfile.TemporaryDirectory(prefix="altium-mcp-") as tmp:
            _documents[key] = (kind, _load(_write_temp(tmp, source.data, kind, "document"))[1])
    return _documents[key]


def _document_snapshot(source: Source) -> dict:
    """Schematic / PCB snapshot; a PCB's rules section is replaced by the full rule parameters (values, scope, priority)."""
    kind, doc = open_document(source)
    if kind == SCH:
        return snapshot_schematic(doc)
    snap = snapshot_pcb(doc)
    snap["rules"] = rules.section(doc)
    return snap


def kind_name(source: Source) -> str:
    return text_kind(source.name) or lib_kind(source.name) or candidate_kind(source.name) or "unknown"


def text_lines(source: Source) -> list[str]:
    """The file as readable lines: a stable dump for documents, the library as text, normalized text for project files."""
    try:
        if source.family == TEXT:
            return normalized_text(source.data, source.name)
        if source.family == LIBRARY:
            return library_text(source.data, source.name).splitlines()
        return dump_snapshot(snapshot(source)).splitlines()
    except NotAltiumError as exc:
        raise AltiumMcpError(str(exc)) from exc


def clamp(limit: int, offset: int) -> tuple[int, int]:
    return max(1, min(int(limit), MAX_LIMIT)), max(0, int(offset))


def page(items: list, limit: int, offset: int) -> dict:
    limit, offset = clamp(limit, offset)
    chunk = items[offset : offset + limit]
    end = offset + len(chunk)
    return {
        "total": len(items),
        "offset": offset,
        "returned": len(chunk),
        "next_offset": end if end < len(items) else None,
        "items": chunk,
    }


def matches(query: str, *texts: str) -> bool:
    needle = query.strip().casefold()
    return not needle or any(needle in text.casefold() for text in texts)


def library_changes(old: Source | None, new: Source | None) -> list[Change]:
    names = {"A": "added", "D": "removed", "M": "changed"}
    changes = []
    for name, status in changed_parts(old.data if old else None, new.data if new else None):
        label = "library header" if name == HEADER else name
        changes.append(Change("parts", names.get(status, "changed"), name, label))
    return changes


def diff_sources(old: Source | None, new: Source | None) -> list[Change]:
    """Object-level changes between two versions of a file (either side may be missing: added / removed file)."""
    reference = new or old
    if reference is None:
        raise AltiumMcpError("Nothing to compare: neither side exists.")
    if reference.family == LIBRARY:
        return library_changes(old, new)
    return diff_snapshots(snapshot(old) if old else None, snapshot(new) if new else None)


def change_to_dict(change: Change) -> dict:
    return {"section": change.section, "action": change.action, "label": change.label, "details": change.details}


def summarize(changes: list[Change]) -> dict:
    counts: dict[str, Counter] = {}
    for change in changes:
        counts.setdefault(change.section, Counter())[change.action] += 1
    return {section: dict(counter) for section, counter in counts.items()}
