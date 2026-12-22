"""Netlist of a project, compiled natively from its schematics, and ERC-style checks on it."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from altium_monkey import AltiumDesign, AltiumPcbLib, AltiumSchDoc

from .sources import AltiumMcpError

_AUTO_NAME = re.compile(r"^Net[A-Z]\w*_\w+$")
_UNANNOTATED = re.compile(r"^[A-Za-z]+\?$")
_PRIORITY = {"power_port": 0, "net_label": 1, "port": 2}


@dataclass
class Net:
    name: str
    pins: list[tuple[str, str]] = field(default_factory=list)
    pin_types: dict[tuple[str, str], str] = field(default_factory=dict)
    sheets: list[str] = field(default_factory=list)
    names: dict[str, list[str]] = field(default_factory=dict)  # role -> distinct names given by labels, ports, power ports
    auto_named: bool = False


@dataclass
class Component:
    ref: str
    symbol: str
    value: str
    footprint: str
    sheet: str
    parameters: dict[str, str]
    dnp: bool = False


@dataclass
class Netlist:
    project: Path
    components: dict[str, Component]
    nets: list[Net]
    duplicates: list[str]
    no_connect: set[tuple[str, str]]

    def net_of(self) -> dict[tuple[str, str], str]:
        return {pin: net.name for net in self.nets for pin in net.pins}

    def as_dict(self) -> dict[str, list[tuple[str, str]]]:
        return {net.name: net.pins for net in self.nets}


def _sheet_name(sheet_id: str) -> str:
    return sheet_id.rsplit(":", 1)[-1]


def _no_connects(project: Path, sheets: list[str]) -> set[tuple[str, str]]:
    """(ref, pin) of every pin that sits under a No ERC marker."""
    found: set[tuple[str, str]] = set()
    for sheet in sheets:
        path = project.parent / sheet
        if not path.is_file():
            continue
        doc = AltiumSchDoc(path)
        markers = {(round(m.location_mils.x_mils), round(m.location_mils.y_mils)) for m in getattr(doc, "no_ercs", [])}
        if not markers:
            continue
        for info in doc.get_all_pins():
            spot = info.pin.get_hot_spot()
            if (round(spot.x_mils), round(spot.y_mils)) in markers:
                designator = info.component.designator if hasattr(info.component, "designator") else None
                found.add((str(designator or getattr(info.component.record, "designator", "")), str(info.pin.designator)))
    return found


def load(project: str | Path) -> Netlist:
    project = Path(project)
    if not project.is_file() or project.suffix.lower() != ".prjpcb":
        raise AltiumMcpError(f"Expected an existing .PrjPcb project: {project}")
    try:
        payload = AltiumDesign.from_prjpcb(project).to_json(include_indexes=True)
    except Exception as exc:
        raise AltiumMcpError(f"Could not compile {project.name}: {exc}") from exc
    components: dict[str, Component] = {}
    duplicates: list[str] = []
    for c in payload["components"]:
        ref = c["designator"]
        params = dict(c.get("parameters") or {})
        item = Component(ref, c.get("library_ref", ""), c.get("value", ""), c.get("footprint", ""), _sheet_name(c.get("physical_sheet_id", "")), params, bool(c.get("dnp")))
        if ref in components:
            duplicates.append(ref)
        components[ref] = item
    nets: list[Net] = []
    for raw in payload["nets"]:
        net = Net(raw["name"], sheets=sorted({_sheet_name(s) for s in raw.get("source_sheets", [])}))
        for endpoint in raw["endpoints"]:
            role = endpoint["role"]
            if role == "pin":
                key = (endpoint["designator"], str(endpoint["pin"]))
                net.pins.append(key)
                net.pin_types[key] = endpoint.get("pin_type", "")
            elif role in _PRIORITY and endpoint.get("name"):
                bucket = net.names.setdefault(role, [])
                if endpoint["name"] not in bucket:
                    bucket.append(endpoint["name"])
        # Altium names a net by power port, then net label, then port; the compiler's own "NetU1_2" is only a fallback
        for role in sorted(net.names, key=_PRIORITY.get):
            net.name = net.names[role][0]
            break
        else:
            net.auto_named = True
        nets.append(net)
    sheets = [s["filename"] for s in payload["sheets"]]
    return Netlist(project, components, nets, duplicates, _no_connects(project, sheets))


def footprint_pads(folder: Path) -> dict[str, tuple[set[str], str]]:
    """{footprint name: (pad designators, library file name)} of every PcbLib next to the project."""
    pads: dict[str, tuple[set[str], str]] = {}
    for path in sorted(folder.glob("*.PcbLib")):
        for footprint in AltiumPcbLib.from_file(path).footprints:
            pads[footprint.name] = ({str(p.designator) for p in footprint.pads}, path.name)
    return pads


def check(netlist: Netlist, required_parameters: tuple[str, ...] = ("Manufacturer Part Number",)) -> dict:
    """ERC-style checks; returns {"errors": [...], "warnings": [...], "summary": {...}}."""
    errors: list[dict] = []
    warnings: list[dict] = []

    def add(bucket, code, message, **detail):
        bucket.append({"code": code, "message": message, **detail})

    for ref in sorted(set(netlist.duplicates)):
        add(errors, "duplicate_designator", f"{ref} is used by more than one component", ref=ref)
    for ref in sorted(netlist.components):
        if _UNANNOTATED.match(ref):
            add(errors, "unannotated", f"{ref} has no designator number", ref=ref)
    by_name: dict[str, list[Net]] = {}
    for net in netlist.nets:
        by_name.setdefault(net.name, []).append(net)
        distinct = {n for names in net.names.values() for n in names}
        if len(distinct) > 1:
            add(errors, "multiple_net_names", f"one net carries several names: {', '.join(sorted(distinct))}", pins=[f"{r}.{p}" for r, p in net.pins], names=sorted(distinct))
        drivers = [pin for pin, kind in net.pin_types.items() if kind == "OUTPUT"]
        if len(drivers) > 1:
            add(errors, "output_conflict", f"net {net.name}: several outputs drive it", pins=[f"{r}.{p}" for r, p in drivers])
        if len(net.pins) == 1:
            ref, pin = net.pins[0]
            if (ref, pin) in netlist.no_connect:
                continue
            if net.auto_named:
                add(errors, "unconnected_pin", f"{ref}.{pin} is not connected", pin=f"{ref}.{pin}")
            else:
                add(errors, "single_pin_net", f"net {net.name} only reaches {ref}.{pin}", net=net.name, pin=f"{ref}.{pin}")
        elif not net.pins:
            add(warnings, "empty_net", f"net {net.name} has a name but no component pin", net=net.name)
    for name, group in by_name.items():
        if len(group) > 1 and not group[0].auto_named:
            add(errors, "split_net", f"net {name} exists {len(group)} times (sheets {', '.join(sorted({s for n in group for s in n.sheets}))}): nets only join across sheets through ports or power ports", net=name)
    pads = footprint_pads(netlist.project.parent)
    used_pins: dict[str, set[str]] = {}
    for net in netlist.nets:
        for ref, pin in net.pins:
            used_pins.setdefault(ref, set()).add(pin)
    for ref, comp in sorted(netlist.components.items()):
        if not comp.footprint:
            add(errors, "no_footprint", f"{ref} ({comp.symbol}) has no footprint", ref=ref)
        elif comp.footprint not in pads:
            add(errors, "footprint_not_found", f"{ref}: footprint {comp.footprint!r} is not in any PcbLib next to the project", ref=ref, footprint=comp.footprint)
        else:
            footprint_pad_set = pads[comp.footprint][0]
            missing = sorted(used_pins.get(ref, set()) - footprint_pad_set)
            if missing:
                add(errors, "pin_without_pad", f"{ref}: symbol pins {', '.join(missing)} have no pad in {comp.footprint}", ref=ref, pins=missing)
            extra = sorted(footprint_pad_set - used_pins.get(ref, set()))
            if extra:
                add(warnings, "pad_without_pin", f"{ref}: pads {', '.join(extra)} of {comp.footprint} have no symbol pin (fine for thermal pads)", ref=ref, pads=extra)
        for name in required_parameters:
            if not comp.parameters.get(name):
                add(warnings, "missing_parameter", f"{ref} has no {name}", ref=ref, parameter=name)
    summary = {"components": len(netlist.components), "nets": len(netlist.nets), "errors": len(errors), "warnings": len(warnings)}
    return {"summary": summary, "errors": errors, "warnings": warnings}
