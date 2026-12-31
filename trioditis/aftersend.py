# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Responses that send the whole answer first and write the call's records afterwards.

A call's decision-log line and metrics row used to be written while the answer's last bytes waited: in the
stream's `finally`, or before a non-streamed answer was returned. Those writes take well under a millisecond,
but now and then the kernel holds one for 30-40 ms (load diagnostic of 29 Nov 2026: a 4 KB `pwrite64` took
28 ms, on tmpfs; the stalls came in bursts, in some runs and not in others), and the client waited for it. Sending first and writing
afterwards takes that out of every answer's time.

`before` runs when the sending begins. `after` runs once, after the last byte is sent, and also when sending stops
early because the client left, so a call is always recorded and its spending reservation always released. An answer
that was handed over and is never sent runs neither.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from fastapi.responses import JSONResponse, StreamingResponse


class _ThenRun:
    before: Callable[[], None] | None = None
    after: Callable[[], Awaitable[None]] | None = None

    async def _finish(self) -> None:
        pass

    async def __call__(self, scope, receive, send) -> None:
        try:
            before, self.before = self.before, None
            if before is not None:
                before()
            await super().__call__(scope, receive, send)
        finally:
            after, self.after = self.after, None
            try:
                await self._finish()
            finally:  # also when closing the provider's connection failed
                if after is not None:
                    await after()


class JSONThenRun(_ThenRun, JSONResponse):
    """A JSON answer; `after` runs once it is sent."""


class StreamThenRun(_ThenRun, StreamingResponse):
    """A streamed answer; `after` runs once its last byte is sent.

    If the client left mid-stream, the body generator is still paused at a `yield`; closing it here runs its
    `finally` now (it learns it was cancelled and how much was streamed) instead of at garbage collection.
    """

    async def _finish(self) -> None:
        aclose = getattr(self.body_iterator, "aclose", None)
        if aclose is not None:
            await aclose()
