# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A key that can't go into a request header, said without the key.

The HTTP client refuses a header with a stray newline, carriage return, tab or space at its end, and its
error quotes the whole header: the key. A letter outside ASCII fails even earlier, with an error that is
none of the client's own and quotes that letter. So that error's text is never copied anywhere; the variable that
holds the key is named instead, since that is what a person can repair.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import httpx


class BadKey(Exception):
    """The key can't be sent; the message names its variable, never its value."""


def unsendable(env_name: str | None) -> str:
    return (f"the key in ${env_name} can't be sent: it holds a stray space, newline or non-ASCII letter. "
            "Set it again without that (`echo` adds a newline, `printf %s` doesn't)")


@contextmanager
def naming(env_name: str | None) -> Iterator[None]:
    """Around a request that sends the key in $`env_name`: the client's refusal of it becomes a BadKey.
    With None no key is sent, so there is none to name or to hide."""
    try:
        yield
    except (httpx.LocalProtocolError, UnicodeEncodeError) as err:
        if env_name is None or getattr(err, "encoding", "ascii") != "ascii":  # headers are encoded as ASCII, bodies as UTF-8
            raise
        raise BadKey(unsendable(env_name)) from None
