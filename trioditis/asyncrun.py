# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Run a command's coroutine without Windows printing a traceback for a connection the other side already closed.

On Windows, asyncio's proactor transport calls `socket.shutdown()` while it closes a connection. When the server
has already reset that connection, the call raises `ConnectionResetError` inside a loop callback, and asyncio's
default handler prints it as "Exception in callback _ProactorBasePipeTransport._call_connection_lost()" with a
full traceback. Nothing is lost: the request already failed and the command reports that in its own words. The
traceback only buries that message (seen in CI on Windows, 3 Dec 2026, with anyio 4.16.0, when a test server
hung up). Every other loop error still goes to asyncio's default handler.
"""

from __future__ import annotations

import asyncio
from collections.abc import Coroutine
from typing import Any, TypeVar

T = TypeVar("T")


def _is_closing_reset(context: dict[str, Any]) -> bool:
    """True for a reset raised while asyncio closes a connection, and for nothing else."""
    return isinstance(context.get("exception"), ConnectionResetError) and "connection_lost" in repr(
        context.get("handle")
    )


def _handler(loop: asyncio.AbstractEventLoop, context: dict[str, Any]) -> None:
    if not _is_closing_reset(context):
        loop.default_exception_handler(context)


def run(coro: Coroutine[Any, Any, T]) -> T:
    """`asyncio.run(coro)`, minus the closing-reset traceback described in the module docstring."""
    with asyncio.Runner() as runner:
        runner.get_loop().set_exception_handler(_handler)
        return runner.run(coro)
