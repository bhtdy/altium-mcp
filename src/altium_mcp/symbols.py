"""Schematic symbols from a declarative spec: IC boxes, connectors and the common passive / semiconductor graphics.

Spec (all geometry is generated on Altium's 100 mil grid):
    {"name": "BQ24650RVAR", "description": "...", "designator": "U?", "kind": "ic",
     "pins": [{"number": "1", "name": "VCC", "type": "power", "side": "left"}, ...],
     "parameters": {"Manufacturer": "...", "Manufacturer Part Number": "..."}, "footprint": "VQFN16_3x3"}
Pin ``name`` may start with ``!`` for an active-low overbar ("!CS" is drawn as C-bar S-bar). ``type`` is one of
input, output, io, passive, power, open_collector, open_emitter, hiz. ``side`` is left, right, top or bottom
(default left for the first half of the pins and right for the rest of an ``ic``; all left for a ``connector``).
"""

from __future__ import annotations

import math
from pathlib import Path

from altium_monkey import (
    AltiumSchLib,
    PinElectrical,
    PinTextRotation,
    Rotation90,
    SchFontSpec,
    SchPointMils,
    make_sch_pin,
)

FONT = SchFontSpec(name="Arial", size=10)
PIN_TYPES = {
    "input": PinElectrical.INPUT, "output": PinElectrical.OUTPUT, "io": PinElectrical.IO, "passive": PinElectrical.PASSIVE,
    "power": PinElectrical.POWER, "open_collector": PinElectrical.OPEN_COLLECTOR, "open_emitter": PinElectrical.OPEN_EMITTER,
    "hiz": PinElectrical.HIZ,
}
KINDS = ("ic", "connector", "resistor", "capacitor", "inductor", "diode", "led", "zener", "ntc", "nfet", "pfet", "npn", "ferrite")
# side -> (pin orientation as Altium stores it, text rotation)
_ORIENT = {"left": Rotation90.DEG_180, "right": Rotation90.DEG_0, "top": Rotation90.DEG_90, "bottom": Rotation90.DEG_270}
STANDARD_PARAMETERS = (
    "Manufacturer", "Manufacturer Part Number", "Supplier 1", "Supplier Part Number 1", "Datasheet", "Value", "Package", "Verified",
)


class SymbolSpecError(ValueError):
    pass


def altium_name(name: str) -> str:
    """'!CS' -> 'C\\S\\' (Altium's overbar notation); other names are unchanged."""
    if name.startswith("!"):
        return "".join(f"{c}\\" for c in name[1:])
    return name


def _grid(value: float) -> int:
    return int(math.ceil(value / 100.0) * 100)


def _pin(number, name, x, y, side, ptype, length=200):
    vertical = side in ("top", "bottom")
    rotation = PinTextRotation.VERTICAL if vertical else PinTextRotation.HORIZONTAL
    return make_sch_pin(
        designator=str(number), name=altium_name(name), location_mils=SchPointMils.from_mils(x, y), orientation=_ORIENT[side],
        length_mils=length, electrical_type=PIN_TYPES[ptype], name_font=FONT, name_rotation=rotation, designator_font=FONT,
        designator_rotation=rotation,
    )


