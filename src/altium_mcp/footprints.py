"""PCB footprints from a declarative spec (millimetres in, mils written).

kinds
    chip    two pads: {"size": "0603"} (preset) or pad_w, pad_h, pitch, body_l, body_w
    dual    two rows (SOIC / TSSOP / SOT-23): pins, pitch, pad_w (across the pitch), pad_l (outward), span (row centre to row centre),
            body_l, body_w. Pin 1 top left, down the left row, up the right row.
    quad    four sides (QFP / QFN): pins_per_side, pitch, pad_w, pad_l, span, body, optional exposed {"w","h","number"}.
            Pin 1 top left, anticlockwise.
    header  through-hole pin header or socket: pins, rows (1 or 2), pitch, drill, pad (diameter); pin 1 square
    pads    explicit: pads=[{"n","x","y","w","h","shape","hole"}]
Every kind accepts body_l / body_w (silk and courtyard are derived from them and the pad extents) and "courtyard_margin".
"""

from __future__ import annotations

import math
from pathlib import Path

from altium_monkey import AltiumPcbLib, PadShape, PcbLayer

MM = 1 / 0.0254
SILK_WIDTH = 6.0
COURTYARD_MARGIN_MM = 0.25
# Nominal IPC-style land patterns for the common chip sizes (mm): pad size along the pitch axis, pad size across it, pitch, body_l, body_w.
CHIP_PRESETS = {
    "0402": (0.6, 0.6, 1.0, 1.0, 0.5),
    "0603": (0.9, 1.0, 1.6, 1.6, 0.8),
    "0805": (1.0, 1.45, 1.9, 2.0, 1.25),
    "1206": (1.15, 1.8, 3.0, 3.2, 1.6),
    "1210": (1.15, 2.7, 3.0, 3.2, 2.5),
}


class FootprintSpecError(ValueError):
    pass


def _pad(n, x, y, w, h, shape="rect", hole=0.0):
    return {"n": str(n), "x": x, "y": y, "w": w, "h": h, "shape": shape, "hole": hole}


def _chip(spec):
    if "size" in spec:
        if spec["size"] not in CHIP_PRESETS:
            raise FootprintSpecError(f"unknown chip size {spec['size']!r} (one of {', '.join(CHIP_PRESETS)})")
        pad_w, pad_h, pitch, body_l, body_w = CHIP_PRESETS[spec["size"]]
    else:
        pad_w, pad_h, pitch = spec["pad_w"], spec["pad_h"], spec["pitch"]
        body_l, body_w = spec["body_l"], spec["body_w"]
    pads = [_pad(1, -pitch / 2, 0, pad_w, pad_h), _pad(2, pitch / 2, 0, pad_w, pad_h)]
    return pads, (body_l, body_w), "chip"


def _dual(spec):
    n, pitch, span = spec["pins"], spec["pitch"], spec["span"]
    if n % 2:
        raise FootprintSpecError("dual: pins must be even (use kind 'pads' for SOT-23)")
    half = n // 2
    pads = []
    for i in range(half):
        y = (half - 1) / 2 * pitch - i * pitch
        pads.append(_pad(i + 1, -span / 2, y, spec["pad_l"], spec["pad_w"]))
        pads.append(_pad(n - i, span / 2, y, spec["pad_l"], spec["pad_w"]))
    pads.sort(key=lambda p: int(p["n"]))
    return pads, (spec.get("body_l", span - spec["pad_l"] - 0.4), spec.get("body_w", half * pitch)), "box"


def _quad(spec):
    per, pitch, span = spec["pins_per_side"], spec["pitch"], spec["span"]
    pad_w, pad_l = spec["pad_w"], spec["pad_l"]
    pads, n = [], 1
    offset = lambda i: (per - 1) / 2 * pitch - i * pitch
    for i in range(per):  # left, top to bottom
        pads.append(_pad(n, -span / 2, offset(i), pad_l, pad_w)); n += 1
    for i in range(per):  # bottom, left to right
        pads.append(_pad(n, -offset(i), -span / 2, pad_w, pad_l)); n += 1
    for i in range(per):  # right, bottom to top
        pads.append(_pad(n, span / 2, -offset(i), pad_l, pad_w)); n += 1
    for i in range(per):  # top, right to left
        pads.append(_pad(n, offset(i), span / 2, pad_w, pad_l)); n += 1
    exposed = spec.get("exposed")
    if exposed:
        pads.append(_pad(exposed.get("number", n), 0, 0, exposed["w"], exposed["h"]))
    body = spec.get("body", span - pad_l)
    return pads, (body, body), "box"


