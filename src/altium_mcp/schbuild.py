"""Building schematic sheets from a declarative spec: place symbols from SchLibs and connect pins by net name.

Connections are made the way a netlist-driven flow does it: every pin of a net gets a short wire stub that leaves the symbol, ending in a
net label, a power port (power nets) or a sheet port (nets shared with other sheets). The result is electrically exact and readable;
it is not a hand-drawn layout.

Sheet spec:
    {"title": "...", "components": [{"ref": "R1", "symbol": "RES", "value": "10k", "parameters": {...}, "at": [x, y], "rotation": 0}],
     "nets": {"VBAT": ["J2.1", "C5.1"]}, "ports": ["VBAT"], "no_connect": ["U1.25"], "power": {"GND": "gnd", "5V": "bar"}}
"""

from __future__ import annotations

import math
import re
from pathlib import Path

from altium_monkey import (
    AltiumSchDoc,
    ColorValue,
    PortIOType,
    PowerObjectStyle,
    SchFontSpec,
    SchPointMils,
    SheetStyle,
    TextJustification,
    TextOrientation,
    LineWidth,
    make_sch_net_label,
    make_sch_no_erc,
    make_sch_port,
    make_sch_power_port,
    make_sch_text_string,
    make_sch_wire,
)

FONT = SchFontSpec(name="Arial", size=10)
BLUE = ColorValue.from_hex("#000080")
BLACK = ColorValue.from_hex("#000000")
PORT_FILL = ColorValue.from_hex("#FFFFC0")
STUB = 300
POWER_STYLES = {"gnd": PowerObjectStyle.GND_POWER, "signal_gnd": PowerObjectStyle.GND_SIGNAL, "bar": PowerObjectStyle.BAR,
                "arrow": PowerObjectStyle.ARROW, "circle": PowerObjectStyle.CIRCLE}
_GROUND = re.compile(r"^(A|D|P)?GND\d*$", re.IGNORECASE)
_DIRECTIONS = {0: (1, 0), 1: (0, 1), 2: (-1, 0), 3: (0, -1)}
_ORIENTATION = {0: TextOrientation.DEGREES_0, 1: TextOrientation.DEGREES_90, 2: TextOrientation.DEGREES_180, 3: TextOrientation.DEGREES_270}


class SheetSpecError(ValueError):
    pass


def split_pin(reference: str) -> tuple[str, str]:
    ref, sep, pin = reference.rpartition(".")
    if not sep or not ref or not pin:
        raise SheetSpecError(f"bad pin reference {reference!r} (expected REF.PIN, e.g. U1.3)")
    return ref, pin


def _symbol_extent(schlib_path: Path, name: str, cache: dict) -> tuple[int, int, bool]:
    """(width, height, has_side_pins) of a symbol in mils, from its pin positions."""
    from altium_monkey import AltiumSchLib

    key = str(schlib_path)
    if key not in cache:
        cache[key] = {s.name: s for s in AltiumSchLib(schlib_path).symbols}
    symbol = cache[key].get(name)
    if symbol is None:
        raise SheetSpecError(f"symbol {name!r} is not in {schlib_path.name} (has: {', '.join(sorted(cache[key]))})")
    xs, ys, side = [0], [0], False
    for pin in symbol.pins:
        spot = pin.get_hot_spot()
        xs.append(spot.x_mils)
        ys.append(spot.y_mils)
        side = side or pin.orientation in (0, 2)
    return int(max(xs) - min(xs)), int(max(ys) - min(ys)), side


def _stub_end(spot, orientation: int, length: int) -> tuple[float, float]:
    dx, dy = _DIRECTIONS[orientation]
    return spot.x_mils + dx * length, spot.y_mils + dy * length


def _is_ground(net: str) -> bool:
    return bool(_GROUND.match(net))


def _set_parameter(component, name: str, text: str) -> None:
    for parameter in component.parameters:
        if getattr(parameter, "name", None) == name:
            parameter.text = text
            return
    component.add_parameter(name, text)


SHEETS = [(SheetStyle.A3, 16000, 11000), (SheetStyle.A2, 22800, 15800), (SheetStyle.A1, 32400, 22600)]  # style, usable width, usable height (mils)


def _layout(components: list[dict], libs: dict[str, Path], default_library: str | None, cache: dict, label_len: dict[str, int],
            width_limit: int, height_limit: int) -> dict[str, tuple[int, int]] | None:
    """Position of every component that has no explicit ``at``: left to right, top to bottom, with room for stubs and the longest net label.
    Returns None when the parts do not fit the given sheet area."""
    positions, x, y, row_h = {}, 700, height_limit - 1500, 0
    for comp in components:
        if comp.get("at"):
            positions[comp["ref"]] = tuple(comp["at"])
            continue
        library = libs[comp.get("library") or default_library]
        width, height, side = _symbol_extent(library, comp["symbol"], cache)
        label_w = label_len.get(comp["ref"], 4) * 100 + 200
        pad_x = 2 * (STUB + label_w) if side else 2 * label_w + 200
        pad_y = 2 * STUB + 700
        cell_w, cell_h = width + pad_x, height + pad_y
        if x + cell_w > width_limit and x > 700:
            x, y, row_h = 700, y - row_h, 0
        if y - cell_h < 300:
            return None
        positions[comp["ref"]] = (round((x + cell_w / 2) / 100) * 100, round((y - cell_h / 2) / 100) * 100)
        x += cell_w
        row_h = max(row_h, cell_h)
    return positions


