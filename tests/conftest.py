import asyncio
import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from altium_mcp.server import mcp

DEFAULT_SAMPLES = Path(__file__).resolve().parents[2] / "altium-monkey-fast" / "examples" / "assets"
SAMPLES = Path(os.environ.get("ALTIUM_SAMPLES", DEFAULT_SAMPLES))
BUNNY = SAMPLES / "projects" / "bunny_brain"
BLANK_SCH = SAMPLES / "schdoc" / "blank.SchDoc"

# In CI a missing sample folder must fail the run instead of silently skipping these tests.
needs_samples = pytest.mark.skipif(
    (not BUNNY.is_dir() or not BLANK_SCH.is_file()) and not os.environ.get("CI"),
    reason="altium-monkey sample files not found (run scripts/setup.ps1 or set ALTIUM_SAMPLES)",
)

PROJECT_V1 = """[Design]
Version=1.0
HierarchyMode=0

[Document1]
DocumentPath=power.SchDoc

[Parameter1]
Name=Rev
Value=A
"""
PROJECT_V2 = PROJECT_V1.replace("Value=A", "Value=B") + "\n[Document2]\nDocumentPath=mcu.SchDoc\n"


def call(name: str, **arguments):
    """Call a tool the way an MCP client does and return its decoded JSON result."""

    async def run():
        return await mcp.call_tool(name, arguments)

    result = asyncio.run(run())
    blocks = result[0] if isinstance(result, tuple) else result
    return json.loads(blocks[0].text) if isinstance(blocks, list) else result


def call_error(name: str, **arguments) -> str:
    with pytest.raises(Exception) as info:
        call(name, **arguments)
    return str(info.value)


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-b", "main")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "user.name", "Test")
    git(tmp_path, "config", "core.autocrlf", "false")
    return tmp_path


@pytest.fixture
def project_repo(repo: Path) -> Path:
    """A repo with one committed text project file that is then edited in the working tree."""
    (repo / "board.PrjPcb").write_text(PROJECT_V1, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "v1")
    (repo / "board.PrjPcb").write_text(PROJECT_V2, encoding="utf-8")
    return repo


@pytest.fixture
def sample_repo(repo: Path) -> Path:
    """bunny_brain committed, then its schematic replaced by an empty one in the working tree."""
    for src in BUNNY.iterdir():
        if src.suffix.lower() in (".schdoc", ".pcbdoc", ".prjpcb", ".bomdoc"):
            shutil.copy(src, repo / src.name)
    git(repo, "add", ".")
    git(repo, "commit", "-m", "bunny")
    shutil.copy(BLANK_SCH, repo / "bunny_brain_D.SchDoc")
    return repo
