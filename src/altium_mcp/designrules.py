"""Design rules of an Altium project: the rules of every PCB document it contains."""

from __future__ import annotations

from collections import Counter
from datetime import datetime
from pathlib import Path

from altium_visual_diff import bomdiff

from . import content, drccheck, drcreport
from .sources import AltiumMcpError, Source, locate, read_source, side_for

_NATURAL = bomdiff.natural
STALE_AFTER_SECONDS = 120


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


def _report_summary(report: drcreport.Report, pcb: Path, rules: list[dict], max_samples: int) -> dict:
    """What an Altium DRC report says, and whether it still describes this board."""
    report_time = report.path.stat().st_mtime
    board_time = pcb.stat().st_mtime
    older = report_time < board_time - STALE_AFTER_SECONDS  # the board is normally saved a few seconds after the DRC run, not edited
    consistency = drcreport.compare_with_rules(report, rules)
    current = not older and consistency["consistent"]
    return {
        "path": str(report.path),
        "run_at": f"{report.date} {report.time}".strip(),
        "board_last_modified": datetime.fromtimestamp(board_time).strftime("%Y-%m-%d %H:%M:%S"),
        "rules_checked": len(report.rules),
        "violations": report.violations,
        "waived_violations": report.waived,
        "pcb_health_issues": report.health_issues,
        "current": current,
        "older_than_board": older,
        **{k: v for k, v in consistency.items() if k != "consistent"},
        "violated_rules": [
            {"rule": r.text, "violations": r.violations, "examples": r.items[:max_samples]} for r in report.rules if r.violations
        ],
    }


def check_rules(path: str, revision: str = "", max_samples: int = 10, native: bool = True) -> dict:
    """Have the design rules been followed? Altium's DRC report (when there is one) plus exact native checks of the single-object rules."""
    boards, notes = [], []
    project_folder = Path(path).expanduser().resolve().parent
    for source in _pcb_sources(path, revision):
        kind, doc = content.open_document(source)
        board = {"pcb": source.label}
        report_info = None
        if revision:
            board["drc_report"] = None
            notes.append("DRC reports are outputs on disk, so they are not used for a historical revision.")
        else:
            pcb = Path(source.label)
            rules = [
                {"name": r.name, "kind": r.rule_kind, "scope": r.scope1_expression, "scope2": r.scope2_expression, "values": {str(k).upper(): v for k, v in r.raw_record.items()}}
                for r in doc.rules if r.enabled is not False
            ]
            reports = drcreport.find_reports(pcb, [project_folder])
            if reports:
                report_info = _report_summary(reports[0], pcb, rules, max_samples)
                report_info["other_reports"] = len(reports) - 1
            board["drc_report"] = report_info
        found = drccheck.check(doc, max_samples) if native else None
        board["native_checks"] = found
        total = (report_info["violations"] if report_info else 0) + (found["violations"] if found else 0)
        if total:
            board["status"] = "violations"
        elif report_info and report_info["current"]:
            board["status"] = "passed"
        elif report_info:
            board["status"] = "report_stale"
        else:
            board["status"] = "unverified"
        boards.append(board)
    order = ["violations", "report_stale", "unverified", "passed"]
    return {
        "revision": revision or "working tree",
        "status": min((b["status"] for b in boards), key=order.index),
        "status_meaning": {
            "violations": "the DRC report and/or the native checks found violations",
            "passed": "a current Altium DRC report (not older than the board, and every entry matches one of the board's rules) reports no violations, and the native checks agree",
            "report_stale": "no violations found, but the DRC report is more than 2 minutes older than the board or lists rules the board no longer has: re-run the DRC in Altium",
            "unverified": "no violations found by the native checks, but there is no DRC report; clearance, short-circuit, unrouted nets and the other relational rules were NOT checked",
        },
        "boards": boards,
        "notes": sorted(set(notes)),
    }
