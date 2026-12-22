import json
from pathlib import Path

import pytest
from altium_monkey import AltiumPcbDoc

from altium_mcp import footprints, netlist, pcbbuild, pcbcheck, projectfile, schbuild, symbols


@pytest.fixture(scope="module")
def project(tmp_path_factory) -> Path:
    t = tmp_path_factory.mktemp("proj")
    symbols.build_schlib([
        {"name": "RES", "kind": "resistor", "designator": "R?", "pins": [{"number": "1"}, {"number": "2"}], "footprint": "R0603"},
        {"name": "CAP", "kind": "capacitor", "designator": "C?", "pins": [{"number": "1"}, {"number": "2"}], "footprint": "R0603"},
        {"name": "OPA", "kind": "ic", "designator": "U?", "footprint": "SO8", "pins": [
            {"number": i + 1, "name": n, "type": ty, "side": s}
            for i, (n, ty, s) in enumerate([("IN", "input", "left"), ("EN", "input", "left"), ("OUT", "output", "right"), ("VCC", "power", "top"), ("GND", "power", "bottom"), ("FB", "input", "right")])]},
        {"name": "HDR", "kind": "connector", "designator": "J?", "footprint": "HDR3", "pins": [{"number": i + 1, "name": f"P{i + 1}"} for i in range(3)]},
        {"name": "PFET", "kind": "pfet", "designator": "Q?", "footprint": "R0603", "pins": [{"number": "1", "role": "gate"}, {"number": "2", "role": "source"}, {"number": "3", "role": "drain"}]},
    ], t / "parts.SchLib")
    footprints.build_pcblib([
        {"name": "R0603", "kind": "chip", "size": "0603"},
        {"name": "SO8", "kind": "dual", "pins": 8, "pitch": 1.27, "pad_w": 0.6, "pad_l": 1.6, "span": 5.4, "body_l": 3.9, "body_w": 4.9},
        {"name": "HDR3", "kind": "header", "pins": 3},
    ], t / "parts.PcbLib")
    spec = {"title": "T", "components": [
        {"ref": "U1", "symbol": "OPA", "parameters": {"Manufacturer Part Number": "X"}}, {"ref": "R1", "symbol": "RES", "value": "10k"},
        {"ref": "R2", "symbol": "RES", "value": "1k"}, {"ref": "C1", "symbol": "CAP", "value": "100n"}, {"ref": "J1", "symbol": "HDR"}],
        "nets": {"VCC": ["J1.1", "U1.4", "C1.1"], "GND": ["J1.2", "U1.5", "C1.2", "R2.2"], "SIG": ["J1.3", "R1.1"], "MID": ["R1.2", "U1.1", "R2.1"], "OUTN": ["U1.3"]},
        "no_connect": ["U1.2", "U1.6"]}
    schbuild.build_sheet(t / "Main.SchDoc", spec, {"parts": t / "parts.SchLib"})
    projectfile.create_project(t, "T", documents=["Main.SchDoc"])
    return t / "T.PrjPcb"


def test_netlist_compiles_nets_and_no_connects(project):
    nl = netlist.load(project)
    nets = {n.name: sorted(f"{r}.{p}" for r, p in n.pins) for n in nl.nets}
    assert nets["MID"] == ["R1.2", "R2.1", "U1.1"] and nets["GND"] == ["C1.2", "J1.2", "R2.2", "U1.5"]
    assert nl.no_connect == {("U1", "2"), ("U1", "6")}
    assert {c.footprint for c in nl.components.values()} == {"R0603", "SO8", "HDR3"}


def test_schematic_check_flags_real_problems(project):
    result = netlist.check(netlist.load(project))
    codes = {e["code"] for e in result["errors"]}
    assert codes == {"single_pin_net"}  # OUTN reaches only U1.3; the no-connect pins are accepted
    assert {w["code"] for w in result["warnings"]} >= {"missing_parameter", "pad_without_pin"}


