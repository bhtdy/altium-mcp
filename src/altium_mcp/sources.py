"""Reading Altium files from disk or from a Git / Subversion revision."""

from __future__ import annotations

import fnmatch
import os
from dataclasses import dataclass
from pathlib import Path

from altium_visual_diff import gitutil, svnutil
from altium_visual_diff.altium import candidate_kind
from altium_visual_diff.bomdiff import Side
from altium_visual_diff.libraries import lib_kind
from altium_visual_diff.textdocs import text_kind

DOCUMENT = "document"  # schematic or PCB (OLE container)
LIBRARY = "library"
TEXT = "text"  # project, output job, BOM, ... (INI or record text)

SUPPORTED = (
    ".SchDoc, .PcbDoc, .SchDot, .PcbDot, .Sch, .Pcb, .SchLib, .PcbLib, .PrjPcb, .OutJob, .BomDoc, "
    ".LibPkg, .DsnWrk, .PrjScr, .PrjPcbStructure and the other Altium project text files"
)


class AltiumMcpError(Exception):
    """A problem the caller can act on (bad path, unknown revision, unsupported file)."""


@dataclass(frozen=True)
class Source:
    data: bytes
    name: str  # file name with its extension, which decides how the content is read
    label: str  # for messages: "path" or "path @ revision"

    @property
    def family(self) -> str:
        return family_of(self.name)


def family_of(name: str) -> str:
    if text_kind(name):
        return TEXT
    if lib_kind(name):
        return LIBRARY
    if candidate_kind(name):
        return DOCUMENT
    raise AltiumMcpError(f"Unsupported file type: {name}. Supported: {SUPPORTED}.")


def is_altium_path(path: str) -> bool:
    return bool(text_kind(path) or lib_kind(path) or candidate_kind(path))


def _path(value: str | os.PathLike) -> Path:
    return Path(value).expanduser().resolve()


@dataclass(frozen=True)
class Location:
    vcs: str | None  # "git", "svn" or None (not under version control)
    root: Path  # working copy root; the file's own folder when there is no VCS

    @property
    def default_base(self) -> str:
        return "BASE" if self.vcs == "svn" else "HEAD"


def locate(path: str | os.PathLike) -> Location:
    """The version control system (and its working copy root) that manages a file or folder."""
    target = _path(path)
    start = target if target.is_dir() else target.parent
    try:
        vcs = svnutil.detect_vcs(start)
        if vcs == "git":
            return Location("git", gitutil.repo_root(start).resolve())
        if vcs == "svn":
            root = svnutil.find_wc_root(start)
            if root is not None:
                return Location("svn", root.resolve())
    except (gitutil.GitError, svnutil.SvnError):
        pass
    return Location(None, start)


def _relative(path: Path, location: Location) -> str:
    try:
        return path.relative_to(location.root).as_posix()
    except ValueError:
        raise AltiumMcpError(f"{path} is outside the working copy {location.root}") from None


def read_optional(path: str | os.PathLike, revision: str = "") -> Source | None:
    """The file at a revision ("" = the working tree), or None when it does not exist there."""
    target = _path(path)
    label = f"{target} @ {revision}" if revision else str(target)
    if not revision:
        if not target.is_file():
            return None
        data = target.read_bytes()
        try:
            data = gitutil.resolve_lfs(data, cwd=target.parent)
        except gitutil.GitError:
            pass
        return Source(data, target.name, label)
    location = locate(target)
    if location.vcs is None:
        raise AltiumMcpError(f"{target} is not in a Git or Subversion working copy, so revision {revision!r} cannot be read.")
    data = Side(location.vcs, location.root, revision).read(_relative(target, location))
    return None if data is None else Source(data, target.name, label)


def read_source(path: str | os.PathLike, revision: str = "") -> Source:
    source = read_optional(path, revision)
    if source is None:
        where = f"at revision {revision!r}" if revision else "on disk"
        raise AltiumMcpError(f"{_path(path)} does not exist {where}.")
    return source


def side_for(path: str | os.PathLike, revision: str = "") -> tuple[Side, str]:
    """(Side to read project files from, the path of ``path`` relative to the working copy root)."""
    target = _path(path)
    location = locate(target)
    return Side(location.vcs or "git", location.root, revision or None), _relative(target, location)


def find_projects(folder: str | os.PathLike) -> list[Path]:
    """.PrjPcb files below a folder."""
    base = _path(folder)
    found = []
    for dirpath, dirs, files in os.walk(base):
        dirs[:] = [d for d in dirs if d not in (".git", ".svn", ".venv", "node_modules")]
        found += [Path(dirpath) / f for f in files if fnmatch.fnmatch(f.lower(), "*.prjpcb")]
    return sorted(found, key=lambda p: str(p).casefold())
