"""Keep child processes (git, svn) off the server's stdin.

An MCP stdio server reads requests from its stdin pipe. A child that inherits that handle (what the libraries' plain
``subprocess.run`` calls do) can block forever on Windows while git inspects the handle, which hangs the tool call.
"""

from __future__ import annotations

import subprocess

_original_init = subprocess.Popen.__init__


def _init(self, *args, **kwargs):
    if kwargs.get("stdin") is None and not (len(args) > 2 and args[2] is not None):
        kwargs["stdin"] = subprocess.DEVNULL
    _original_init(self, *args, **kwargs)


def install() -> None:
    if subprocess.Popen.__init__ is _original_init:
        subprocess.Popen.__init__ = _init