def _header(spec):
    n, rows, pitch = spec["pins"], spec.get("rows", 1), spec.get("pitch", 2.54)
    drill, diameter = spec.get("drill", 1.0), spec.get("pad", 1.7)
    per_row = math.ceil(n / rows)
    pads = []
    for i in range(n):
        row, col = (i % rows, i // rows) if rows > 1 else (0, i)
        x = (col - (per_row - 1) / 2) * pitch
        y = (rows - 1) / 2 * pitch - row * pitch
        pads.append(_pad(i + 1, x, y, diameter, diameter, "rect" if i == 0 else "round", drill))
    return pads, (per_row * pitch, rows * pitch), "box"


def _pads(spec):
    pads = [_pad(p["n"], p["x"], p["y"], p["w"], p["h"], p.get("shape", "rect"), p.get("hole", 0.0)) for p in spec["pads"]]
    return pads, (spec.get("body_l", 2.0), spec.get("body_w", 2.0)), spec.get("silk", "box")


_KINDS = {"chip": _chip, "dual": _dual, "quad": _quad, "header": _header, "pads": _pads}
_SHAPES = {"rect": PadShape.RECTANGLE, "round": PadShape.CIRCLE, "oval": PadShape.ROUNDED_RECTANGLE, "rounded": PadShape.ROUNDED_RECTANGLE}


def generate(spec: dict) -> dict:
    """Pads and outline of a footprint spec in mm: {"pads": [...], "body": (l, w), "silk": "chip"|"box", "courtyard": (l, w)}."""
    kind = spec.get("kind")
    if kind not in _KINDS:
        raise FootprintSpecError(f"{spec.get('name')}: unknown kind {kind!r} (one of {', '.join(_KINDS)})")
    try:
        pads, body, silk = _KINDS[kind](spec)
    except KeyError as exc:
        raise FootprintSpecError(f"{spec.get('name')}: kind {kind!r} needs {exc.args[0]!r}") from None
    numbers = [p["n"] for p in pads]
    if len(set(numbers)) != len(numbers):
        raise FootprintSpecError(f"{spec.get('name')}: duplicate pad numbers")
    xs = [v for p in pads for v in (p["x"] - p["w"] / 2, p["x"] + p["w"] / 2)] + [-body[0] / 2, body[0] / 2]
    ys = [v for p in pads for v in (p["y"] - p["h"] / 2, p["y"] + p["h"] / 2)] + [-body[1] / 2, body[1] / 2]
    margin = spec.get("courtyard_margin", COURTYARD_MARGIN_MM)
    court = (max(abs(min(xs)), abs(max(xs))) * 2 + 2 * margin, max(abs(min(ys)), abs(max(ys))) * 2 + 2 * margin)
    return {"pads": pads, "body": body, "silk": spec.get("silk", silk), "courtyard": court}


def _box(footprint, left, bottom, right, top, width, layer):
    for a, b in (((left, bottom), (right, bottom)), ((right, bottom), (right, top)), ((right, top), (left, top)), ((left, top), (left, bottom))):
        footprint.add_track(a, b, width_mils=width, layer=layer)


def add_footprint(pcblib: AltiumPcbLib, spec: dict) -> dict:
    """Add the footprint described by ``spec`` to ``pcblib``; returns its geometry summary."""
    name = spec.get("name")
    if not name:
        raise FootprintSpecError("a footprint needs a name")
    geo = generate(spec)
    footprint = pcblib.add_footprint(name, height=f"{spec.get('height_mm', 1.0) * MM:.3f}mil", description=spec.get("description", ""))
    for p in geo["pads"]:
        through = p["hole"] > 0
        footprint.add_pad(
            designator=p["n"], position_mils=(p["x"] * MM, p["y"] * MM), width_mils=p["w"] * MM, height_mils=p["h"] * MM,
            layer=PcbLayer.MULTI_LAYER if through else PcbLayer.TOP, shape=_SHAPES.get(p["shape"], PadShape.RECTANGLE),
            hole_size_mils=p["hole"] * MM, plated=True if through else None,
        )
    bl, bw = (v * MM / 2 for v in geo["body"])
    if geo["silk"] == "chip":
        inner = (abs(geo["pads"][0]["x"]) - geo["pads"][0]["w"] / 2) * MM - 6  # silk stops short of the pads
        for y in (bw + 6, -bw - 6):
            if inner > 0:
                footprint.add_track((-inner, y), (inner, y), width_mils=SILK_WIDTH, layer=PcbLayer.TOP_OVERLAY)
    else:
        _box(footprint, -bl, -bw, bl, bw, SILK_WIDTH, PcbLayer.TOP_OVERLAY)
        first = geo["pads"][0]  # pin 1 marker: a dot beside the first pad, outside the pad
        side = -1 if first["x"] <= 0 else 1
        footprint.add_track(
            ((first["x"] + side * (first["w"] / 2 + 0.3)) * MM, first["y"] * MM),
            ((first["x"] + side * (first["w"] / 2 + 0.3)) * MM + side * 1, first["y"] * MM), width_mils=10.0, layer=PcbLayer.TOP_OVERLAY,
        )
    cl, cw = (v * MM / 2 for v in geo["courtyard"])
    _box(footprint, -cl, -cw, cl, cw, 2.0, PcbLayer.MECHANICAL_15)
    return {"name": name, "pads": len(geo["pads"]), "courtyard_mm": [round(v, 3) for v in geo["courtyard"]]}


def build_pcblib(specs: list[dict], path: str | Path) -> dict:
    names = [s.get("name") for s in specs]
    if len(set(names)) != len(names):
        raise FootprintSpecError("duplicate footprint names: " + ", ".join(sorted({n for n in names if names.count(n) > 1})))
    pcblib = AltiumPcbLib()
    made = [add_footprint(pcblib, spec) for spec in specs]
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    pcblib.save(path)
    return {"path": str(path), "footprints": made}
