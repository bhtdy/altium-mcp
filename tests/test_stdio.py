import sys

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from conftest import git


def test_git_backed_tools_work_over_stdio(project_repo):
    """git children must not inherit the server's stdin pipe, or a tool that runs git hangs on Windows."""

    async def run():
        params = StdioServerParameters(command=sys.executable, args=["-m", "altium_mcp"])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                with anyio.fail_after(60):
                    return await session.call_tool("list_changed_files", {"folder": str(project_repo)})

    result = anyio.run(run)
    assert not result.isError and "board.PrjPcb" in result.content[0].text
