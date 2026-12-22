"""MCP server exposing Altium Designer file reading, diffing, BOM and rendering tools."""

from __future__ import annotations

import functools
import hashlib
import tempfile
from pathlib import Path

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from . import bom, changes, childprocs, content, designrules, designspec, netlist, pcbbuild, pcbcheck, pcbpour, projectfile, schbuild
from . import footprints as footprintsmod
from . import symbols as symbolsmod
from .sources import SUPPORTED, AltiumMcpError, locate, read_optional, read_source

INSTRUCTIONS = f"""Tools for Altium Designer files. Use them whenever you meet one of these file types instead of trying to read the binary:
{SUPPORTED}. No Altium installation is needed and nothing is modified.

Workflow: list_changed_files (what changed in a repo) -> diff_revisions / diff_files (object-level changes of one file) ->
describe_file, list_objects, get_text (what a file contains). get_bom and bom_diff cover a project's bill of materials, get_design_rules its PCB
design rules (clearance, width, vias, ...); check_design_rules says whether they have been followed (Altium DRC report + native checks; never treat status 'unverified' as a pass).
render_svg writes a drawing of a schematic or PCB to a file. Results are paged: pass next_offset as offset to continue.
Revisions are Git revisions (HEAD, HEAD~1, a tag, a hash) or Subversion revisions (BASE, HEAD, 120); an empty revision means the
file as it is on disk.

Authoring (these create files; they refuse to replace an existing file unless overwrite is true, except build_design which owns its outputs):
create_symbol_library / create_footprint_library (libraries from specs) -> build_schematic_sheet (place symbols, connect pins by net name) ->
get_netlist + check_schematic (compiled netlist and ERC-style checks) -> place_connected / auto_place -> build_pcb -> set_pcb_rules -> route_pcb ->
stitch_ground_vias + pour_copper -> check_pcb. build_design runs all of it from one JSON spec. Always run the checks after each step and report
what they say, including nets left unrouted: do not claim a board is finished when check_pcb lists errors. These checks are native approximations:
Altium's own ERC/DRC is the final word."""

mcp = FastMCP("altium", instructions=INSTRUCTIONS)
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
TEXT_LIMIT = 2000


def tool(fn):
    """Register ``fn`` as a read-only tool that runs in a worker thread (parsing a board takes seconds)."""

    @functools.wraps(fn)
    async def runner(*args, **kwargs):
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))

    return mcp.tool(annotations=READ_ONLY)(runner)


WRITE = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False)


def write_tool(fn):
    """Register ``fn`` as a tool that creates files. It never replaces an existing file unless the caller passes overwrite / the tool says so."""

    @functools.wraps(fn)
    async def runner(*args, **kwargs):
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))

    return mcp.tool(annotations=WRITE)(runner)


def _guard(path: str, overwrite: bool) -> str:
    target = Path(path).expanduser().resolve()
    if target.exists() and not overwrite:
        raise AltiumMcpError(f"{target} already exists: pass overwrite=true to replace it (or choose another path)")
    return str(target)


@tool
def describe_file(path: str, revision: str = "") -> dict:
    """What an Altium file is and what it contains: its kind and the number of objects per section (components, nets, rules, wires, parts, ...).

    path: a .SchDoc, .PcbDoc, .SchLib, .PcbLib, .PrjPcb, .OutJob, .BomDoc, ... file.
    revision: Git/Subversion revision to read the file at; empty = the file on disk.
    """
    source = read_source(path, revision)
    snap = content.snapshot(source)
    return {
        "file": source.label,
        "kind": content.kind_name(source),
        "size_bytes": len(source.data),
        "sections": {name: len(entries) for name, entries in snap.items()},
    }


@tool
def list_objects(path: str, section: str, query: str = "", limit: int = 50, offset: int = 0, revision: str = "") -> dict:
    """List the objects of one section of a file with their properties, e.g. schematic 'components' (designator, footprint, parameters, location),
    PCB 'components' / 'nets' (track length, vias, pads) / 'rules', library 'parts', project 'Documents' / 'Parameters'.

    section: a section name from describe_file (case-insensitive).
    query: only objects whose label or any property contains this text (case-insensitive), e.g. 'R12', 'GND', '0402'.
    """
    source = read_source(path, revision)
    snap = content.snapshot(source)
    wanted = next((name for name in snap if name.casefold() == section.strip().casefold()), None)
    if wanted is None:
        raise AltiumMcpError(f"No section {section!r} in {source.label}. Sections: {', '.join(snap) or '(none)'}.")
    items = [
        {"label": entry["label"], **({"properties": entry["props"]} if entry["props"] else {})}
        for entry in snap[wanted].values()
        if content.matches(query, entry["label"], *entry["props"].values())
    ]
    return {"file": source.label, "section": wanted, **content.page(items, limit, offset)}


