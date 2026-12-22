"""Ground pour for a two-layer board: stitching vias for the top-side pads of the net, then a copper fill on one layer that keeps the rule clearance
from everything else. The fill is a solid region computed from the copper that is on the board at that moment: run it after routing, and run it
again (it replaces its own earlier fill) after anything changes."""

from __future__ import annotations

import math
from pathlib import Path

from altium_monkey import AltiumPcbDoc, PcbLayer
from shapely.geometry import LineString, Point, Polygon
from shapely.ops import unary_union

from .pcbbuild import BOTTOM, TOP, _clear_of_others, _pad_shape, _rule_values, pad_geometry

DIRECTIONS = [(math.cos(a), math.sin(a)) for a in (0, math.pi / 2, math.pi, 3 * math.pi / 2, math.pi / 4, 3 * math.pi / 4, 5 * math.pi / 4, 7 * math.pi / 4)]


def _net_name(pcb, index):
    return pcb.nets[index].name if index is not None and 0 <= index < len(pcb.nets) else None


def _all_copper(pcb) -> list[tuple]:
    """(geometry, net, layers) of pads, tracks, vias and regions."""
    names = [n.name for n in pcb.nets]
    items = []
    for pad in pcb.pads:
        g = pad_geometry(pad)
        items.append((_pad_shape(g), _net_name(pcb, pad.net_index), g["layers"]))
    for t in pcb.tracks:
        if int(t.layer) in (TOP, BOTTOM):
            items.append((LineString([(t.start_x_mils, t.start_y_mils), (t.end_x_mils, t.end_y_mils)]).buffer(t.width_mils / 2), _net_name(pcb, t.net_index), (int(t.layer),)))
    for v in pcb.vias:
        items.append((Point(v.x_mils, v.y_mils).buffer(v.diameter_mils / 2), _net_name(pcb, v.net_index), (TOP, BOTTOM)))
    for r in pcb.regions:
        if int(r.layer) in (TOP, BOTTOM) and not r.is_keepout and not r.is_board_cutout and r.net_index is not None and 0 <= r.net_index < len(names):
            exterior = [(p.x_mils, p.y_mils) for p in r.outline_vertices]
            holes = [[(p.x_mils, p.y_mils) for p in ring] for ring in r.hole_vertices]
            items.append((Polygon(exterior, holes), names[r.net_index], (int(r.layer),)))
    return items


def stitch(pcb_path: str | Path, net: str = "GND", max_distance_mil: float = 90.0, mode: str = "all") -> dict:
    """Give every top-side SMD pad of ``net`` a via next to it (joined by a short track), so a bottom fill reaches it.

    mode: "large" only exposed (large) pads, whose thermal vias sit inside the pad (do this before routing so the bottom stays free under them);
    "small" the other pads (do this after routing, so the vias cannot block escape routes); "all" both."""
    pcb_path = Path(pcb_path)
    pcb = AltiumPcbDoc.from_file(pcb_path)
    rules = _rule_values(pcb)
    clearance = rules["clearance"] + 0.5
    via_d, via_h = rules["via_dia"], rules["via_hole"]
    items = _all_copper(pcb)
    outline = Polygon([(v.x_mils, v.y_mils) for v in pcb.board.outline.vertices]).buffer(-(clearance + 8))
    comps = {i: c.designator for i, c in enumerate(pcb.components)}
    done, failed = 0, []
    pads = [p for p in pcb.pads if _net_name(pcb, p.net_index) == net and int(p.layer) == TOP]
    for pad in pads:
        g = pad_geometry(pad)
        center = Point(g["x"], g["y"])
        # a via that already touches this pad's copper counts
        if any(o_net == net and set(o_layers) >= {TOP, BOTTOM} and geom.distance(_pad_shape(g)) <= 0.05 for geom, o_net, o_layers in items):
            continue
        reach = max(g["w"], g["h"]) / 2
        large = min(g["w"], g["h"]) >= 60
        if (mode == "large" and not large) or (mode == "small" and large):
            continue
        if large:  # exposed pad: thermal vias inside it (a 2 x 2 array when it is large enough), if clear of other copper
            span = (min(g["w"], g["h"]) - via_d) / 2 - 2
            offsets = [(-span / 2, -span / 2), (span / 2, -span / 2), (-span / 2, span / 2), (span / 2, span / 2)] if span >= via_d + 6 else [(0.0, 0.0)]
            inside = [(ox, oy) for ox, oy in offsets if _clear_of_others(items, Point(g["x"] + ox, g["y"] + oy).buffer(via_d / 2), (TOP, BOTTOM), net, clearance)]
            for ox, oy in inside:
                pcb.add_via(position_mils=(g["x"] + ox, g["y"] + oy), diameter_mils=via_d, hole_size_mils=via_h, net=net)
                items.append((Point(g["x"] + ox, g["y"] + oy).buffer(via_d / 2), net, (TOP, BOTTOM)))
            if inside:
                done += 1
                continue
        placed = False
        for distance in range(int(reach + via_d / 2 + clearance), int(reach + via_d / 2 + clearance + max_distance_mil), 5):
            for dx, dy in DIRECTIONS:
                x, y = g["x"] + dx * distance, g["y"] + dy * distance
                via = Point(x, y).buffer(via_d / 2)
                if not outline.contains(via):
                    continue
                link = LineString([(g["x"], g["y"]), (x, y)]).buffer(min(8.0, max(4.0, min(g["w"], g["h"]) * 0.8)) / 2)
                if _clear_of_others(items, via, (TOP, BOTTOM), net, clearance) and _clear_of_others(items, link, (TOP,), net, clearance):
                    width = min(8.0, max(4.0, min(g["w"], g["h"]) * 0.8))
                    pcb.add_via(position_mils=(x, y), diameter_mils=via_d, hole_size_mils=via_h, net=net)
                    pcb.add_track((g["x"], g["y"]), (x, y), width_mils=width, layer=PcbLayer.TOP, net=net)
                    items.append((via, net, (TOP, BOTTOM)))
                    items.append((link, net, (TOP,)))
                    placed = True
                    break
            if placed:
                break
        if placed:
            done += 1
        else:
            failed.append(f"{comps.get(pad.component_index, '?')}.{pad.designator}")
    pcb.save(pcb_path)
    return {"net": net, "pads": len(pads), "vias_added": done, "failed": failed}


