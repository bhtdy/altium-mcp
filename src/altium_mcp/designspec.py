"""Building a whole design (libraries, schematic sheets, board) from a spec, and validating the result.

The spec is JSON, so a design is reproducible and reviewable as text. Any value that is a string is a path (relative to the spec file) to
a JSON file that holds the real value, which keeps big lists out of the main file:

    {"name": "NanoScaleShield",
     "output": "..",                      # where the generated files go, relative to the spec (default: next to it)
     "parameters": {"PROJECT_TITLE": "..."},
     "parts": "parts.json",                 # catalog {"R10K": {"symbol", "value", "manufacturer", "mpn", "datasheet", "description", "verified"}}; sheet
                                            # components may say {"ref": "R1", "part": "R10K"} and get the sourcing parameters and a Digi-Key search link
     "symbols": "symbols.json",             # list of symbol specs (see symbols.py)
     "footprints": "footprints.json",       # list of footprint specs (see footprints.py)
     "sheets": {"Power": "power.json"},     # sheet specs (see schbuild.py)
     "pcb": {"outline_mm": [70, 60], "placement": "placement.json", "widths": {"VBAT": 20}, "default_width": 10,
             "rules": {"clearance_mil": 8, "min_width_mil": 8, "via_diameter_mil": 24, "via_hole_mil": 12}}}
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from . import footprints, netlist, pcbbuild, pcbcheck, pcbpour, projectfile, schbuild, symbols
from .sources import AltiumMcpError


def _load(spec_path: Path) -> dict:
    def resolve(value):
        if isinstance(value, str) and value.lower().endswith(".json"):
            target = spec_path.parent / value
            if not target.is_file():
                raise AltiumMcpError(f"{spec_path.name}: {value} does not exist")
            return resolve(json.loads(target.read_text(encoding="utf-8-sig")))
        if isinstance(value, dict):
            return {k: resolve(v) for k, v in value.items()}
        if isinstance(value, list):
            return [resolve(v) for v in value]
        return value

    return resolve(json.loads(spec_path.read_text(encoding="utf-8-sig")))


def _expand(sheet_spec: dict, parts: dict) -> dict:
    """Resolve {"ref": "R1", "part": "R10K"} against the parts catalog: symbol, value and the standard sourcing parameters."""
    spec = dict(sheet_spec)
    components = []
    for comp in spec.get("components", []):
        comp = dict(comp)
        key = comp.pop("part", None)
        if key is not None:
            if key not in parts:
                raise AltiumMcpError(f"{comp.get('ref')}: part {key!r} is not in the parts catalog")
            entry = parts[key]
            comp.setdefault("symbol", entry["symbol"])
            if entry.get("value"):
                comp.setdefault("value", entry["value"])
            params = {"Manufacturer": entry.get("manufacturer", ""), "Manufacturer Part Number": entry["mpn"], "Description": entry.get("description", "")}
            params["Supplier 1"] = "Digi-Key"
            params["Supplier Link 1"] = "https://www.digikey.com/en/products/result?keywords=" + entry["mpn"]
            if entry.get("datasheet"):
                params["Datasheet"] = entry["datasheet"]
            params["Verified"] = entry.get("verified", "No: check the part and its footprint against the manufacturer datasheet before ordering")
            params.update(entry.get("parameters") or {})
            params.update(comp.get("parameters") or {})
            comp["parameters"] = {k: v for k, v in params.items() if v}
        components.append(comp)
    spec["components"] = components
    return spec


def build(spec_path: str | Path, steps: list[str] | None = None, route: bool = True) -> dict:
    """Run the build steps (libraries, schematic, pcb) of a design spec and return the checks of each."""
    spec_path = Path(spec_path).resolve()
    spec = _load(spec_path)
    folder, name = (spec_path.parent / spec.get("output", ".")).resolve(), spec["name"]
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
        report["sheets"] = [schbuild.build_sheet(folder / f"{sheet}.SchDoc", _expand(sheet_spec, spec.get("parts", {})), libs, "parts") for sheet, sheet_spec in sheets.items()]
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
        if "connected" in pcb_spec:
            options = pcb_spec["connected"]
            placed = pcbbuild.place_connected(project, pcb_spec.get("fixed", {}), options["area_mm"], options.get("keepouts_mm"), options.get("gap_mm", 0.7), options.get("edge_mm", 1.5), options.get("groups"), options.get("halos"))
            report["placement"] = {"unplaced": placed["unplaced"]}
            if placed["unplaced"]:
                raise AltiumMcpError(f"placement incomplete, no room for: {placed['unplaced']}")
            placement = placed["placement"]
        elif "regions" in pcb_spec:
            placed = pcbbuild.auto_place(project, pcb_spec["regions"], pcb_spec.get("fixed"))
            report["placement"] = {"overflow": placed["overflow"], "unplaced": placed["unplaced"]}
            if placed["overflow"] or placed["unplaced"]:
                raise AltiumMcpError(f"placement incomplete: overflow {placed['overflow']}, unplaced {placed['unplaced']}")
            placement = placed["placement"]
        report["pcb"] = pcbbuild.build_pcb(project, pcb_path, placement, pcb_spec["outline_mm"], pcb_spec.get("silk"))
        if pcb_spec.get("rules"):
            report["rules"] = projectfile.set_rules(pcb_path, **pcb_spec["rules"])
        if route:
            pour = pcb_spec.get("pour")
            pour_net = pour.get("net", "GND") if pour else None
            priority: list[str] = []
            best: tuple[int, Path, dict] | None = None
            for attempt in range(pcb_spec.get("route_attempts", 4)):
                if attempt:  # start again from the placed board with the nets that failed routed first
                    pcbbuild.build_pcb(project, pcb_path, placement, pcb_spec["outline_mm"], pcb_spec.get("silk"))
                    if pcb_spec.get("rules"):
                        projectfile.set_rules(pcb_path, **pcb_spec["rules"])
                if pour:  # thermal vias inside exposed pads first: they cannot block anything, and routing then stays out from under them
                    report["thermal_vias"] = pcbpour.stitch(pcb_path, pour_net, mode="large")
                routed = pcbbuild.route(pcb_path, pcb_spec.get("widths"), pcb_spec.get("default_width", 10.0), skip_nets=[pour_net] if pour else None, priority=priority)
                routed["attempts"] = attempt + 1
                failed = routed["failed"]
                if best is None or len(failed) < best[0]:
                    keep = pcb_path.with_name(pcb_path.stem + ".best")
                    shutil.copyfile(pcb_path, keep)
                    best = (len(failed), keep, routed)
                if not failed:
                    break
                priority = failed + [n for n in priority if n not in failed]
            shutil.copyfile(best[1], pcb_path)  # keep the attempt with the fewest unrouted nets
            best[1].unlink()
            report["route"] = {**best[2], "attempts": attempt + 1}
            if pour:  # the other stitching vias go in after routing, so they cannot block a pin's escape route
                report["stitch"] = pcbpour.stitch(pcb_path, pour_net, 160.0, mode="small")
                report["pour"] = pcbpour.pour(pcb_path, pour_net, pour.get("layer", "bottom"))
        report["pcb_check"] = pcbcheck.check(pcb_path, project)
    return report