@tool
def get_text(path: str, offset: int = 0, limit: int = 200, revision: str = "") -> dict:
    """The file as readable text lines (schematic/PCB: one line per object with properties; libraries and project files: their text form).
    Use for grepping or reading whole files; for specific objects prefer list_objects.
    """
    source = read_source(path, revision)
    lines = content.text_lines(source)
    limit, offset = max(1, min(limit, TEXT_LIMIT)), max(0, offset)
    chunk = lines[offset : offset + limit]
    end = offset + len(chunk)
    return {
        "file": source.label,
        "total_lines": len(lines),
        "offset": offset,
        "next_offset": end if end < len(lines) else None,
        "text": "\n".join(chunk),
    }


@tool
def get_design_rules(path: str, kind: str = "", query: str = "", include_disabled: bool = True, limit: int = 100, offset: int = 0, revision: str = "") -> dict:
    """PCB design rules of an Altium project (every .PcbDoc it contains) or of one board: for each rule its kind, enabled flag, priority,
    scope (applies_to / and_scope, Altium query expressions like InNet('GND') or InDifferentialPairClass('USB')) and parameters
    (values with units, e.g. clearance 7mil, min/preferred/max width, via sizes). `kinds` counts the rules per kind.

    path: a .PrjPcb project or a .PcbDoc board.
    kind: only this rule kind, e.g. Clearance, Width, RoutingVias, HoleSize, DiffPairsRouting (case-insensitive).
    query: only rules containing this text in name, kind, scope or any parameter, e.g. 'GND', '10mil'.
    revision: Git/Subversion revision to read at; empty = on disk. Compare revisions with diff_revisions on the .PcbDoc (section 'rules').
    """
    result = designrules.design_rules(path, revision, kind, query, include_disabled)
    return {**{k: v for k, v in result.items() if k != "shown"}, **content.page(result["shown"], limit, offset)}


@tool
def check_design_rules(path: str, max_samples: int = 10, native_checks: bool = True, revision: str = "") -> dict:
    """Check whether the PCB design rules of a project (or one board) have been followed. Combines two sources:
    1. Altium's own Design Rule Check report (.DRC, e.g. in 'Project Outputs for ...') that belongs to the board: its violation count per rule and
       examples, and whether it is current (not more than 2 minutes older than the board, and every entry matching one of the board's enabled rules).
    2. Native checks of the rules that can be verified exactly from the board file: Width, RoutingVias, HoleSize, MinimumAnnularRing
       (rule priority and scopes like InNet / InNetClass / InDifferentialPairClass are honoured; anything else is reported as unchecked).
    Clearance, short-circuit, unrouted nets and the other relational rules need Altium's engine, so they are only known from the report.
    `status` is one of violations / passed / report_stale / unverified (see status_meaning in the result): never treat 'unverified' as a pass.
    If the report is stale or missing, ask the user to re-run the DRC in Altium (Tools > Design Rule Check, or the Design Rule Check output job).

    path: a .PrjPcb project or a .PcbDoc board. max_samples: violation examples kept per rule. native_checks: false = only read the DRC report.
    revision: historical revision (DRC reports are then not used, only the native checks).
    """
    return designrules.check_rules(path, revision, max_samples, native_checks)


@tool
def list_projects(folder: str) -> list[str]:
    """Paths of the Altium projects (.PrjPcb) below a folder."""
    return bom.projects_in(folder)


@tool
def get_bom(project_path: str, revision: str = "", group: bool = True, query: str = "", limit: int = 100, offset: int = 0) -> dict:
    """Bill of materials of a project built from its schematic sheets (and the part choices of its .BomDoc), like Altium's Check BOM:
    designators, quantity, item number, name, description, manufacturer and manufacturer part number.
    Not modelled: assembly variants, repeated-sheet channel expansion, lifecycle/price/stock.

    group: merge identical lines (designators as ranges like R3-R5) as a BOM does; false lists every designator.
    query: only lines containing this text in any field.
    """
    result = bom.bom_lines(project_path, revision, group)
    lines = [line for line in result["lines"] if content.matches(query, *(str(v) for v in line.values()))]
    return {**{k: v for k, v in result.items() if k != "lines"}, **content.page(lines, limit, offset)}


