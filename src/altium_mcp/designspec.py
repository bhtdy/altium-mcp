"""Building a whole design (libraries, schematic sheets, board) from a spec, and validating the result.

The spec is JSON, so a design is reproducible and reviewable as text. Any value that is a string is a path (relative to the spec file) to
a JSON file that holds the real value, which keeps big lists out of the main file:

    {"name": "NanoScaleShield",
     "parameters": {"PROJECT_TITLE": "..."},
     "symbols": "symbols.json",             # list of symbol specs (see symbols.py)
     "footprints": "footprints.json",       # list of footprint specs (see footprints.py)
     "sheets": {"Power": "power.json"},     # sheet specs (see schbuild.py)
     "pcb": {"outline_mm": [70, 60], "placement": "placement.json", "widths": {"VBAT": 20}, "default_width": 10,
             "rules": {"clearance_mil": 8, "min_width_mil": 8, "via_diameter_mil": 24, "via_hole_mil": 12}}}
"""

from __future__ import annotations

import json
from pathlib import Path

from . import footprints, netlist, pcbbuild, pcbcheck, projectfile, schbuild, symbols
from .sources import AltiumMcpError


def _load(spec_path: Path) -> dict:
    def resolve(value):
        if isinstance(value, str) and value.lower().endswith(".json"):
            target = spec_path.parent / value
            if not target.is_file():
                raise AltiumMcpError(f"{spec_path.name}: {value} does not exist")
            return resolve(json.loads(target.read_text(encoding="utf-8")))
        if isinstance(value, dict):
            return {k: resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            return [resolve(v) for v in value]
        return value

    return resolve(json.loads(spec_path.read_text(encoding="utf-8")))


def build(spec_path: str | Path, steps: list[str] | None = None, route: bool = True) -> dict:
    """Run the build steps (libraries, schematic, pcb) of a design spec and return the checks of each."""
    spec_path = Path(spec_path).resolve()
    spec = _load(spec_path)
    folder, name = spec_path.parent, spec["name"]
    steps = steps or ["libraries", "schematic", "pcb"]
    report: dict = {"project": str(folder / f"{name}.PrjPcb")}
    symbol_lib, footprint_lib = folder / f"{name}.SchLib", folder / f"{name}.PcbLib"
    sheets = spec.get("sheets", {})
    documents = [f"{s}.SchDoc" for s in sheets] + [f"{name}.PcbDoc"]
    project = folder / f"{name}.PrjPcb"
    if not project.exists():
        projectfile.create_project(folder, name, spec.get("parameters"))
    if "libraries" in steps:
        report["symbols"] = symbols.build_schlib(spec.get("symbols", []), symbol_lib)
        report["footprints"] = footprints.build_pcblib(spec.get("footprints", []), footprint_lib)
    if "schematic" in steps:
        libs = {"parts": symbol_lib}
        report["sheets"] = [schbuild.build_sheet(folder / f"{sheet}.SchDoc", sheet_spec, libs, "parts") for sheet, sheet_spec in sheets.items()]
        if not (folder / f"{name}.PcbDoc").exists():
            from altium_monkey import AltiumPcbDoc

            AltiumPcbDoc().save(folder / f"{name}.PcbDoc")
        report["project_file"] = projectfile.add_documents(project, [d for d in documents if (folder / d).is_file()], spec.get("parameters"))
        nl = netlist.load(project)
        report["schematic_check"] = netlist.check(nl)
    if "pcb" in steps:
        pcb_spec = spec.get("pcb")
        if not pcb_spec:
            raise AltiumMcpError("the spec has no 'pcb' section")
        pcb_path = folder / f"{name}.PcbDoc"
        placement = pcb_spec.get("placement")
        if "regions" in pcb_spec:
            placed = pcbbuild.auto_place(project, pcb_spec["regions"], pcb_spec.get("fixed"))
            report["placement"] = {"overflow": placed["overflow"], "unplaced": placed["unplaced"]}
            if placed["overflow"] or placed["unplaced"]:
                raise AltiumMcpError(f"placement incomplete: overflow {placed['overflow']}, unplaced {placed['unplaced']}")
            placement = placed["placement"]
        report["pcb"] = pcbbuild.build_pcb(project, pcb_path, placement, pcb_spec["outline_mm"], pcb_spec.get("silk"))
        if pcb_spec.get("rules"):
            report["rules"] = projectfile.set_rules(pcb_path, **pcb_spec["rules"])
        if route:
            report["route"] = pcbbuild.route(pcb_path, pcb_spec.get("widths"), pcb_spec.get("default_width", 10.0))
        report["pcb_check"] = pcbcheck.check(pcb_path, project)
    return report
