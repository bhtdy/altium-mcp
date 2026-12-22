"""Building a PCB from a project: outline, components with their nets from the schematic netlist, and routed copper."""

from __future__ import annotations

import heapq
import math
from pathlib import Path

import numpy as np
from altium_monkey import AltiumPcbDoc, AltiumPcbLib, PcbLayer
from shapely.geometry import LineString, Point, box

from . import netlist as netlist_module
from .sources import AltiumMcpError

MM = 1 / 0.0254
GRID = 5.0  # mils
TOP, BOTTOM = 1, 32


class PcbSpecError(ValueError):
    pass


def _footprints(folder: Path) -> dict[str, tuple[object, object, str]]:
    found = {}
    for path in sorted(folder.glob("*.PcbLib")):
        lib = AltiumPcbLib.from_file(path)
        for fp in lib.footprints:
            found[fp.name] = (fp, lib, path.name)
    return found


def build_pcb(project: str | Path, pcb_path: str | Path, placement: dict, outline_mm: list | dict, silk: list | None = None) -> dict:
    """Create ``pcb_path`` from the project's netlist.

    placement: {"U1": {"at": [x_mm, y_mm], "rot": 0, "side": "top"}, ...}; every component of the netlist needs an entry.
    outline_mm: [width, height] or {"vertices": [[x, y], ...]}.
    silk: extra top-overlay marks: {"text": "...", "at": [x, y], "height": 1.5} or {"rect": [x0, y0, x1, y1]}.
    """
    project = Path(project)
    nl = netlist_module.load(project)
    library = _footprints(project.parent)
    missing = sorted(set(nl.components) - set(placement))
    if missing:
        raise PcbSpecError("no placement for: " + ", ".join(missing))
    unknown = sorted(set(placement) - set(nl.components))
    if unknown:
        raise PcbSpecError("placement for components that are not in the schematic: " + ", ".join(unknown))
    pcb = AltiumPcbDoc()
    if isinstance(outline_mm, dict):
        pcb.set_outline_vertices_mils([(x * MM, y * MM) for x, y in outline_mm["vertices"]])
    else:
        pcb.set_outline_rectangle_mils(0.0, 0.0, outline_mm[0] * MM, outline_mm[1] * MM)
    pcb.set_origin_to_outline_lower_left()
    net_of = nl.net_of()
    for ref in sorted(nl.components, key=netlist_module_key):
        comp = nl.components[ref]
        if comp.footprint not in library:
            raise PcbSpecError(f"{ref}: footprint {comp.footprint!r} not found in a PcbLib next to the project")
        fp, lib, lib_name = library[comp.footprint]
        spot = placement[ref]
        pad_nets = {pad.designator: net_of[(ref, str(pad.designator))] for pad in fp.pads if (ref, str(pad.designator)) in net_of}
        pcb.add_component_from_pcblib(
            fp, designator=ref, position_mils=(spot["at"][0] * MM, spot["at"][1] * MM), layer="BOTTOM" if spot.get("side") == "bottom" else "TOP",
            rotation_degrees=float(spot.get("rot", 0)), source_pcblib=lib, source_footprint_library=lib_name,
            comment_text=comp.value or comp.symbol, component_parameters={k: v for k, v in comp.parameters.items() if k != "Comment"},
            pad_nets=pad_nets,
        )
    for net in nl.nets:  # nets without pads in a footprint still exist
        if not any(n.name == net.name for n in pcb.nets):
            pcb.add_net(net.name)
    for mark in silk or []:
        if "text" in mark:
            pcb.add_text(text=mark["text"], position_mils=(mark["at"][0] * MM, mark["at"][1] * MM), height_mils=mark.get("height", 1.5) * MM, stroke_width_mils=8.0, layer=PcbLayer.TOP_OVERLAY)
        elif "rect" in mark:
            x0, y0, x1, y1 = (v * MM for v in mark["rect"])
            for a, b in (((x0, y0), (x1, y0)), ((x1, y0), (x1, y1)), ((x1, y1), (x0, y1)), ((x0, y1), (x0, y0))):
                pcb.add_track(a, b, width_mils=8.0, layer=PcbLayer.TOP_OVERLAY)
    Path(pcb_path).parent.mkdir(parents=True, exist_ok=True)
    pcb.save(pcb_path)
    return {"path": str(pcb_path), "components": len(nl.components), "nets": len(nl.nets)}


def netlist_module_key(ref: str):
    import re

    m = re.match(r"([A-Za-z]+)(\d+)", ref)
    return (m.group(1), int(m.group(2))) if m else (ref, 0)