@tool
def bom_diff(project_path: str, old_revision: str = "", new_revision: str = "", group: bool = True, include_unchanged: bool = False, limit: int = 100, offset: int = 0) -> dict:
    """Bill of materials changes of a project between two revisions: added / removed components and changed fields
    (e.g. a swapped part shows 'Manufacturer Part Number: OLD -> NEW').

    old_revision: default HEAD (Git) / BASE (Subversion). new_revision: default the working tree.
    """
    location = locate(project_path)
    old = old_revision or location.default_base
    result = bom.bom_changes(project_path, old, new_revision, group, include_unchanged)
    return {**{k: v for k, v in result.items() if k != "lines"}, **content.page(result["lines"], limit, offset)}


@tool
def list_changed_files(folder: str, old_revision: str = "", new_revision: str = "", summarize: bool = False) -> dict:
    """Altium files below a folder that changed in a Git/Subversion working copy (status A added, D deleted, M modified, R renamed).
    Start here to review changes. Untracked new Altium files are included when comparing against the working tree.

    old_revision: default HEAD (Git) / BASE (Subversion). new_revision: default the working tree.
    summarize: also count object-level changes per section for every file (parses each file, slow for big boards).
    """
    return changes.describe(folder, old_revision, new_revision, summarize)


def _diff_result(old, new, old_label: str, new_label: str, limit: int, offset: int) -> dict:
    found = content.diff_sources(old, new)
    status = "added" if old is None else "removed" if new is None else ("changed" if found else "identical")
    return {
        "old": old_label,
        "new": new_label,
        "status": status,
        "summary": content.summarize(found),
        **content.page([content.change_to_dict(c) for c in found], limit, offset),
    }


@tool
def diff_files(old_path: str, new_path: str, limit: int = 100, offset: int = 0) -> dict:
    """Object-level differences between two Altium files on disk (components added/removed/moved/re-parametrised, net labels, ports, wires,
    PCB nets and rules, project documents and parameters, library parts). A missing side counts as an added / removed file.
    """
    old, new = read_optional(old_path), read_optional(new_path)
    if old is None and new is None:
        raise AltiumMcpError("Neither file exists.")
    return _diff_result(old, new, str(old_path), str(new_path), limit, offset)


@tool
def diff_revisions(path: str, old_revision: str = "", new_revision: str = "", limit: int = 100, offset: int = 0) -> dict:
    """Object-level differences of one Altium file between two revisions (see diff_files for what is reported).

    old_revision: default HEAD (Git) / BASE (Subversion). new_revision: default the file on disk.
    """
    old_revision = old_revision or locate(path).default_base
    old, new = read_optional(path, old_revision), read_optional(path, new_revision)
    if old is None and new is None:
        raise AltiumMcpError(f"{path} exists at neither revision.")
    return _diff_result(old, new, old_revision, new_revision or "working tree", limit, offset)


@tool
def render_svg(path: str, revision: str = "", output_path: str = "") -> dict:
    """Render a schematic or PCB to an SVG file and return its path (open or inspect it with other tools; it is not returned inline).

    output_path: where to write; default a file in the system temp folder.
    """
    from altium_visual_diff.altium import NotAltiumError, render_bytes

    source = read_source(path, revision)
    if source.family != "document":
        raise AltiumMcpError(f"Only schematic and PCB documents can be rendered, not {source.name}.")
    try:
        rendered = render_bytes(source.data, source.name)
    except NotAltiumError as exc:
        raise AltiumMcpError(str(exc)) from exc
    if output_path:
        target = Path(output_path).expanduser().resolve()
    else:
        digest = hashlib.sha1(source.data).hexdigest()[:8]
        folder = Path(tempfile.gettempdir()) / "altium-mcp"
        target = folder / f"{Path(source.name).stem}-{digest}.svg"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(rendered.svg, encoding="utf-8")
    return {"file": source.label, "kind": rendered.kind, "svg_path": str(target), "size_bytes": target.stat().st_size}


@write_tool
def create_project(folder: str, name: str, parameters: dict[str, str] | None = None, overwrite: bool = False) -> dict:
    """Create an empty Altium project ({folder}/{name}.PrjPcb) with optional project parameters. Add documents with add_to_project."""
    return projectfile.create_project(folder, name, parameters, None, overwrite)


@write_tool
def add_to_project(project: str, documents: list[str], parameters: dict[str, str] | None = None) -> dict:
    """List documents (file names next to the .PrjPcb, e.g. 'Power.SchDoc', 'Board.PcbDoc') in a project and optionally set project parameters."""
    return projectfile.add_documents(project, documents, parameters)