def test_cross_sheet_net_needs_a_port(tmp_path):
    symbols.build_schlib([{"name": "RES", "kind": "resistor", "designator": "R?", "pins": [{"number": "1"}, {"number": "2"}], "footprint": "R0603"}], tmp_path / "p.SchLib")
    libs = {"p": tmp_path / "p.SchLib"}
    a = {"components": [{"ref": "R1", "symbol": "RES"}], "nets": {"X": ["R1.1"], "GND": ["R1.2"]}, "ports": ["X"]}
    b = {"components": [{"ref": "R2", "symbol": "RES"}], "nets": {"X": ["R2.1"], "GND": ["R2.2"]}}
    schbuild.build_sheet(tmp_path / "A.SchDoc", a, libs)
    schbuild.build_sheet(tmp_path / "B.SchDoc", b, libs)
    projectfile.create_project(tmp_path, "P", documents=["A.SchDoc", "B.SchDoc"])
    assert "split_net" in {e["code"] for e in netlist.check(netlist.load(tmp_path / "P.PrjPcb"))["errors"]}
    b["ports"] = ["X"]
    schbuild.build_sheet(tmp_path / "B.SchDoc", b, libs)
    result = netlist.check(netlist.load(tmp_path / "P.PrjPcb"))
    assert "split_net" not in {e["code"] for e in result["errors"]}
    assert {n.name: len(n.pins) for n in netlist.load(tmp_path / "P.PrjPcb").nets}["X"] == 2


def test_spec_errors_are_clear(project, tmp_path):
    with pytest.raises(schbuild.SheetSpecError, match="no pin"):
        schbuild.build_sheet(tmp_path / "x.SchDoc", {"components": [{"ref": "R1", "symbol": "RES"}], "nets": {"A": ["R1.9"]}}, {"p": project.parent / "parts.SchLib"})
    with pytest.raises(symbols.SymbolSpecError, match="exactly 2 pins"):
        symbols.build_schlib([{"name": "X", "kind": "resistor", "pins": [{"number": "1"}]}], tmp_path / "x.SchLib")
    with pytest.raises(footprints.FootprintSpecError, match="unknown chip size"):
        footprints.generate({"name": "X", "kind": "chip", "size": "9999"})


def test_pcb_build_route_and_check(project, tmp_path):
    pcb = tmp_path / "T.PcbDoc"
    placement = {"U1": {"at": [30, 30]}, "R1": {"at": [20, 20], "rot": 90}, "R2": {"at": [40, 20]}, "C1": {"at": [20, 40]}, "J1": {"at": [30, 10]}}
    pcbbuild.build_pcb(project, pcb, placement, [60, 50])
    projectfile.set_rules(pcb, clearance_mil=8, min_width_mil=8, preferred_width_mil=10, via_diameter_mil=24, via_hole_mil=12)
    before = pcbcheck.check(pcb, project)
    assert before["summary"]["unrouted_nets"] == 4
    result = pcbbuild.route(pcb, widths={"VCC": 20, "GND": 20})
    assert result["unrouted_nets"] == [] and set(result["routed"]) == {"VCC", "GND", "SIG", "MID"}
    after = pcbcheck.check(pcb, project)
    assert after["summary"]["errors"] == 0, after["errors"]
    assert after["rules_used"]["via_dia"] == 24 and after["rules_used"]["clearance"] == 8


def test_pcb_check_catches_short_clearance_and_mismatch(project, tmp_path):
    pcb = tmp_path / "T.PcbDoc"
    placement = {"U1": {"at": [30, 30]}, "R1": {"at": [20, 20]}, "R2": {"at": [40, 20]}, "C1": {"at": [20, 40]}, "J1": {"at": [30, 10]}}
    pcbbuild.build_pcb(project, pcb, placement, [60, 50])
    doc = AltiumPcbDoc.from_file(pcb)
    r1 = next(p for p in doc.pads if p.net_index is not None and doc.nets[p.net_index].name == "SIG")
    other = next(p for p in doc.pads if p.net_index is not None and doc.nets[p.net_index].name == "VCC")
    doc.add_track((r1.x_mils, r1.y_mils), (other.x_mils, other.y_mils), width_mils=10, net="SIG")  # a track from a SIG pad into a VCC pad
    doc.add_track((100, 100), (3000, 100), width_mils=10, net="GND")  # runs off the 60 x 50 mm board
    doc.save(pcb)
    codes = {e["code"] for e in pcbcheck.check(pcb, project)["errors"]}
    assert {"short", "outside_board", "unrouted"} <= codes
    json.dumps(pcbcheck.check(pcb, project))


