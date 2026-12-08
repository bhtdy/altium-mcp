"""Design rules of an Altium project: the rules of every PCB document it contains."""

from __future__ import annotations

from collections import Counter

from altium_visual_diff import bomdiff

from . import content
from .sources import AltiumMcpError, Source, locate, read_source, side_for

_NATURAL = bomdiff.natural


def _pcb_sources(path: str, revision: str) -> list[Source]:
    """The board itself, or every .PcbDoc a .PrjPcb lists (read at ``revision``)."""
    if path.lower().endswith(".pcbdoc"):
        return [read_source(path, revision)]
    if not path.lower().endswith(".prjpcb"):
        raise AltiumMcpError(f"Expected a .PrjPcb project or a .PcbDoc board, got {path}")
    side, rel = side_for(path, revision)
    project = side.read(rel)
    if project is None:
        where = f" at revision {revision!r}" if revision else ""
        raise AltiumMcpError(f"Project {path} not found{where}.")
    boards, outside = bomdiff.documents_of(project, rel, ".pcbdoc")
    root = locate(path).root
    sources = []
    for board in boards:
        data = side.read(board)
        if data is not None:
            label = f"{root / board} @ {revision}" if revision else str(root / board)
            sources.append(Source(data, board.rsplit("/", 1)[-1], label))
    if not sources:
        raise AltiumMcpError(f"{path} lists no readable .PcbDoc" + (f" (outside the working copy: {', '.join(outside)})." if outside else "."))
    return sources


def design_rules(path: str, revision: str = "", kind: str = "", query: str = "", include_disabled: bool = True) -> dict:
    boards = []
    rules: list[dict] = []
    for source in _pcb_sources(path, revision):
        table = content.snapshot(source).get("rules", {})
        boards.append({"pcb": source.label, "rules": len(table)})
        for entry in table.values():
            props = dict(entry["props"])
            rule = {"pcb": source.label, "name": entry["label"], "kind": props.pop("kind", "")}
            rule["enabled"] = props.pop("enabled", "true") == "true"
            rule["priority"] = int(props["priority"]) if props.get("priority", "").isdigit() else None
            props.pop("priority", None)
            rule["applies_to"] = props.pop("scope", "")
            rule["and_scope"] = props.pop("scope2", "")
            rule["parameters"] = props
            rules.append(rule)
    wanted = kind.strip().casefold()
    shown = [
        r for r in rules
        if (include_disabled or r["enabled"])
        and (not wanted or r["kind"].casefold() == wanted)
        and content.matches(query, r["name"], r["kind"], r["applies_to"], r["and_scope"], *r["parameters"].values())
    ]
    shown.sort(key=lambda r: (r["pcb"], r["kind"].casefold(), r["priority"] if r["priority"] is not None else 1 << 30, _NATURAL(r["name"])))
    return {
        "revision": revision or "working tree",
        "boards": boards,
        "kinds": dict(sorted(Counter(r["kind"] for r in rules).items(), key=lambda kv: kv[0].casefold())),
        "shown": shown,
    }