@write_tool
def create_symbol_library(path: str, symbols: list[dict], overwrite: bool = False) -> dict:
    """Write a .SchLib from symbol specs. Each spec: {"name", "description", "designator": "U?", "kind", "pins": [...], "parameters": {...}, "footprint": "name"}.
    kind: ic | connector (box symbol; pins {"number","name","type","side"}), resistor | capacitor | inductor | ferrite | diode | led | zener | ntc
    (two pins), nfet | pfet (pins with "role": gate/drain/source). Pin type: input output io passive power open_collector open_emitter hiz;
    side: left right top bottom. A name starting with '!' is drawn with an overbar. parameters become hidden component parameters: use
    Manufacturer, Manufacturer Part Number, Supplier 1, Supplier Part Number 1, Datasheet, Value. footprint names a footprint of the project's PcbLib.
    """
    return symbolsmod.build_schlib(symbols, _guard(path, overwrite))


@write_tool
def create_footprint_library(path: str, footprints: list[dict], overwrite: bool = False) -> dict:
    """Write a .PcbLib from footprint specs (dimensions in mm). Each spec: {"name", "description", "kind", ...} with kind
    chip ({"size": "0603"|"0402"|"0805"|"1206"|"1210"} or pad_w, pad_h, pitch, body_l, body_w),
    dual (pins, pitch, pad_w, pad_l, span, body_l, body_w), quad (pins_per_side, pitch, pad_w, pad_l, span, body, optional exposed {"w","h","number"}),
    header (pins, rows, pitch, drill, pad), pads (explicit [{"n","x","y","w","h","shape","hole"}]). Silk, courtyard (mechanical 15) and a pin 1 mark are added.
    """
    return footprintsmod.build_pcblib(footprints, _guard(path, overwrite))


@write_tool
def build_schematic_sheet(path: str, spec: dict, libraries: dict[str, str], default_library: str = "", overwrite: bool = False) -> dict:
    """Create a .SchDoc from a sheet spec: {"title", "components": [{"ref","symbol","value","parameters","library","at":[x,y] mils,"rotation"}],
    "nets": {"NET": ["U1.3", "R2.1"]}, "ports": [nets shared with other sheets], "power": {"NET": "gnd|signal_gnd|bar|arrow|circle"}, "no_connect": ["U1.5"]}.
    Pins are joined by name with wire stubs ending in net labels / power ports (ground nets are detected) / sheet ports. libraries maps a name to a .SchLib path.
    Nets only join across sheets through listed ports or power ports. Then run check_schematic.
    """
    libs = {name: Path(p) for name, p in libraries.items()}
    return schbuild.build_sheet(_guard(path, overwrite), spec, libs, default_library or None)


@tool
def get_netlist(project: str, query: str = "", limit: int = 100, offset: int = 0) -> dict:
    """The compiled netlist of a project: every net with its pins (REF.PIN), the sheets it spans and its names, plus the components with
    footprint and parameters. Computed from the schematics natively, so it is current with the files on disk. query filters nets by name or pin."""
    nl = netlist.load(project)
    nets = [{"net": n.name, "pins": [f"{r}.{p}" for r, p in n.pins], "sheets": n.sheets} for n in nl.nets if content.matches(query, n.name, *(f"{r}.{p}" for r, p in n.pins))]
    nets.sort(key=lambda n: n["net"].casefold())
    return {"components": len(nl.components), "no_connect": sorted(f"{r}.{p}" for r, p in nl.no_connect), **content.page(nets, limit, offset)}


@tool
def check_schematic(project: str) -> dict:
    """ERC-style check of a project's schematics from the compiled netlist: duplicate / unannotated designators, unconnected pins, single-pin nets,
    split nets (same name on two sheets without a port), several names on one net, output conflicts, missing footprints, footprints not in a
    PcbLib next to the project, symbol pins without pads, missing Manufacturer Part Number. Pins under a No ERC marker are accepted."""
    return netlist.check(netlist.load(project))


@write_tool
def build_pcb(project: str, pcb_path: str, placement: dict, outline_mm: list | dict, silk: list[dict] | None = None, overwrite: bool = False) -> dict:
    """Create a .PcbDoc from a project: the board outline (outline_mm = [width, height] or {"vertices": [[x, y], ...]}), every component of the
    schematic netlist with its footprint from the PcbLib next to the project, and every pad on its net.
    placement: {"U1": {"at": [x_mm, y_mm], "rot": 0, "side": "top"}, ...} (origin lower left; every component needs an entry; see auto_place).
    silk: extra top overlay marks [{"text": "...", "at": [x, y], "height": 1.5}, {"rect": [x0, y0, x1, y1]}]."""
    return pcbbuild.build_pcb(project, _guard(pcb_path, overwrite), placement, outline_mm, silk)