def footprint_extent_mm(fp) -> tuple[float, float, float, float]:
    """Bounding box (x0, y0, x1, y1) in mm of a library footprint's pads and drawn outline, relative to its origin."""
    xs, ys = [], []
    for pad in fp.pads:
        g = pad_geometry(pad)
        xs += [g["x"] - g["w"] / 2, g["x"] + g["w"] / 2]
        ys += [g["y"] - g["h"] / 2, g["y"] + g["h"] / 2]
    for t in getattr(fp, "tracks", []):
        xs += [t.start_x_mils, t.end_x_mils]
        ys += [t.start_y_mils, t.end_y_mils]
    if not xs:
        return (-0.5, -0.5, 0.5, 0.5)
    return (min(xs) / MM, min(ys) / MM, max(xs) / MM, max(ys) / MM)


def place_connected(project: str | Path, fixed: dict, area_mm: list, keepouts_mm: list | None = None, gap_mm: float = 0.7, edge_mm: float = 1.5,
                    group_of: dict[str, list[str]] | None = None, halos: dict[str, float] | None = None) -> dict:
    """Constructive placement: starting from the ``fixed`` components, repeatedly place the unplaced component that is most strongly tied to
    placed ones next to the pads it connects to (nets with many pads and ground count little). Rotation 0 or 90, whichever sits closer.

    fixed: {"U1": {"at": [x, y], "rot": 0}} in mm. area_mm: [x0, y0, x1, y1] the parts may use. keepouts_mm: rectangles to stay out of.
    group_of: {"name": {"rect": [...], "refs": [...]}} confines those refs to a rectangle.
    halos: {"U1": 2.0} extra keep-clear margin (mm) around fixed components, so fine-pitch pins keep escape routes.
    Returns {"placement": {...}, "unplaced": [...]} (unplaced: no free spot within reach).
    """
    from shapely.geometry import box as shbox
    from shapely.strtree import STRtree

    project = Path(project)
    nl = netlist_module.load(project)
    library = _footprints(project.parent)
    net_of = nl.net_of()
    pins_of_net: dict[str, list[tuple[str, str]]] = {}
    for pin, net in net_of.items():
        pins_of_net.setdefault(net, []).append(pin)
    extents = {ref: footprint_extent_mm(library[comp.footprint][0]) for ref, comp in nl.components.items() if comp.footprint in library}
    pad_positions = {}  # ref -> {pin: (x, y)} relative to the component origin, mm
    for ref, comp in nl.components.items():
        fp = library[comp.footprint][0]
        pad_positions[ref] = {str(p.designator): (pad_geometry(p)["x"] / MM, pad_geometry(p)["y"] / MM) for p in fp.pads}
    areas = {ref: list(area_mm) for ref in nl.components}
    for group in (group_of or {}).values():
        for ref in group["refs"]:
            areas[ref] = group["rect"]
    ground = {n for n in pins_of_net if n.upper().startswith(("GND", "AGND", "DGND"))}

    def rotate(x, y, rot):
        return {0: (x, y), 90: (-y, x), 180: (-x, -y), 270: (y, -x)}[rot % 360]

    def footprint_box(ref, at, rot):
        x0, y0, x1, y1 = extents[ref]
        pts = [rotate(x, y, rot) for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return shbox(at[0] + min(xs) - gap_mm / 2, at[1] + min(ys) - gap_mm / 2, at[0] + max(xs) + gap_mm / 2, at[1] + max(ys) + gap_mm / 2)

    placement: dict[str, dict] = {}
    occupied = []
    blocks = [shbox(*k) for k in (keepouts_mm or [])]
    for ref, spot in fixed.items():
        if ref not in nl.components:
            raise PcbSpecError(f"fixed component {ref} is not in the schematic")
        placement[ref] = {"at": list(spot["at"]), "rot": spot.get("rot", 0)}
        occupied.append(footprint_box(ref, spot["at"], spot.get("rot", 0)).buffer((halos or {}).get(ref, 0.0), join_style=2))

    def pad_xy(ref, pin):
        spot = placement[ref]
        dx, dy = rotate(*pad_positions[ref][pin], spot.get("rot", 0))
        return spot["at"][0] + dx, spot["at"][1] + dy

    def pulls(ref):
        """[(weight, (x, y))] of the placed pads this component is connected to."""
        out = []
        for pin, _ in pad_positions[ref].items():
            net = net_of.get((ref, pin))
            if net is None or net in ground:
                continue
            others = [p for p in pins_of_net[net] if p[0] != ref and p[0] in placement]
            if not others:
                continue
            weight = 1.0 / max(1, len(pins_of_net[net]) - 1) ** 0.7
            for other in others:
                out.append((weight, pad_xy(*other), pin))
        return out

    remaining = [r for r in nl.components if r not in placement]
    unplaced = []
    while remaining:
        scored = [(sum(w for w, _, _ in pulls(r)), r) for r in remaining]
        score, ref = max(scored, key=lambda s: (s[0], -remaining.index(s[1])))
        if score == 0:  # nothing placed is connected to anything left: seed the next one in its area
            ref = remaining[0]
            x0, y0, x1, y1 = areas[ref]
            targets = [(1.0, ((x0 + x1) / 2, (y0 + y1) / 2), None)]
        else:
            targets = pulls(ref)
        total = sum(w for w, _, _ in targets) or 1.0
        wanted = (sum(w * p[0] for w, p, _ in targets) / total, sum(w * p[1] for w, p, _ in targets) / total)
        best = None
        x0, y0, x1, y1 = areas[ref]
        step = 0.4
        for ring in range(0, 80):
            radius = ring * step
            count = max(1, int(2 * math.pi * radius / step))
            for k in range(count):
                angle = 2 * math.pi * k / count
                at = (round((wanted[0] + radius * math.cos(angle)) / 0.05) * 0.05, round((wanted[1] + radius * math.sin(angle)) / 0.05) * 0.05)
                for rot in (0, 90):
                    candidate = footprint_box(ref, at, rot)
                    minx, miny, maxx, maxy = candidate.bounds
                    if minx < x0 + edge_mm - gap_mm / 2 or miny < y0 + edge_mm - gap_mm / 2 or maxx > x1 - edge_mm + gap_mm / 2 or maxy > y1 - edge_mm + gap_mm / 2:
                        continue
                    if any(candidate.intersects(o) for o in occupied) or any(candidate.intersects(b) for b in blocks):
                        continue
                    placement[ref] = {"at": list(at), "rot": rot}
                    cost = radius + 0.3 * sum(w * math.hypot(pad_xy(ref, pin)[0] - p[0], pad_xy(ref, pin)[1] - p[1]) for w, p, pin in targets if pin is not None) / total
                    del placement[ref]
                    if best is None or cost < best[0] - 1e-9:
                        best = (cost, at, rot, candidate)
            if best is not None and best[0] <= radius:
                break
        remaining.remove(ref)
        if best is None:
            unplaced.append(ref)
            continue
        placement[ref] = {"at": [round(best[1][0], 3), round(best[1][1], 3)], "rot": best[2]}
        occupied.append(best[3])
    return {"placement": placement, "unplaced": unplaced}


def auto_place(project: str | Path, regions: dict, fixed: dict | None = None, gap_mm: float = 0.8) -> dict:
    """Pack components into rectangular regions, row by row, in the order given.

    regions: {"name": {"rect": [x0, y0, x1, y1] (mm), "refs": ["U1", "C1", ...], "rot": 0}}; ``fixed``: {"J1": {"at": [x, y], "rot": 90}} are kept as is.
    Components of the netlist that are in no region and not fixed are reported. Returns {"placement": {...}, "overflow": [...], "unplaced": [...]}.
    """
    project = Path(project)
    nl = netlist_module.load(project)
    library = _footprints(project.parent)
    placement = {ref: dict(spot) for ref, spot in (fixed or {}).items()}
    overflow: list[str] = []
    for name, region in regions.items():
        x0, y0, x1, y1 = region["rect"]
        rot_default = region.get("rot", 0)
        cursor_x, cursor_y, row_h = x0, y1, 0.0  # fill from the top-left
        for ref in region["refs"]:
            if ref not in nl.components:
                raise PcbSpecError(f"region {name}: {ref} is not in the schematic")
            comp = nl.components[ref]
            if comp.footprint not in library:
                raise PcbSpecError(f"{ref}: footprint {comp.footprint!r} not in a PcbLib")
            ex0, ey0, ex1, ey1 = footprint_extent_mm(library[comp.footprint][0])
            rot = placement.get(ref, {}).get("rot", region.get("rots", {}).get(ref, rot_default))
            if rot % 180 == 90:
                ex0, ey0, ex1, ey1 = -ey1, ex0, -ey0, ex1  # 90 degree rotation of the extent (x' = -y, y' = x)
            width, height = ex1 - ex0, ey1 - ey0
            if cursor_x + width > x1 + 1e-6 and cursor_x > x0:
                cursor_x, cursor_y, row_h = x0, cursor_y - row_h - gap_mm, 0.0
            if cursor_y - height < y0 - 1e-6:
                overflow.append(ref)
                continue
            placement[ref] = {"at": [round(cursor_x - ex0, 3), round(cursor_y - ey1, 3)], "rot": rot}
            cursor_x += width + gap_mm
            row_h = max(row_h, height)
    unplaced = sorted(set(nl.components) - set(placement))
    return {"placement": placement, "overflow": overflow, "unplaced": unplaced}


# ------------------------------------------------------------------------------------------------ geometry of the placed board


def pad_geometry(pad) -> dict:
    """Absolute pad extents in mils (axis-aligned; rotations that are not multiples of 90 use their bounding box)."""
    w, h = pad.top_width / 10000.0, pad.top_height / 10000.0
    rot = float(pad.rotation or 0.0) % 180.0
    if abs(rot - 90.0) < 1e-6:
        w, h = h, w
    elif abs(rot) > 1e-6:
        rad = math.radians(rot)
        w, h = abs(w * math.cos(rad)) + abs(h * math.sin(rad)), abs(w * math.sin(rad)) + abs(h * math.cos(rad))
    layer = int(pad.layer)
    layers = (TOP, BOTTOM) if layer == 74 else (layer,)
    return {"x": pad.x_mils, "y": pad.y_mils, "w": w, "h": h, "layers": layers, "round": int(pad.top_shape) == 1}


def _net_names(pcb) -> list[str]:
    return [n.name for n in pcb.nets]


def _rule_values(pcb) -> dict:
    """Clearance, minimum width and via sizes (mils) from the board's rules (lowest-priority 'All' scope)."""
    from .drccheck import to_mils

    out = {"clearance": 10.0, "min_width": 6.0, "via_dia": 24.0, "via_hole": 12.0}
    best: dict[str, int] = {}
    for rule in pcb.rules:
        if rule.enabled is False or (rule.scope1_expression or "All") != "All":
            continue
        raw = {str(k).upper(): v for k, v in rule.raw_record.items()}
        priority = rule.priority or 1
        pairs = {"Clearance": ("clearance", raw.get("GAP")), "Width": ("min_width", raw.get("MINLIMIT")),
                 "RoutingVias": ("via_dia", raw.get("MINWIDTH")), }
        if rule.rule_kind in pairs and pairs[rule.rule_kind][1]:
            key, value = pairs[rule.rule_kind]
            if key not in best or priority >= best[key]:
                best[key] = priority
                out[key] = to_mils(value) or out[key]
        if rule.rule_kind == "RoutingVias" and raw.get("MINHOLEWIDTH"):
            out["via_hole"] = to_mils(raw["MINHOLEWIDTH"]) or out["via_hole"]
    return out


# ------------------------------------------------------------------------------------------------ router


class Board:
    def __init__(self, width_mils: float, height_mils: float, origin=(0.0, 0.0)):
        self.ox, self.oy = origin
        self.nx, self.ny = int(width_mils // GRID) + 1, int(height_mils // GRID) + 1
        self.own = np.zeros((2, self.ny, self.nx), dtype=np.int32)  # net id of the copper that covers the cell (core, not inflated)
        self.multi = np.zeros((2, self.ny, self.nx), dtype=bool)
        self.edge = np.ones((self.ny, self.nx), dtype=bool)  # True inside the board (before edge clearance)

    def cell(self, x, y):
        return int(round((x - self.ox) / GRID)), int(round((y - self.oy) / GRID))

    def xy(self, cx, cy):
        return self.ox + cx * GRID, self.oy + cy * GRID

    def stamp_rect(self, layer, net, x0, y0, x1, y1):
        cx0, cy0 = self.cell(x0 - GRID / 2, y0 - GRID / 2)
        cx1, cy1 = self.cell(x1 + GRID / 2, y1 + GRID / 2)
        self._stamp(layer, net, slice(max(cy0, 0), min(cy1 + 1, self.ny)), slice(max(cx0, 0), min(cx1 + 1, self.nx)), None)

    def stamp_disc(self, layer, net, x, y, radius):
        cx0, cy0 = self.cell(x - radius - GRID, y - radius - GRID)
        cx1, cy1 = self.cell(x + radius + GRID, y + radius + GRID)
        ys, xs = slice(max(cy0, 0), min(cy1 + 1, self.ny)), slice(max(cx0, 0), min(cx1 + 1, self.nx))
        gy, gx = np.mgrid[ys, xs]
        mask = (self.ox + gx * GRID - x) ** 2 + (self.oy + gy * GRID - y) ** 2 <= (radius + GRID / 2) ** 2
        self._stamp(layer, net, ys, xs, mask)

    def stamp_segment(self, layer, net, a, b, width):
        x0, x1 = sorted((a[0], b[0]))
        y0, y1 = sorted((a[1], b[1]))
        pad = width / 2 + GRID
        cx0, cy0 = self.cell(x0 - pad, y0 - pad)
        cx1, cy1 = self.cell(x1 + pad, y1 + pad)
        ys, xs = slice(max(cy0, 0), min(cy1 + 1, self.ny)), slice(max(cx0, 0), min(cx1 + 1, self.nx))
        gy, gx = np.mgrid[ys, xs]
        px, py = self.ox + gx * GRID, self.oy + gy * GRID
        dx, dy = b[0] - a[0], b[1] - a[1]
        length2 = dx * dx + dy * dy
        t = np.clip(((px - a[0]) * dx + (py - a[1]) * dy) / length2, 0, 1) if length2 else np.zeros_like(px)
        dist2 = (px - (a[0] + t * dx)) ** 2 + (py - (a[1] + t * dy)) ** 2
        self._stamp(layer, net, ys, xs, dist2 <= (width / 2 + GRID / 2) ** 2)

    def _stamp(self, layer, net, ys, xs, mask):
        own, multi = self.own[layer][ys, xs], self.multi[layer][ys, xs]
        hit = np.ones(own.shape, dtype=bool) if mask is None else mask
        other = hit & (own != 0) & (own != net)
        multi |= other
        own[hit & (own == 0)] = net


def _dilate2(mask: np.ndarray, radius: float) -> np.ndarray:
    """Dilation of the last two axes by a disc of ``radius`` cells (row runs are shared between rows of the disc)."""
    if radius <= 0:
        return mask
    reach = int(math.floor(radius))
    halves = {dy: int(math.floor(math.sqrt(max(radius * radius - dy * dy, 0.0)))) for dy in range(-reach, reach + 1)}
    runs: dict[int, np.ndarray] = {}
    for half in set(halves.values()):
        run = mask.copy()
        for k in range(1, half + 1):
            run[..., :, k:] |= mask[..., :, :-k]
            run[..., :, :-k] |= mask[..., :, k:]
        runs[half] = run
    out = np.zeros_like(mask)
    for dy, half in halves.items():
        src = runs[half]
        if dy > 0:
            out[..., dy:, :] |= src[..., :-dy, :]
        elif dy < 0:
            out[..., :dy, :] |= src[..., -dy:, :]
        else:
            out |= src
    return out


_MOVES = [(1, 0, 1.0), (-1, 0, 1.0), (0, 1, 1.0), (0, -1, 1.0), (1, 1, 1.414), (1, -1, 1.414), (-1, 1, 1.414), (-1, -1, 1.414)]


def _astar(free_track, free_via, starts, goals, via_cost, bend_cost=0.3, max_nodes=4000000):
    """Cheapest path over (layer, x, y) cells with 8-way moves and layer changes (vias). Returns [(layer, cx, cy), ...] or None."""
    ny, nx = free_track.shape[1:]
    goal_set = {(l, x, y) for l, x, y in goals}
    gx = np.array([g[1] for g in goals])
    gy = np.array([g[2] for g in goals])
    cache: dict = {}

    def h(x, y):
        if (x, y) not in cache:
            dx, dy = np.abs(gx - x), np.abs(gy - y)
            cache[(x, y)] = float((np.maximum(dx, dy) + 0.414 * np.minimum(dx, dy)).min())
        return cache[(x, y)]

    best: dict = {}
    parent: dict = {}
    heap: list = []
    for layer, x, y in starts:
        key = (layer, x, y, -1)
        best[key] = 0.0
        parent[key] = None
        heapq.heappush(heap, (h(x, y), 0.0, key))
    expanded = 0
    while heap:
        _, g, key = heapq.heappop(heap)
        if g > best.get(key, 1e18) + 1e-9:
            continue
        layer, x, y, d_in = key
        if (layer, x, y) in goal_set:
            path, k = [], key
            while k is not None:
                path.append((k[0], k[1], k[2]))
                k = parent[k]
            path.reverse()
            return path
        expanded += 1
        if expanded > max_nodes:
            LAST.update(expanded=expanded, capped=True)
            return None
        for di, (dx, dy, cost) in enumerate(_MOVES):
            px, py = x + dx, y + dy
            if not (0 <= px < nx and 0 <= py < ny) or not free_track[layer, py, px]:
                continue
            if dx and dy and not (free_track[layer, y, px] and free_track[layer, py, x]):
                continue  # no squeezing diagonally between two blocked cells
            ng = g + cost + (bend_cost if d_in not in (-1, di) else 0.0)
            nk = (layer, px, py, di)
            if ng < best.get(nk, 1e18) - 1e-9:
                best[nk], parent[nk] = ng, key
                heapq.heappush(heap, (ng + h(px, py), ng, nk))
        other = 1 - layer
        if free_via[y, x] and free_track[other, y, x]:
            ng, nk = g + via_cost, (other, x, y, -1)
            if ng < best.get(nk, 1e18) - 1e-9:
                best[nk], parent[nk] = ng, key
                heapq.heappush(heap, (ng + h(x, y), ng, nk))
    LAST.update(expanded=expanded, capped=False)
    return None


LAST: dict = {"expanded": 0, "capped": False}  # statistics of the most recent failed search

def _open_area(free: np.ndarray, layer: int, cx: int, cy: int, need: int = 150) -> bool:
    """True when at least ``need`` free cells can be reached from (cx, cy) on one layer: an isolated pocket is no escape."""
    ny, nx = free.shape[1:]
    if not (0 <= cx < nx and 0 <= cy < ny) or not free[layer, cy, cx]:
        return False
    seen = {(cx, cy)}
    queue = [(cx, cy)]
    while queue and len(seen) < need:
        x, y = queue.pop()
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            px, py = x + dx, y + dy
            if 0 <= px < nx and 0 <= py < ny and (px, py) not in seen and free[layer, py, px]:
                seen.add((px, py))
                queue.append((px, py))
    return len(seen) >= need


def _pad_shape(g: dict):
    return Point(g["x"], g["y"]).buffer(max(g["w"], g["h"]) / 2) if g["round"] else box(g["x"] - g["w"] / 2, g["y"] - g["h"] / 2, g["x"] + g["w"] / 2, g["y"] + g["h"] / 2)


def _clear_of_others(items: list[tuple], geom, layers: tuple, net: str, clearance: float) -> bool:
    """True when ``geom`` keeps ``clearance`` mils from all copper of other nets on ``layers``."""
    zone = geom.buffer(clearance)
    for other, other_net, other_layers in items:
        if other_net == net and other_net is not None:
            continue
        if set(layers) & set(other_layers) and zone.intersects(other):
            return False
    return True


def route(pcb_path: str | Path, widths: dict[str, float] | None = None, default_width: float = 10.0, nets: list[str] | None = None, via_cost: float = 40.0,
          skip_nets: list[str] | None = None, priority: list[str] | None = None, fine_width: float | None = None) -> dict:
    """Route the unrouted nets of a board with a grid router (two layers, 45 degree moves, vias). Rewrites ``pcb_path``.

    widths: {net name: track width in mils} for power nets; everything else uses ``default_width``, and nets that touch a fine-pitch pad
    (pad centres closer than 35 mil) use ``fine_width`` (default: the minimum width rule) so they can fan out between neighbouring pins.
    nets: only these nets (default: all with two or more pads). skip_nets: nets left alone (e.g. ["GND"] when it is poured).
    priority: nets to route before all others (the usual fix for a net that fails: route it earlier).
    """
    pcb_path = Path(pcb_path)
    pcb = AltiumPcbDoc.from_file(pcb_path)
    rules = _rule_values(pcb)
    clearance = rules["clearance"] + 1.0
    names = _net_names(pcb)
    verts = pcb.board.outline.vertices
    xs, ys = [v.x_mils for v in verts], [v.y_mils for v in verts]
    board = Board(max(xs) - min(xs), max(ys) - min(ys), (min(xs), min(ys)))
    ids = {n: i + 1 for i, n in enumerate(names)}
    next_id = len(names) + 1
    pads_by_net: dict[str, list[dict]] = {}
    comps_by_index = {i: c.designator for i, c in enumerate(pcb.components)}
    for pad in pcb.pads:
        g = pad_geometry(pad)
        index = pad.net_index
        if index is None or not (0 <= index < len(names)):
            nid, name = next_id, None
            next_id += 1
        else:
            nid, name = ids[names[index]], names[index]
        g["id"], g["net"] = nid, name
        g["label"] = f"{comps_by_index.get(pad.component_index, '?')}.{pad.designator}"
        for layer in g["layers"]:
            li = 0 if layer == TOP else 1
            if g["round"]:
                board.stamp_disc(li, nid, g["x"], g["y"], max(g["w"], g["h"]) / 2)
            else:
                board.stamp_rect(li, nid, g["x"] - g["w"] / 2, g["y"] - g["h"] / 2, g["x"] + g["w"] / 2, g["y"] + g["h"] / 2)
        if name:
            pads_by_net.setdefault(name, []).append(g)
    existing: dict[str, int] = {}
    for t in pcb.tracks:
        if t.net_index is None or not (0 <= t.net_index < len(names)) or int(t.layer) not in (TOP, BOTTOM):
            continue
        li = 0 if int(t.layer) == TOP else 1
        board.stamp_segment(li, ids[names[t.net_index]], (t.start_x_mils, t.start_y_mils), (t.end_x_mils, t.end_y_mils), t.width_mils)
        existing[names[t.net_index]] = existing.get(names[t.net_index], 0) + 1
    for v in pcb.vias:
        if v.net_index is not None and 0 <= v.net_index < len(names):
            for li in (0, 1):
                board.stamp_disc(li, ids[names[v.net_index]], v.x_mils, v.y_mils, v.diameter_mils / 2)
    edge_margin = int(math.ceil((clearance + 6) / GRID))
    layer_of = lambda li: (TOP,) if li == 0 else (BOTTOM,)
    items: list[tuple] = []  # (shapely geometry, net name or None, layers) of all copper, for exact clearance checks
    for pad in pcb.pads:
        g = pad_geometry(pad)
        idx = pad.net_index
        items.append((_pad_shape(g), names[idx] if idx is not None and 0 <= idx < len(names) else None, g["layers"]))
    for t in pcb.tracks:
        if int(t.layer) in (TOP, BOTTOM) and t.net_index is not None and 0 <= t.net_index < len(names):
            items.append((LineString([(t.start_x_mils, t.start_y_mils), (t.end_x_mils, t.end_y_mils)]).buffer(t.width_mils / 2), names[t.net_index], (int(t.layer),)))
    for v in pcb.vias:
        items.append((Point(v.x_mils, v.y_mils).buffer(v.diameter_mils / 2), names[v.net_index] if v.net_index is not None and 0 <= v.net_index < len(names) else None, (TOP, BOTTOM)))
    inside = np.ones((board.ny, board.nx), dtype=bool)
    inside[:edge_margin, :] = False; inside[-edge_margin:, :] = False; inside[:, :edge_margin] = False; inside[:, -edge_margin:] = False
    via_r = rules["via_dia"] / 2

    def span(net: str) -> float:  # half-perimeter of the net's pads: short nets first
        xs_ = [p["x"] for p in pads_by_net[net]]
        ys_ = [p["y"] for p in pads_by_net[net]]
        return (max(xs_) - min(xs_)) + (max(ys_) - min(ys_))

    # pads of fine-pitch parts (neighbouring pad centres closer than 35 mil) can only fan out in parallel lanes at the minimum width
    by_component: dict[int, list[dict]] = {}
    for pad in pcb.pads:
        by_component.setdefault(pad.component_index, []).append(pad)
    fine_pads: set[str] = set()
    for pads_of in by_component.values():
        geoms = [(pad_geometry(p), p) for p in pads_of]
        for g1, p1 in geoms:
            if any(p2 is not p1 and math.hypot(g1["x"] - g2["x"], g1["y"] - g2["y"]) < 35.0 for g2, p2 in geoms) and p1.net_index is not None and 0 <= p1.net_index < len(names):
                fine_pads.add(names[p1.net_index])
    fine_width = rules["min_width"] if fine_width is None else fine_width

    skip = set(skip_nets or [])
    todo = [n for n in (nets or sorted(pads_by_net)) if len(pads_by_net.get(n, [])) >= 2 and n not in existing and n not in skip]
    result = {"routed": [], "failed": [], "tracks": 0, "vias": 0}
    first = {n: i for i, n in enumerate(priority or [])}
    for name in sorted(todo, key=lambda n: (first.get(n, len(first)), 0 if n in widths else 1, span(n), n)):
        nid = ids[name]
        width = widths.get(name, fine_width if name in fine_pads else default_width)
        other = (board.own != 0) & ((board.own != nid) | board.multi)
        r_track = (clearance + width / 2) / GRID + 0.3
        r_via = (clearance + via_r) / GRID + 0.3
        free_track = ~_dilate2(other, r_track) & inside[None]
        via_blocked = _dilate2(other[0] | other[1], r_via)
        free_via = ~via_blocked & inside
        pads = pads_by_net[name]
        stub_tracks = 0
        for pad in pads:  # tight pads (fine pitch) first get a short straight escape stub, checked against real geometry
            pad["tx"], pad["ty"] = pad["x"], pad["y"]
            li = 0 if pad["layers"][0] == TOP else 1
            cx, cy = board.cell(pad["x"], pad["y"])
            if len(pad["layers"]) > 1 or (free_track[li, cy, cx] and _open_area(free_track, li, cx, cy)):
                continue
            stub_w = max(rules["min_width"], min(width, 0.9 * min(pad["w"], pad["h"])))
            along = [(1, 0), (-1, 0), (0, 1), (0, -1)] if pad["w"] >= pad["h"] else [(0, 1), (0, -1), (1, 0), (-1, 0)]
            placed = False
            for length in (20, 30, 40, 55, 70, 90):
                for dx, dy in along:
                    ex, ey = pad["x"] + dx * length, pad["y"] + dy * length
                    ecx, ecy = board.cell(ex, ey)
                    if not (0 <= ecx < board.nx and 0 <= ecy < board.ny) or not _open_area(free_track, li, ecx, ecy):
                        continue
                    stub = LineString([(pad["x"], pad["y"]), (ex, ey)]).buffer(stub_w / 2)
                    if _clear_of_others(items, stub, layer_of(li), name, clearance):
                        pcb.add_track((pad["x"], pad["y"]), (ex, ey), width_mils=stub_w, layer=PcbLayer.TOP if li == 0 else PcbLayer.BOTTOM, net=name)
                        board.stamp_segment(li, nid, (pad["x"], pad["y"]), (ex, ey), stub_w)
                        items.append((stub, name, layer_of(li)))
                        pad["tx"], pad["ty"] = ex, ey
                        stub_tracks += 1
                        placed = True
                        break
                if placed:
                    break
        tree_cells: list[tuple[int, int, int]] = []
        connected = [pads[0]]
        cx, cy = board.cell(pads[0]["tx"], pads[0]["ty"])
        for layer in pads[0]["layers"]:
            tree_cells.append((0 if layer == TOP else 1, cx, cy))
        remaining = sorted(pads[1:], key=lambda p: math.hypot(p["x"] - pads[0]["x"], p["y"] - pads[0]["y"]))
        ok = True
        segments: list[tuple] = []
        vias: list[tuple] = []
        for pad in remaining:
            sx, sy = board.cell(pad["tx"], pad["ty"])
            starts = [(0 if layer == TOP else 1, sx, sy) for layer in pad["layers"]]
            for layer, x, y in starts + tree_cells:
                free_track[layer, y, x] = True
            goals = tree_cells
            path = _astar(free_track, free_via, starts, goals, via_cost)
            if path is None:
                ok = False
                stuck = [p["label"] for p in pads if p["tx"] == p["x"] and p["ty"] == p["y"] and len(p["layers"]) == 1
                         and not free_track[0 if p["layers"][0] == TOP else 1, board.cell(p["x"], p["y"])[1], board.cell(p["x"], p["y"])[0]]]
                result.setdefault("failed_detail", {})[name] = (f"no escape from pad(s) {', '.join(stuck)}" if stuck else f"no path to {pad['label']}") + (
                    f" (search gave up after {LAST['expanded']} nodes)" if LAST["capped"] else f" (enclosed: {LAST['expanded']} cells reachable)")
                break
            seg_start = path[0]
            for i in range(1, len(path)):
                a, b = path[i - 1], path[i]
                if b[0] != a[0]:  # layer change: close the segment on the old layer and drop a via
                    if seg_start != a:
                        segments.append((a[0], seg_start, a))
                    vias.append((b[1], b[2]))
                    seg_start = b
                elif i + 1 < len(path) and path[i + 1][0] == b[0] and (b[1] - a[1], b[2] - a[2]) != (path[i + 1][1] - b[1], path[i + 1][2] - b[2]):
                    segments.append((b[0], seg_start, b))
                    seg_start = b
            if seg_start != path[-1]:
                segments.append((path[-1][0], seg_start, path[-1]))
            for layer, x, y in path:
                tree_cells.append((layer, x, y))
                free_track[layer, y, x] = True
            connected.append(pad)
        if not ok:
            result["failed"].append(name)
            continue
        # commit
        n_tracks = stub_tracks
        for layer, s, e in segments:
            if s[1:] == e[1:]:
                continue
            a, b = board.xy(s[1], s[2]), board.xy(e[1], e[2])
            pcb.add_track(a, b, width_mils=width, layer=PcbLayer.TOP if layer == 0 else PcbLayer.BOTTOM, net=name)
            board.stamp_segment(layer, nid, a, b, width)
            items.append((LineString([a, b]).buffer(width / 2), name, layer_of(layer)))
            n_tracks += 1
        for vx, vy in vias:
            x, y = board.xy(vx, vy)
            pcb.add_via(position_mils=(x, y), diameter_mils=rules["via_dia"], hole_size_mils=rules["via_hole"], net=name)
            items.append((Point(x, y).buffer(rules["via_dia"] / 2), name, (TOP, BOTTOM)))
            for li in (0, 1):
                board.stamp_disc(li, nid, x, y, rules["via_dia"] / 2)
        # join each terminal to its snapped grid node (at most a few mils)
        for pad in pads:
            cx, cy = board.cell(pad["tx"], pad["ty"])
            gx_, gy_ = board.xy(cx, cy)
            if abs(gx_ - pad["tx"]) > 0.01 or abs(gy_ - pad["ty"]) > 0.01:
                layer = pad["layers"][0]
                seg_w = min(width, max(4.0, min(pad["w"], pad["h"])))
                pcb.add_track((pad["tx"], pad["ty"]), (gx_, gy_), width_mils=seg_w, layer=PcbLayer.TOP if layer == TOP else PcbLayer.BOTTOM, net=name)
                items.append((LineString([(pad["tx"], pad["ty"]), (gx_, gy_)]).buffer(seg_w / 2), name, (layer,)))
                n_tracks += 1
        result["routed"].append(name)
        result["tracks"] += n_tracks
        result["vias"] += len(vias)
    pcb.save(pcb_path)
    result["unrouted_nets"] = sorted(set(result["failed"]))
    return result
