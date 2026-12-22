"""Geometric checks of a routed board, done natively: connectivity against the schematic, shorts, clearance, minimum width, board edge.

This is not Altium's DRC engine: it checks copper (pads, tracks, vias) on the two outer layers. Rule scopes are not evaluated: the lowest
priority 'All' clearance and minimum width rules are applied to everything. Use it to catch real errors early; confirm with Altium's DRC.
"""

from __future__ import annotations

import math
from collections import defaultdict
from pathlib import Path

from altium_monkey import AltiumPcbDoc
from shapely.geometry import LineString, Point, Polygon, box
from shapely.strtree import STRtree

from . import netlist as netlist_module
from .pcbbuild import BOTTOM, TOP, _rule_values, pad_geometry
from .sources import AltiumMcpError


def _shape_pad(g):
    return Point(g["x"], g["y"]).buffer(max(g["w"], g["h"]) / 2) if g["round"] else box(g["x"] - g["w"] / 2, g["y"] - g["h"] / 2, g["x"] + g["w"] / 2, g["y"] + g["h"] / 2)


def _items(pcb):
    """Copper items: dicts with geom, layers, net (name or None), kind, label."""
    names = [n.name for n in pcb.nets]
    net = lambda i: names[i] if i is not None and 0 <= i < len(names) else None
    items = []
    comps = {i: c.designator for i, c in enumerate(pcb.components)}
    for pad in pcb.pads:
        g = pad_geometry(pad)
        ref = comps.get(pad.component_index, "?")
        items.append({"geom": _shape_pad(g), "layers": g["layers"], "net": net(pad.net_index), "kind": "pad", "label": f"{ref}.{pad.designator}", "at": (g["x"], g["y"]), "ref": ref, "pin": str(pad.designator)})
    for t in pcb.tracks:
        layer = int(t.layer)
        if layer not in (TOP, BOTTOM) or getattr(t, "is_keepout", False):
            continue
        items.append({"geom": LineString([(t.start_x_mils, t.start_y_mils), (t.end_x_mils, t.end_y_mils)]).buffer(t.width_mils / 2), "layers": (layer,), "net": net(t.net_index),
                      "kind": "track", "label": f"track {t.width_mils:g}mil", "width": t.width_mils, "at": ((t.start_x_mils + t.end_x_mils) / 2, (t.start_y_mils + t.end_y_mils) / 2)})
    for v in pcb.vias:
        items.append({"geom": Point(v.x_mils, v.y_mils).buffer(v.diameter_mils / 2), "layers": (TOP, BOTTOM), "net": net(v.net_index), "kind": "via", "label": "via", "at": (v.x_mils, v.y_mils)})
    for r in pcb.regions:
        if int(r.layer) in (TOP, BOTTOM) and not r.is_keepout and not r.is_board_cutout and r.net_index is not None and 0 <= r.net_index < len(names):
            exterior = [(p.x_mils, p.y_mils) for p in r.outline_vertices]
            holes = [[(p.x_mils, p.y_mils) for p in ring] for ring in r.hole_vertices]
            items.append({"geom": Polygon(exterior, holes), "layers": (int(r.layer),), "net": names[r.net_index], "kind": "fill", "label": f"{names[r.net_index]} fill", "at": exterior[0]})
    return items