def build_sheet(path: str | Path, spec: dict, libs: dict[str, Path], default_library: str | None = None) -> dict:
    """Create ``path`` (a SchDoc) from ``spec``; ``libs`` maps library names to SchLib paths."""
    path = Path(path)
    components = spec.get("components", [])
    refs = [c["ref"] for c in components]
    if len(set(refs)) != len(refs):
        raise SheetSpecError("duplicate designators: " + ", ".join(sorted({r for r in refs if refs.count(r) > 1})))
    if default_library is None and len(libs) == 1:
        default_library = next(iter(libs))
    doc = AltiumSchDoc()
    cache: dict = {}
    label_len: dict[str, int] = {}
    for net, pins in (spec.get("nets") or {}).items():
        for reference in pins:
            ref = split_pin(reference)[0]
            label_len[ref] = max(label_len.get(ref, 0), len(net))
    positions = None
    for style, usable_w, usable_h in SHEETS:
        positions = _layout(components, libs, default_library, cache, label_len, usable_w, usable_h)
        if positions is not None:
            break
    if positions is None:
        raise SheetSpecError(f"{len(components)} components do not fit even an A1 sheet: split the sheet")
    doc.sheet.sheet_style = style
    if spec.get("title"):
        doc.add_object(make_sch_text_string(location_mils=SchPointMils.from_mils(600, usable_h + 300), text=spec["title"], font=SchFontSpec(name="Arial", size=14, bold=True)))
    placed: dict[str, object] = {}
    for comp in components:
        library = libs.get(comp.get("library") or default_library)
        if library is None:
            raise SheetSpecError(f"{comp['ref']}: no library {comp.get('library') or default_library!r}")
        x, y = positions[comp["ref"]]
        try:
            instance = doc.add_component_from_library(library, comp["symbol"], comp["ref"], int(x), int(y), orientation=int(comp.get("rotation", 0)) // 90 % 4)
        except Exception as exc:
            raise SheetSpecError(f"{comp['ref']}: cannot place {comp['symbol']!r} from {library.name}: {exc}") from exc
        instance.library_path = library.name
        if comp.get("value"):
            _set_parameter(instance, "Value", comp["value"])
            _set_parameter(instance, "Comment", comp["value"])
        for key, value in (comp.get("parameters") or {}).items():
            _set_parameter(instance, key, str(value))
        placed[comp["ref"]] = instance

    def pin_of(reference: str):
        ref, number = split_pin(reference)
        if ref not in placed:
            raise SheetSpecError(f"net pin {reference!r}: no component {ref!r} on this sheet")
        for pin in doc.get_pins_for_component(ref):
            if str(pin.designator) == number:
                return pin
        raise SheetSpecError(f"net pin {reference!r}: {ref} has no pin {number!r}")

    used: dict[str, str] = {}
    power = spec.get("power") or {}
    ported = set(spec.get("ports") or [])
    counts = {"labels": 0, "power_ports": 0, "ports": 0, "wires": 0}
    for net, pins in (spec.get("nets") or {}).items():
        for reference in pins:
            if reference in used:
                raise SheetSpecError(f"pin {reference} is on both {used[reference]!r} and {net!r}")
            used[reference] = net
            pin = pin_of(reference)
            spot, orientation = pin.get_hot_spot(), int(pin.orientation)
            style = power.get(net, "gnd" if _is_ground(net) else None)
            end = _stub_end(spot, orientation, STUB if style is None else 200)
            doc.add_object(make_sch_wire(points_mils=[SchPointMils.from_mils(spot.x_mils, spot.y_mils), SchPointMils.from_mils(*end)], color=BLUE, line_width=LineWidth.SMALL))
            counts["wires"] += 1
            if style is not None:
                doc.add_object(make_sch_power_port(location_mils=SchPointMils.from_mils(*end), text=net, style=POWER_STYLES[style], font=FONT, orientation=_ORIENTATION[orientation], show_net_name=not style.endswith("gnd")))
                counts["power_ports"] += 1
            elif net in ported:  # a label does not join a same-named port, so every pin of a shared net gets its own port
                width = max(500, len(net) * 100 + 200)
                left = end[0] if orientation != 2 else end[0] - width
                doc.add_object(make_sch_port(location_mils=SchPointMils.from_mils(left, end[1]), name=net, width_mils=width, io_type=PortIOType.BIDIRECTIONAL,
                                             border_color=BLUE, fill_color=PORT_FILL, text_color=BLACK))
                counts["ports"] += 1
            else:
                left = orientation == 2
                doc.add_object(make_sch_net_label(
                    location_mils=SchPointMils.from_mils(*end), text=net, font=FONT, color=BLUE,
                    justification=TextJustification.BOTTOM_RIGHT if left else TextJustification.BOTTOM_LEFT,
                ))
                counts["labels"] += 1
    for reference in spec.get("no_connect") or []:
        if reference in used:
            raise SheetSpecError(f"pin {reference} is both connected to {used[reference]!r} and marked no_connect")
        spot = pin_of(reference).get_hot_spot()
        doc.add_object(make_sch_no_erc(location_mils=SchPointMils.from_mils(spot.x_mils, spot.y_mils)))
    path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(path)
    return {"path": str(path), "components": len(components), "nets": len(spec.get("nets") or {}), **counts}
