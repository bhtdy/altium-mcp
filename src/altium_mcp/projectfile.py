"""Creating and editing the project file and the board rules."""

from __future__ import annotations

from pathlib import Path

from altium_monkey import AltiumPcbDoc
from altium_monkey.altium_prjpcb import AltiumPrjPcb

from .sources import AltiumMcpError


def create_project(folder: str | Path, name: str, parameters: dict[str, str] | None = None, documents: list[str] | None = None, overwrite: bool = False) -> dict:
    folder = Path(folder)
    path = folder / f"{name}.PrjPcb"
    if path.exists() and not overwrite:
        raise AltiumMcpError(f"{path} already exists (pass overwrite=true to replace it)")
    folder.mkdir(parents=True, exist_ok=True)
    project = AltiumPrjPcb.create_minimal(name)
    if parameters:
        project.set_parameters(parameters)
    for document in documents or []:
        project.add_document(document)
    project.save(path)
    return {"path": str(path), "documents": documents or []}


def add_documents(project: str | Path, documents: list[str], parameters: dict[str, str] | None = None) -> dict:
    """Add documents (paths relative to the project folder) to a project file; documents already listed are left alone."""
    project = Path(project)
    if not project.is_file():
        raise AltiumMcpError(f"{project} does not exist")
    prj = AltiumPrjPcb(project)
    listed = {Path(d.document_path).name.casefold() if hasattr(d, "document_path") else str(d).casefold() for d in getattr(prj, "documents", [])}
    added = []
    for document in documents:
        if Path(document).name.casefold() in listed:
            continue
        if not (project.parent / document).is_file():
            raise AltiumMcpError(f"{document} does not exist next to the project")
        prj.add_document(document)
        added.append(document)
    if parameters:
        prj.set_parameters(parameters)
    prj.save(project)
    return {"project": str(project), "added": added}


_VIA_ATTRS = {"diameter": ("minimum_width", "preferred_width", "maximum_width"), "hole": ("minimum_hole_width", "preferred_hole_width", "maximum_hole_width")}


def set_rules(pcb_path: str | Path, clearance_mil: float | None = None, min_width_mil: float | None = None, preferred_width_mil: float | None = None,
              max_width_mil: float | None = None, via_diameter_mil: float | None = None, via_hole_mil: float | None = None) -> dict:
    """Set the global ('All' scope) clearance, width and via rules of a board; rules with their own scope are left alone."""
    pcb = AltiumPcbDoc.from_file(pcb_path)
    changed: dict[str, list[str]] = {}
    fmt = lambda v: f"{v:g}mil"
    for rule in pcb.rules:
        if (rule.scope1_expression or "All") != "All" or rule.enabled is False:
            continue
        kind = rule.rule_kind
        edits = {}
        if kind == "Clearance" and clearance_mil is not None:
            edits = {"gap": fmt(clearance_mil), "generic_clearance": fmt(clearance_mil)}
        elif kind == "Width":
            edits = {k: fmt(v) for k, v in (("minimum_width", min_width_mil), ("preferred_width", preferred_width_mil), ("maximum_width", max_width_mil)) if v is not None}
        elif kind == "RoutingVias":
            if via_diameter_mil is not None:
                edits.update({"minimum_width": fmt(via_diameter_mil), "preferred_width": fmt(via_diameter_mil), "maximum_width": fmt(via_diameter_mil)})
            if via_hole_mil is not None:
                edits.update({"minimum_hole_width": fmt(via_hole_mil), "preferred_hole_width": fmt(via_hole_mil), "maximum_hole_width": fmt(via_hole_mil)})
        for attr, value in edits.items():
            if hasattr(rule, attr):
                setattr(rule, attr, value)
                changed.setdefault(rule.name, []).append(f"{attr}={value}")
    pcb.save(pcb_path)
    return {"path": str(pcb_path), "changed": changed}
