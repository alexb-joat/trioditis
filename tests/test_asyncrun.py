# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""trioditis.asyncrun: drop only the closing-reset traceback that Windows prints, keep every other loop error."""

from __future__ import annotations

import asyncio

from trioditis import asyncrun


def _run_with_callback(callback, caplog):
    """Run a coroutine that schedules `callback` as a loop callback; return what asyncio logged."""

    async def main():
        asyncio.get_running_loop().call_soon(callback)
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        return "done"

    with caplog.at_level("ERROR", logger="asyncio"):
        assert asyncrun.run(main()) == "done"
    return caplog.text


def test_a_reset_while_closing_a_connection_prints_nothing(caplog):
    def _call_connection_lost():  # the name asyncio's proactor transport gives this callback
        raise ConnectionResetError(10054, "An existing connection was forcibly closed by the remote host")

    assert _run_with_callback(_call_connection_lost, caplog) == ""


def test_a_reset_anywhere_else_still_reaches_the_default_handler(caplog):
    def read_reply():
        raise ConnectionResetError(10054, "reset")

    err = _run_with_callback(read_reply, caplog)
    assert "Exception in callback" in err and "ConnectionResetError" in err


def test_another_error_while_closing_still_reaches_the_default_handler(caplog):
    def _call_connection_lost():
        raise OSError("disk full")

    err = _run_with_callback(_call_connection_lost, caplog)
    assert "Exception in callback" in err and "disk full" in err


def test_run_returns_the_result_and_raises_the_coroutines_error():
    async def answer():
        return 42

    async def fail():
        raise ValueError("bad")

    assert asyncrun.run(answer()) == 42
    try:
        asyncrun.run(fail())
    except ValueError as e:
        assert str(e) == "bad"
    else:
        raise AssertionError("the coroutine's error was swallowed")
