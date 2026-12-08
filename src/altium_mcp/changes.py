"""Which Altium files changed between two revisions, and what changed in them."""

from __future__ import annotations

from pathlib import Path

from altium_visual_diff import gitutil, svnutil
from altium_visual_diff.gitutil import FileChange, read_sides
from altium_visual_diff.renames import untracked_documents

from . import content
from .sources import AltiumMcpError, Location, Source, is_altium_path, locate


def changed_files(folder: str, old_revision: str = "", new_revision: str = "") -> tuple[Location, list[FileChange]]:
    """Altium files below ``folder`` that differ between ``old_revision`` (default HEAD / BASE) and ``new_revision`` (default: the working tree)."""
    location = locate(folder)
    if location.vcs is None:
        raise AltiumMcpError(f"{folder} is not in a Git or Subversion working copy.")
    target = Path(folder).expanduser().resolve()
    try:
        rel = target.relative_to(location.root).as_posix()
    except ValueError:
        raise AltiumMcpError(f"{folder} is outside the working copy {location.root}") from None
    revs = [r for r in (old_revision, new_revision) if r]
    if new_revision and not old_revision:
        revs = [location.default_base, new_revision]
    try:
        if location.vcs == "svn":
            return location, svnutil.changed_files(revs, [] if rel == "." else [rel], cwd=location.root)
        changes = gitutil.changed_files(revs + (["--", rel] if rel != "." else []), cwd=location.root)
        if not new_revision:
            seen = {c.path for c in changes}
            changes += [c for c in untracked_documents([rel] if rel != "." else [], cwd=location.root) if c.path not in seen]
        return location, changes
    except (gitutil.GitError, svnutil.SvnError) as exc:
        raise AltiumMcpError(str(exc)) from exc


def sides_of(change: FileChange, root: Path) -> tuple[Source | None, Source | None]:
    old_data, new_data = read_sides(change, root)
    old = Source(old_data, Path(change.old_path or change.path).name, change.old_path or change.path) if old_data is not None else None
    new = Source(new_data, Path(change.path).name, change.path) if new_data is not None else None
    return old, new


def describe(folder: str, old_revision: str = "", new_revision: str = "", summarize: bool = False) -> dict:
    location, changes = changed_files(folder, old_revision, new_revision)
    files = []
    for change in sorted((c for c in changes if is_altium_path(c.path)), key=lambda c: c.path.casefold()):
        entry = {"path": str(location.root / change.path), "status": change.status}
        if change.old_path and change.old_path != change.path:
            entry["old_path"] = str(location.root / change.old_path)
        if summarize:
            try:
                old, new = sides_of(change, location.root)
                entry["changes"] = content.summarize(content.diff_sources(old, new))
            except Exception as exc:  # one unreadable file must not hide the others
                entry["error"] = str(exc)
        files.append(entry)
    return {
        "vcs": location.vcs,
        "root": str(location.root),
        "old": old_revision or location.default_base,
        "new": new_revision or "working tree",
        "files": files,
    }
