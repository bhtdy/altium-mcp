"""Bill of materials of an Altium project, and its comparison between two revisions."""

from __future__ import annotations

from altium_visual_diff import bomdiff
from altium_visual_diff.altium import NotAltiumError

from .sources import AltiumMcpError, find_projects, side_for

FIELDS = ("item", "name", "description", "manufacturer", "mpn")


def _build(project_path: str, revision: str, other_revision: str | None = None):
    side, rel = side_for(project_path, revision)
    if not rel.lower().endswith(".prjpcb"):
        raise AltiumMcpError(f"Expected a .PrjPcb project file, got {project_path}")
    inputs = bomdiff.gather(side, rel)
    if inputs.project is None:
        where = f" at revision {revision!r}" if revision else ""
        raise AltiumMcpError(f"Project {project_path} not found{where}.")
    other = None
    if other_revision is not None:
        other_side, _ = side_for(project_path, other_revision)
        other = bomdiff.gather(other_side, rel)
        other = other if other.project is not None else None
    try:
        return bomdiff.build_bom(inputs, other)
    except NotAltiumError as exc:
        raise AltiumMcpError(str(exc)) from exc


def _group_key(values: dict) -> tuple:
    return tuple(values[f] for f in FIELDS)


def bom_lines(project_path: str, revision: str = "", group: bool = True) -> dict:
    bom = _build(project_path, revision)
    lines: list[dict] = []
    if group:
        groups: dict[tuple, list[str]] = {}
        for designator, values in bom.components.items():
            groups.setdefault(_group_key(values), []).append(designator)
        for key, designators in groups.items():
            designators.sort(key=bomdiff.natural)
            lines.append({"designators": ", ".join(bomdiff._ranges(designators)), "quantity": len(designators), **dict(zip(FIELDS, key))})
    else:
        for designator, values in bom.components.items():
            lines.append({"designators": designator, "quantity": 1, **{f: values[f] for f in FIELDS}})
    lines.sort(key=lambda line: bomdiff.natural(line["designators"]))
    return {
        "revision": revision or "working tree",
        "components": bom.parts,
        "skipped_not_in_bom": bom.skipped,
        "sheets": bom.sheets,
        "missing_sheets": bom.missing,
        "lines": lines,
    }


def _side_text(segments: list[tuple[str, str]], side: str) -> str:
    keep = ("", "old") if side == "old" else ("", "new")
    return "".join(text for text, kind in segments if kind in keep)


def bom_changes(project_path: str, old_revision: str, new_revision: str, group: bool = True, include_unchanged: bool = False) -> dict:
    old_bom = _build(project_path, old_revision, new_revision)
    new_bom = _build(project_path, new_revision, old_revision)
    rows = bomdiff.compare(old_bom, new_bom)
    counts = {"added": 0, "removed": 0, "changed": 0, "same": 0}
    for row in rows:
        counts[row.status] += 1
    shown = [row for row in (bomdiff.group(rows) if group else rows) if include_unchanged or row.status != "same"]
    lines = []
    for row in shown:
        line = {
            "status": row.status,
            "designators": _side_text(row.cells["designator"], "new" if row.status != "removed" else "old"),
            "quantity": len(row.designators),
            "name": row.label.split("  ", 1)[-1],
        }
        if row.status == "changed":
            line["changes"] = row.details
        else:
            side = "old" if row.status == "removed" else "new"
            line["values"] = {f: _side_text(row.cells[f], side) for f in FIELDS}
        lines.append(line)
    return {
        "old": old_revision or "working tree",
        "new": new_revision or "working tree",
        "parts": f"{old_bom.parts} -> {new_bom.parts}",
        "counts": counts,
        "lines": lines,
    }


def projects_in(folder: str) -> list[str]:
    return [str(p) for p in find_projects(folder)]