def pour(pcb_path: str | Path, net: str = "GND", layer: str = "bottom", margin_mil: float = 20.0, min_area_sq_mil: float = 2500.0) -> dict:
    """Fill ``layer`` with copper of ``net`` wherever clearance allows. Islands that touch no copper of the net are dropped."""
    pcb_path = Path(pcb_path)
    pcb = AltiumPcbDoc.from_file(pcb_path)
    rules = _rule_values(pcb)
    clearance = rules["clearance"] + 0.75
    li = BOTTOM if layer.lower().startswith("b") else TOP
    names = [n.name for n in pcb.nets]
    if net not in names:
        raise ValueError(f"net {net!r} is not on the board")
    nid = names.index(net)
    old = [r for r in pcb.regions if r.net_index == nid and int(r.layer) == li and not r.is_keepout and not r.is_board_cutout]
    if old:
        raise ValueError(f"{len(old)} fill region(s) of {net} are already on this layer; rebuild the board (or remove them) before pouring again")
    items = [(g, n, ls) for g, n, ls in _all_copper(pcb) if li in ls]
    outline = Polygon([(v.x_mils, v.y_mils) for v in pcb.board.outline.vertices]).buffer(-margin_mil)
    others = unary_union([g.buffer(clearance) for g, n, _ in items if n != net])
    own = unary_union([g for g, n, _ in items if n == net]) if any(n == net for _, n, _ in items) else None
    fill = outline.difference(others).buffer(-2.0).buffer(2.0)  # opening removes slivers thinner than 4 mil
    parts = list(fill.geoms) if hasattr(fill, "geoms") else [fill]
    kept = 0
    for part in parts:
        if part.is_empty or part.area < min_area_sq_mil or (own is None or not part.buffer(0.5).intersects(own)):
            continue
        polygon = part.simplify(0.3)
        if polygon.geom_type != "Polygon":
            continue
        pcb.add_region(outline_points_mils=[(x, y) for x, y in polygon.exterior.coords[:-1]], hole_points_mils=[[(x, y) for x, y in ring.coords[:-1]] for ring in polygon.interiors],
                       layer=PcbLayer.BOTTOM if li == BOTTOM else PcbLayer.TOP, net=net)
        kept += 1
    pcb.save(pcb_path)
    return {"net": net, "layer": "bottom" if li == BOTTOM else "top", "regions": kept, "dropped_islands": len(parts) - kept, "clearance_mil": round(clearance, 2)}