@tool
def place_connected(project: str, fixed: dict, area_mm: list, keepouts_mm: list | None = None, gap_mm: float = 0.7, groups: dict | None = None, halos: dict[str, float] | None = None) -> dict:
    """Propose a placement from connectivity: starting from the fixed components ({"U1": {"at": [x, y], "rot": 0}}, mm), repeatedly place the part most
    strongly tied to placed ones next to the pads it connects to (ground and nets with many pads count little), trying rotation 0 and 90.
    area_mm = [x0, y0, x1, y1] usable board area; keepouts_mm = rectangles to avoid (e.g. under a module); groups = {"name": {"rect": [...], "refs": [...]}}
    confines those parts to a rectangle; halos = {"U1": 2.0} keeps that many mm clear around a fixed fine-pitch part so its pins can escape.
    Returns {"placement": {...}, "unplaced": [...]} for build_pcb. Put ICs, connectors and anything with a fixed position in `fixed`; the rest follows."""
    return pcbbuild.place_connected(project, fixed, area_mm, keepouts_mm, gap_mm, 1.5, groups, halos)


@tool
def auto_place(project: str, regions: dict, fixed: dict | None = None) -> dict:
    """Propose a placement by packing components into rectangles (mm) in the order listed, using each footprint's pads and outline plus a gap:
    regions = {"power": {"rect": [x0, y0, x1, y1], "refs": ["U1", "C1", ...], "rot": 0}}; fixed = {"J1": {"at": [x, y], "rot": 90}} are kept.
    Returns the placement for build_pcb plus components that did not fit (overflow) or were not placed. Put connected parts next to each other in refs."""
    return pcbbuild.auto_place(project, regions, fixed)


@write_tool
def set_pcb_rules(pcb_path: str, clearance_mil: float | None = None, min_width_mil: float | None = None, preferred_width_mil: float | None = None,
                  max_width_mil: float | None = None, via_diameter_mil: float | None = None, via_hole_mil: float | None = None) -> dict:
    """Set the global clearance, track width and via size rules of a board in place (rules with their own scope are untouched)."""
    return projectfile.set_rules(pcb_path, clearance_mil, min_width_mil, preferred_width_mil, max_width_mil, via_diameter_mil, via_hole_mil)


@write_tool
def route_pcb(pcb_path: str, widths: dict[str, float] | None = None, default_width: float = 10.0, nets: list[str] | None = None, skip_nets: list[str] | None = None) -> dict:
    """Autoroute the unrouted nets of a board in place (two layers, 45 degree tracks, vias sized by the rules). widths: {"VBAT": 20} track width in mils
    for power nets, routed first. Nets that already have copper are left alone; skip_nets (e.g. ["GND"] when it will be poured) are not routed.
    Reports nets it could not route with the reason (failed_detail). Always follow with check_pcb."""
    return pcbbuild.route(pcb_path, widths, default_width, nets, skip_nets=skip_nets)


@write_tool
def stitch_ground_vias(pcb_path: str, net: str = "GND") -> dict:
    """Put a via next to every top-side SMD pad of a net (joined by a short track), so a copper fill on the bottom reaches it. Run before route_pcb
    (with skip_nets=[net]) and then pour_copper."""
    return pcbpour.stitch(pcb_path, net)


@write_tool
def pour_copper(pcb_path: str, net: str = "GND", layer: str = "bottom") -> dict:
    """Fill a layer with copper of a net wherever the clearance rule allows (a solid region computed from the copper on the board now, islands that
    touch nothing of the net are dropped). Run after routing; it is not refreshed when the routing changes, so rebuild the board before pouring again."""
    return pcbpour.pour(pcb_path, net, layer)


@tool
def check_pcb(pcb_path: str, project: str = "") -> dict:
    """Geometric check of a board: copper outside the outline, shorts, clearance, minimum track width, unrouted nets (separate pieces), and with a
    project also components / net assignments against the schematic. Outer layers only; it is not Altium's DRC, so confirm with it."""
    return pcbcheck.check(pcb_path, project or None)


@write_tool
def build_design(spec_path: str, steps: list[str] | None = None, route: bool = True) -> dict:
    """Build a whole design from a JSON spec (see designspec.py): steps 'libraries', 'schematic', 'pcb' (default all). Writes the .SchLib, .PcbLib,
    .SchDoc sheets, .PrjPcb and .PcbDoc next to the spec, replacing the files it generated before, and returns the schematic and board checks."""
    return designspec.build(spec_path, steps, route)


def main() -> None:
    childprocs.install()
    mcp.run()


if __name__ == "__main__":
    main()