def check(pcb_path: str | Path, project: str | Path | None = None, max_samples: int = 15) -> dict:
    pcb = AltiumPcbDoc.from_file(pcb_path)
    rules = _rule_values(pcb)
    clearance, min_width = rules["clearance"], rules["min_width"]
    items = _items(pcb)
    errors: list[dict] = []
    warnings: list[dict] = []
    notes: list[str] = []

    verts = [(v.x_mils, v.y_mils) for v in pcb.board.outline.vertices]
    outline = Polygon(verts) if len(verts) >= 3 else None
    if outline is not None:
        inner = outline.buffer(-10.0)
        for item in items:
            if not item["geom"].within(outline):
                errors.append({"code": "outside_board", "message": f"{item['label']} is outside the board outline", "at_mils": [round(c, 1) for c in item["at"]]})
            elif not item["geom"].within(inner) and item["kind"] != "pad":
                warnings.append({"code": "edge_clearance", "message": f"{item['label']} is closer than 10 mil to the board edge", "at_mils": [round(c, 1) for c in item["at"]]})

    for item in items:
        if item["kind"] == "track" and item["width"] < min_width - 1e-6:
            errors.append({"code": "min_width", "message": f"track {item['width']:g} mil is below the minimum {min_width:g} mil", "at_mils": [round(c, 1) for c in item["at"]], "net": item["net"]})

    for layer in (TOP, BOTTOM):
        subset = [i for i in items if layer in i["layers"]]
        tree = STRtree([i["geom"] for i in subset])
        seen: set[tuple[int, int]] = set()
        for index, item in enumerate(subset):
            for j in tree.query(item["geom"].buffer(clearance + 1.0)):
                other = subset[int(j)]
                key = (min(index, int(j)), max(index, int(j)))
                if int(j) == index or key in seen:
                    continue
                seen.add(key)
                same_net = item["net"] is not None and item["net"] == other["net"]
                if same_net:
                    continue
                if item["kind"] == "pad" and other["kind"] == "pad" and item["ref"] == other["ref"] and item["net"] is None and other["net"] is None:
                    pass  # unconnected pads of one part: still checked
                distance = item["geom"].distance(other["geom"])
                if distance < clearance - 0.05:
                    code = "short" if distance <= 0 else "clearance"
                    msg = f"{item['label']} ({item['net'] or 'no net'}) and {other['label']} ({other['net'] or 'no net'}) on {'top' if layer == TOP else 'bottom'}: " + (
                        "copper of different nets touches" if code == "short" else f"{distance:.1f} mil apart, rule {clearance:g} mil")
                    errors.append({"code": code, "message": msg, "at_mils": [round(c, 1) for c in item["at"]], "nets": [item["net"], other["net"]], "gap_mils": round(distance, 2)})

    # connectivity: union copper of the same net that touches (same layer, or through a via / through-hole pad)
    by_net: dict[str, list[dict]] = defaultdict(list)
    for item in items:
        if item["net"]:
            by_net[item["net"]].append(item)
    unrouted = []
    for net, group in by_net.items():
        pads = [i for i in group if i["kind"] == "pad"]
        if len(pads) < 2:
            continue
        parent = list(range(len(group)))

        def find(a):
            while parent[a] != a:
                parent[a] = parent[parent[a]]
                a = parent[a]
            return a

        for a in range(len(group)):
            for b in range(a + 1, len(group)):
                if set(group[a]["layers"]) & set(group[b]["layers"]) and group[a]["geom"].distance(group[b]["geom"]) <= 0.05:
                    parent[find(a)] = find(b)
        roots = {find(group.index(p)) for p in pads}
        if len(roots) > 1:
            unrouted.append({"net": net, "islands": len(roots), "pads": [p["label"] for p in pads]})
    for entry in unrouted:
        errors.append({"code": "unrouted", "message": f"net {entry['net']} is in {entry['islands']} separate pieces", "net": entry["net"], "pads": entry["pads"]})

    if project:
        nl = netlist_module.load(Path(project))
        expected = nl.net_of()
        placed = {(i["ref"], i["pin"]): i["net"] for i in items if i["kind"] == "pad"}
        for ref in sorted(set(nl.components) - {r for r, _ in placed}):
            errors.append({"code": "component_missing", "message": f"{ref} is in the schematic but not on the board", "ref": ref})
        for ref in sorted({r for r, _ in placed} - set(nl.components)):
            errors.append({"code": "component_extra", "message": f"{ref} is on the board but not in the schematic", "ref": ref})
        for (ref, pin), net in expected.items():
            if (ref, pin) in placed and placed[(ref, pin)] != net:
                errors.append({"code": "net_mismatch", "message": f"{ref}.{pin}: schematic net {net!r}, board net {placed[(ref, pin)]!r}", "pin": f"{ref}.{pin}"})
        known = {n.name for n in nl.nets}
        for net in sorted({n.name for n in pcb.nets} - known):
            warnings.append({"code": "net_not_in_schematic", "message": f"board net {net!r} is not in the schematic"})
    else:
        notes.append("no project given: the board was not compared with the schematic netlist")

    count = lambda code: sum(1 for e in errors if e["code"] == code)
    return {
        "rules_used": rules,
        "summary": {"components": len(pcb.components), "nets": len({i["net"] for i in items if i["net"]}), "pads": sum(1 for i in items if i["kind"] == "pad"),
                    "tracks": sum(1 for i in items if i["kind"] == "track"), "vias": sum(1 for i in items if i["kind"] == "via"),
                    "errors": len(errors), "warnings": len(warnings), "unrouted_nets": count("unrouted"), "clearance": count("clearance"), "shorts": count("short")},
        "errors": errors[: max_samples * 4] if max_samples else errors,
        "errors_truncated": max(0, len(errors) - max_samples * 4) if max_samples else 0,
        "warnings": warnings[:max_samples],
        "notes": notes,
    }
