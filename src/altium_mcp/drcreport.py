"""Altium Design Rule Check reports (.DRC): parsing, finding the one that belongs to a board, and judging whether it is still current."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from altium_visual_diff.textdocs import decode

# Rule kind of the PCB rule records -> how the report names it.
KIND_LABELS = {
    "Clearance": "Clearance Constraint",
    "Width": "Width Constraint",
    "RoutingVias": "Routing Via",
    "HoleSize": "Hole Size Constraint",
    "MinimumAnnularRing": "Minimum Annular Ring",
    "ShortCircuit": "Short-Circuit Constraint",
    "UnRoutedNet": "Un-Routed Net Constraint",
    "HoleToHoleClearance": "Hole To Hole Clearance",
    "SilkToSolderMaskClearance": "Silk To Solder Mask Clearance",
    "SilkToSilkClearance": "Silk To Silk Clearance",
    "MinimumSolderMaskSliver": "Minimum Solder Mask Sliver",
    "ComponentClearance": "Component Clearance Constraint",
    "Height": "Height Constraint",
    "ViasUnderSMD": "Vias Under SMD Constraint",
    "NetAntennae": "Net Antennae",
    "RoutingLayers": "Routing Layers",
    "PlaneConnect": "Power Plane Connect Rule",
}
# Numbers of a rule that the report prints and the rule record stores: kind -> {report key: record key}.
VALUE_KEYS = {
    "Clearance": {"gap": "GAP"},
    "Width": {"min": "MINLIMIT", "max": "MAXLIMIT"},
    "HoleSize": {"min": "MINLIMIT", "max": "MAXLIMIT"},
    "MinimumAnnularRing": {"minimum": "MINIMUM"},
    "HoleToHoleClearance": {"gap": "GAP"},
}
_UNITS = {"mil": 1.0, "mm": 1000 / 25.4, "in": 1000.0, "inch": 1000.0, "cm": 10000 / 25.4, "um": 1 / 25.4}
_NUMBER = re.compile(r"(-?\d+(?:\.\d+)?)\s*(mil|mm|inch|in|cm|um)?\b", re.IGNORECASE)


def to_mils(text) -> float | None:
    match = _NUMBER.fullmatch(str(text or "").strip())
    if not match:
        return None
    return float(match.group(1)) * _UNITS[(match.group(2) or "mil").lower()]


@dataclass
class ReportRule:
    text: str
    violations: int
    items: list[str] = field(default_factory=list)  # what the report says for each violation

    @property
    def label(self) -> str:
        return KIND_LABELS_REVERSE.get(self.text.split(" (", 1)[0].split("(", 1)[0].strip().casefold(), "")

    @property
    def values(self) -> dict[str, float]:
        found = {}
        for key, value in re.findall(r"(\w+)\s*=\s*(-?\d+(?:\.\d+)?\s*[a-z]*)", self.text):
            number = to_mils(value)
            if number is not None:
                found.setdefault(key.casefold(), number)
        return found


KIND_LABELS_REVERSE = {label.casefold(): kind for kind, label in KIND_LABELS.items()}


@dataclass
class Report:
    path: Path
    pcb_file: str
    date: str
    time: str
    rules: list[ReportRule]
    waived: int
    health_issues: int

    @property
    def violations(self) -> int:
        return sum(r.violations for r in self.rules)


def parse(text: str, path: str | Path = "") -> Report | None:
    lines = text.splitlines()
    if not any(line.startswith("Protel Design System Design Rule Check") for line in lines[:5]):
        return None
    header = {}
    for line in lines[:8]:
        key, sep, value = line.partition(":")
        if sep and key.strip() in ("PCB File", "Date", "Time"):
            header[key.strip()] = value.strip()
    rules: list[ReportRule] = []
    current: ReportRule | None = None
    footer = {"Waived Violations": 0, "PCB Health Issues": 0}
    for line in lines:
        if line.startswith("Processing Rule"):
            current = ReportRule(line.partition(":")[2].strip(), 0)
            rules.append(current)
        elif line.startswith("Rule Violations") and current is not None:
            digits = re.search(r"\d+", line)
            current.violations = int(digits.group()) if digits else 0
            current = None
        elif current is not None and line.strip():
            if line.startswith("   ") and not line.startswith("    " * 3):  # a new violation; deeper indentation continues the previous one
                current.items.append(line.strip())
            elif current.items:
                current.items[-1] += " " + line.strip()
        else:
            key, _, value = line.partition(":")
            if key.strip() in footer and value.strip().isdigit():
                footer[key.strip()] = int(value)
    return Report(Path(path), header.get("PCB File", ""), header.get("Date", ""), header.get("Time", ""), rules, footer["Waived Violations"], footer["PCB Health Issues"])


def _candidate_files(folders: list[Path], depth: int = 3):
    seen = set()
    for folder in folders:
        if not folder.is_dir():
            continue
        base = len(folder.parts)
        for found in folder.rglob("*"):
            if len(found.parts) - base > depth or not found.is_file() or found.suffix.lower() != ".drc":
                continue
            if found not in seen:
                seen.add(found)
                yield found


def find_reports(pcb: Path, extra_folders: list[Path] | None = None) -> list[Report]:
    """The reports that are about ``pcb`` (found under its folder and ``extra_folders``), newest first."""
    reports = []
    for file in _candidate_files([pcb.parent, *(extra_folders or [])]):
        try:
            report = parse(decode(file.read_bytes()), file)
        except OSError:
            continue
        if report is None:
            continue
        named = Path(report.pcb_file.replace("\\", "/")).name.casefold() if report.pcb_file else ""
        if named == pcb.name.casefold() or (not named and pcb.stem.casefold() in file.stem.casefold()):
            reports.append(report)
    return sorted(reports, key=lambda r: r.path.stat().st_mtime, reverse=True)


def compare_with_rules(report: Report, rules: list[dict]) -> dict:
    """Does the report describe the rules the board has now?

    ``rules``: the enabled rules of the board as {"name", "kind", "scope", "scope2", "values": {record key: text}}.
    A report entry that no board rule matches (kind, scope and the numbers it prints) was checked against a rule that has since been
    changed or removed, so the report is stale. A board rule without an entry was not part of that run (Altium's DRC settings can leave
    rules out, or the rule is newer than the report): listed, but it does not make the report stale by itself. Kinds the report does not
    print are not compared.
    """
    pool = [r for r in report.rules if r.label]
    missing, matched = [], set()
    ordered = sorted((r for r in rules if r["kind"] in KIND_LABELS), key=lambda r: r["scope"].strip().casefold() in ("all", "") and r["scope2"].strip().casefold() in ("all", ""))  # specific scopes first
    for rule in ordered:
        expected = {}
        for key, record_key in VALUE_KEYS.get(rule["kind"], {}).items():
            value = to_mils(rule["values"].get(record_key))
            if value is not None:
                expected[key] = value
        scope, scope2 = (re.sub(r"\s+", "", rule[k].casefold()) for k in ("scope", "scope2"))
        specific = scope not in ("all", "") or scope2 not in ("all", "")
        for index, entry in enumerate(pool):
            if index in matched or entry.label != rule["kind"]:
                continue
            text = entry.text.casefold()
            squeezed = re.sub(r"\s+", "", text)
            if specific:
                if (scope not in ("all", "") and scope not in squeezed) or (scope2 not in ("all", "") and scope2 not in squeezed):
                    continue
            elif re.search(r"\b(in|is)[a-z]+[(=]", text):
                continue  # the entry has a scope of its own, which this all-objects rule does not
            values = entry.values
            if any(abs(values.get(key, float("inf")) - value) > 0.001 for key, value in expected.items()):
                continue
            matched.add(index)
            break
        else:
            missing.append(f"{rule['name']} ({rule['kind']})")
    extra = [entry.text for index, entry in enumerate(pool) if index not in matched and not _is_disabled(entry)]
    return {"rules_not_in_report": missing, "report_entries_without_rule": extra, "consistent": not extra}


def _is_disabled(entry: ReportRule) -> bool:
    return "(disabled)" in entry.text.casefold()
