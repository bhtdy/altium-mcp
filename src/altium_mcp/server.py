"""MCP server exposing Altium Designer file reading, diffing, BOM and rendering tools."""

from __future__ import annotations

import functools
import hashlib
import tempfile
from pathlib import Path

import anyio
from mcp.server.fastmcp import FastMCP
from mcp.types import ToolAnnotations

from . import bom, changes, childprocs, content, designrules
from .sources import SUPPORTED, AltiumMcpError, locate, read_optional, read_source

INSTRUCTIONS = f"""Tools for Altium Designer files. Use them whenever you meet one of these file types instead of trying to read the binary:
{SUPPORTED}. No Altium installation is needed and nothing is modified.

Workflow: list_changed_files (what changed in a repo) -> diff_revisions / diff_files (object-level changes of one file) ->
describe_file, list_objects, get_text (what a file contains). get_bom and bom_diff cover a project's bill of materials, get_design_rules its PCB
design rules (clearance, width, vias, ...); check_design_rules says whether they have been followed (Altium DRC report + native checks; never treat status 'unverified' as a pass).
render_svg writes a drawing of a schematic or PCB to a file. Results are paged: pass next_offset as offset to continue.
Revisions are Git revisions (HEAD, HEAD~1, a tag, a hash) or Subversion revisions (BASE, HEAD, 120); an empty revision means the
file as it is on disk."""

mcp = FastMCP("altium", instructions=INSTRUCTIONS)
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
TEXT_LIMIT = 2000


def tool(fn):
    """Register ``fn`` as a read-only tool that runs in a worker thread (parsing a board takes seconds)."""

    @functools.wraps(fn)
    async def runner(*args, **kwargs):
        return await anyio.to_thread.run_sync(functools.partial(fn, *args, **kwargs))

    return mcp.tool(annotations=READ_ONLY)(runner)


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


def main() -> None:
    childprocs.install()
    mcp.run()


if __name__ == "__main__":
    main()
