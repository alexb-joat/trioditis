# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Free an httpx response as soon as it is done, instead of at Python's next full garbage collection.

httpx wraps every response's stream so that it can time it: `Response.stream` holds a `BoundAsyncStream` whose
`_response` points back at the response. That loop keeps the response, its connection, socket, transport and
buffers (about 55 objects) alive until a full collection, and under steady load Python's collector ran none in
12 minutes: 40,254 requests left 801,425 unreachable objects, about 112 MB (load diagnostic of 29 Nov 2026).
Once a response is closed nothing reads its stream again, so swapping in an empty one breaks the loop and plain
reference counting frees the rest at once.
"""

from __future__ import annotations

import httpx


def drop_cycle(resp: httpx.Response) -> None:
    """Break the Response <-> stream loop of a closed response; does nothing to one still open."""
    if resp.is_closed:
        resp.stream = httpx.ByteStream(b"")


async def close(resp: httpx.Response) -> None:
    """`resp.aclose()`, then free the response at once (see the module docstring)."""
    try:
        await resp.aclose()
    finally:
        drop_cycle(resp)