def test_add_documents_is_idempotent(tmp_path):
    from altium_monkey import AltiumSchDoc

    AltiumSchDoc().save(tmp_path / "A.SchDoc")
    AltiumSchDoc().save(tmp_path / "B.SchDoc")
    projectfile.create_project(tmp_path, "P", documents=["A.SchDoc"])
    first = projectfile.add_documents(tmp_path / "P.PrjPcb", ["A.SchDoc", "B.SchDoc"])
    second = projectfile.add_documents(tmp_path / "P.PrjPcb", ["A.SchDoc", "B.SchDoc"])
    assert first["added"] == ["B.SchDoc"] and second["added"] == []


def test_place_connected_puts_parts_next_to_their_pads(project, tmp_path):
    result = pcbbuild.place_connected(project, {"U1": {"at": [40, 30]}, "J1": {"at": [40, 8]}}, [0, 0, 80, 60], gap_mm=0.7)
    placement = result["placement"]
    assert result["unplaced"] == [] and set(placement) == {"U1", "R1", "R2", "C1", "J1"}
    dist = lambda a, b: ((placement[a]["at"][0] - placement[b]["at"][0]) ** 2 + (placement[a]["at"][1] - placement[b]["at"][1]) ** 2) ** 0.5
    assert dist("R1", "U1") < 16 and dist("C1", "U1") < 16  # both sit between the parts they connect, well inside the 80 x 60 mm area
    pcb = tmp_path / "P.PcbDoc"
    pcbbuild.build_pcb(project, pcb, placement, [80, 60])
    errors = pcbcheck.check(pcb, project)["errors"]
    assert not [e for e in errors if e["code"] in ("clearance", "short", "outside_board")]


def test_ground_pour_connects_stitched_pads(project, tmp_path):
    from altium_mcp import pcbpour

    pcb = tmp_path / "T.PcbDoc"
    placement = {"U1": {"at": [30, 30]}, "R1": {"at": [20, 20], "rot": 90}, "R2": {"at": [40, 20]}, "C1": {"at": [20, 40]}, "J1": {"at": [30, 10]}}
    pcbbuild.build_pcb(project, pcb, placement, [60, 50])
    projectfile.set_rules(pcb, clearance_mil=8, min_width_mil=8, preferred_width_mil=10, via_diameter_mil=24, via_hole_mil=12)
    routed = pcbbuild.route(pcb, {"VCC": 20}, skip_nets=["GND"])
    assert routed["unrouted_nets"] == [] and "GND" not in routed["routed"]
    stitched = pcbpour.stitch(pcb, "GND")
    assert stitched["failed"] == [] and stitched["vias_added"] >= 1
    poured = pcbpour.pour(pcb, "GND", "bottom")
    assert poured["regions"] >= 1
    after = pcbcheck.check(pcb, project)
    assert after["summary"]["errors"] == 0, after["errors"]
    with pytest.raises(ValueError, match="already on this layer"):
        pcbpour.pour(pcb, "GND", "bottom")


def test_auto_place_packs_regions_and_reports_overflow(project):
    result = pcbbuild.auto_place(project, {"all": {"rect": [0, 0, 40, 30], "refs": ["U1", "R1", "R2", "C1", "J1"]}})
    assert result["overflow"] == [] and result["unplaced"] == [] and len(result["placement"]) == 5
    tight = pcbbuild.auto_place(project, {"all": {"rect": [0, 0, 8, 6], "refs": ["U1", "R1", "R2", "C1", "J1"]}})
    assert tight["overflow"]