def _box_symbol(symbol, spec: dict) -> None:
    pins = spec["pins"]
    kind = spec.get("kind", "ic")
    sides = {"left": [], "right": [], "top": [], "bottom": []}
    for index, pin in enumerate(pins):
        side = pin.get("side") or ("left" if kind == "connector" or index < (len(pins) + 1) // 2 else "right")
        if side not in sides:
            raise SymbolSpecError(f"pin {pin.get('number')}: unknown side {side!r}")
        sides[side].append(pin)
    char = 62  # mils per character of 10 pt pin-name text, with margin
    visible = lambda column: max([len(p["name"].lstrip("!")) for p in column] or [0])
    half_width = max(
        200,
        _grid(visible(sides["left"]) * char + 100),
        _grid(visible(sides["right"]) * char + 100),
        _grid(max(len(sides["top"]), len(sides["bottom"]), 1) * 100 + 100),  # top and bottom pins are 200 mil apart
    )
    rows = max(len(sides["left"]), len(sides["right"]), 2)
    height = (rows + 1) * 100
    if height % 200:
        height += 100  # even number of grid steps keeps the body centered on the grid
    left, right, top, bottom = -half_width, half_width, height // 2, -height // 2
    symbol.add_rectangle(left, bottom, right, top)
    slots = (height - 200) // 100 + 1
    for column, x, side in ((sides["left"], left, "left"), (sides["right"], right, "right")):
        first = top - 100 - ((slots - len(column)) // 2) * 100
        for i, pin in enumerate(column):
            symbol.add_pin(_pin(pin["number"], pin["name"], x, first - i * 100, side, pin.get("type", "passive")))
    for row, y, side in ((sides["top"], top, "top"), (sides["bottom"], bottom, "bottom")):
        first = -((len(row) - 1) // 2) * 200
        for i, pin in enumerate(row):
            symbol.add_pin(_pin(pin["number"], pin["name"], first + i * 200, y, side, pin.get("type", "passive")))
    spec["_designator_at"] = (left, top + 100)
    spec["_comment_at"] = (left, bottom - 200)


def _two_pin(symbol, spec: dict, draw) -> None:
    """Vertical two-pin part: pin 1 at the top, pin 2 at the bottom; ``draw`` adds the graphics between y=+100 and y=-100."""
    pins = spec["pins"]
    if len(pins) != 2:
        raise SymbolSpecError(f"{spec['name']}: a {spec['kind']} symbol needs exactly 2 pins")
    symbol.add_pin(_pin(pins[0]["number"], pins[0].get("name", "1"), 0, 200, "top", pins[0].get("type", "passive"), 100))
    symbol.add_pin(_pin(pins[1]["number"], pins[1].get("name", "2"), 0, -200, "bottom", pins[1].get("type", "passive"), 100))
    draw(symbol)
    spec["_designator_at"] = (120, 80)
    spec["_comment_at"] = (120, -80)


def _resistor(symbol):
    symbol.add_rectangle(-40, -100, 40, 100, area_color=0xFFFFFF)


def _ntc(symbol):
    _resistor(symbol)
    symbol.add_line(-100, -100, 100, 100)


def _capacitor(symbol):
    symbol.add_line(-100, 20, 100, 20)
    symbol.add_line(-100, -20, 100, -20)
    symbol.add_line(0, 100, 0, 20)
    symbol.add_line(0, -20, 0, -100)


def _inductor(symbol):
    for i in range(4):
        symbol.add_arc(0, 75 - i * 50, 25, start_angle=270.0, end_angle=90.0)


def _ferrite(symbol):
    symbol.add_rectangle(-40, -100, 40, 100, area_color=0x808080)


def _diode(symbol, bar=True):
    symbol.add_polygon([(-60, 60), (60, 60), (0, -40)], area_color=0)
    symbol.add_line(-60, -40, 60, -40)
    symbol.add_line(0, 100, 0, 60)
    symbol.add_line(0, -40, 0, -100)


def _led(symbol):
    _diode(symbol)
    symbol.add_line(80, 40, 140, 100)
    symbol.add_line(80, 0, 140, 60)


def _zener(symbol):
    symbol.add_polygon([(-60, 60), (60, 60), (0, -40)], area_color=0)
    symbol.add_polyline([(-90, -20), (-60, -40), (60, -40), (90, -60)])
    symbol.add_line(0, 100, 0, 60)
    symbol.add_line(0, -40, 0, -100)


def _fet(symbol, spec: dict, channel_n: bool) -> None:
    """Three-pin FET drawn with gate on the left, drain on top, source on the bottom (pins listed as G, D, S by ``role``)."""
    roles = {p.get("role"): p for p in spec["pins"]}
    if set(roles) != {"gate", "drain", "source"}:
        raise SymbolSpecError(f"{spec['name']}: a FET symbol needs pins with role gate, drain and source")
    symbol.add_pin(_pin(roles["gate"]["number"], roles["gate"].get("name", "G"), -200, 0, "left", "input", 100))
    top_role, bottom_role = ("drain", "source") if channel_n else ("source", "drain")  # N-channel: drain up; P-channel: source up
    symbol.add_pin(_pin(roles[top_role]["number"], roles[top_role].get("name", top_role[0].upper()), 100, 300, "top", "passive", 100))
    symbol.add_pin(_pin(roles[bottom_role]["number"], roles[bottom_role].get("name", bottom_role[0].upper()), 100, -300, "bottom", "passive", 100))
    symbol.add_line(-100, 0, -40, 0)
    symbol.add_line(-40, -100, -40, 100)  # gate plate
    for y in (-100, 0, 100):
        symbol.add_line(0, y, 100 if y else 100, y)
    symbol.add_line(0, -120, 0, 120)  # channel
    symbol.add_line(100, 200, 100, 100)
    symbol.add_line(100, -100, 100, -200)
    symbol.add_line(100, 0, 100, -100)
    if channel_n:
        symbol.add_polygon([(0, 0), (40, 20), (40, -20)], area_color=0)
    else:
        symbol.add_polygon([(100, 0), (60, 20), (60, -20)], area_color=0)
    spec["_designator_at"] = (200, 100)
    spec["_comment_at"] = (200, -100)


_TWO_PIN = {
    "resistor": _resistor, "ntc": _ntc, "capacitor": _capacitor, "inductor": _inductor, "ferrite": _ferrite, "diode": _diode,
    "led": _led, "zener": _zener,
}


def add_symbol(schlib: AltiumSchLib, spec: dict):
    """Add the symbol described by ``spec`` to ``schlib`` and return it."""
    name = spec.get("name")
    if not name:
        raise SymbolSpecError("a symbol needs a name")
    kind = spec.get("kind", "ic")
    if kind not in KINDS:
        raise SymbolSpecError(f"{name}: unknown kind {kind!r} (one of {', '.join(KINDS)})")
    if kind in ("ic", "connector") and not spec.get("pins"):
        raise SymbolSpecError(f"{name}: no pins given")
    for pin in spec.get("pins", []):
        if pin.get("type", "passive") not in PIN_TYPES:
            raise SymbolSpecError(f"{name}: pin {pin.get('number')}: unknown type {pin.get('type')!r}")
    numbers = [str(p["number"]) for p in spec.get("pins", [])]
    if len(set(numbers)) != len(numbers):
        raise SymbolSpecError(f"{name}: duplicate pin numbers")
    spec = dict(spec)
    symbol = schlib.add_symbol(name)
    symbol.set_description(spec.get("description", ""))
    if kind in ("ic", "connector"):
        _box_symbol(symbol, spec)
    elif kind in _TWO_PIN:
        _two_pin(symbol, spec, _TWO_PIN[kind])
    elif kind in ("nfet", "pfet"):
        _fet(symbol, spec, kind == "nfet")
    else:
        raise SymbolSpecError(f"{name}: kind {kind!r} is not drawable yet")
    dx, dy = spec.get("_designator_at", (0, 0))
    cx, cy = spec.get("_comment_at", (0, -100))
    symbol.add_designator(spec.get("designator", "U?"), dx, dy)
    symbol.add_parameter("Comment", spec.get("comment", name), x=cx, y=cy)
    for key, value in (spec.get("parameters") or {}).items():
        symbol.add_parameter(key, str(value), x=0, y=0, is_hidden=True)
    if spec.get("footprint"):
        symbol.add_footprint(spec["footprint"], description=spec.get("footprint_description", ""), library_name=spec.get("footprint_library", ""))
    return symbol


def build_schlib(specs: list[dict], path: str | Path) -> dict:
    """Write a SchLib with one symbol per spec; returns a summary."""
    names = [s.get("name") for s in specs]
    if len(set(names)) != len(names):
        raise SymbolSpecError("duplicate symbol names: " + ", ".join(sorted({n for n in names if names.count(n) > 1})))
    schlib = AltiumSchLib(show_comments_designators=True)
    for spec in specs:
        add_symbol(schlib, spec)
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    schlib.save(path)
    return {"path": str(path), "symbols": names}
