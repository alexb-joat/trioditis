# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Show the work: one line per chat request, for `serve`'s output and `trioditis watch`, and the optional note at the
end of an answer. Built from a decision-log record, so the live line and a line read back from the log are the same.
Never the prompt, even with `logging.log_prompts` on."""

from __future__ import annotations

import json
import logging
import os
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

FIRST_MATCH = "first match: "  # starts the reason that says where the privacy check's matches are

ROUTE_W, MODEL_W, WHERE_W = 10, 16, 18


def where(provider: str | None, local: bool | None) -> str:
    """"ollama · local", "anthropic · cloud"; just "local" or "cloud" for records written before 1.0.1."""
    kind = "local" if local else "cloud" if local is False else ""
    return " · ".join(x for x in (provider, kind) if x)


def _secs(ms) -> str:
    """"340 ms" under a second, "1.4 s" from there: a fast local answer never reads "0.0 s"."""
    if not isinstance(ms, (int, float)) or isinstance(ms, bool):
        return ""
    return f"{round(ms)} ms" if ms < 999.5 else f"{ms / 1000:.1f} s"


def _tokens(usage) -> str:
    if not isinstance(usage, dict):
        return ""
    i, o = usage.get("prompt_tokens"), usage.get("completion_tokens")
    if not isinstance(i, int) or not isinstance(o, int):
        return ""
    return f"{_k(i)}→{_k(o)} tok"


def _k(n: int) -> str:
    return f"{n / 1000:.1f}k" if n >= 1000 else str(n)


def _found(sensitive) -> str:
    return ", ".join(sensitive) + " found" if sensitive else ""


def _failed(attempts) -> str:
    """The models tried before the one that answered: "after gpt 429, claude-sonnet ConnectTimeout"."""
    out = []
    for a in attempts or []:
        if not isinstance(a, dict) or a.get("error") == "total_timeout" and not a.get("model"):
            continue
        why = a.get("status") or a.get("error") or "failed"
        out.append(f"{a.get('model')} {why}")
    return "after " + ", ".join(out) if out else ""


def line(rec: dict) -> str:
    """One aligned line for a decision-log record:

        14:02:11  code       → local-coder      ollama · local       1.4 s  830→212 tok  email found, kept local
        14:03:02  reasoning  ✗ refused 422      password found; no local model can serve this request
    """
    ts = str(rec.get("ts") or "")
    clock = ts[11:19] if len(ts) >= 19 else time.strftime("%H:%M:%S")
    route = str(rec.get("route") or "-")
    model, status = rec.get("model"), rec.get("status")
    found = next((str(r).removeprefix(FIRST_MATCH) for r in rec.get("reasons") or []
                  if str(r).startswith(FIRST_MATCH)), _found(rec.get("sensitive")))
    notes: list[str] = []
    if model and isinstance(status, int) and status < 400:
        head = f"→ {model:<{MODEL_W}} {where(rec.get('provider'), rec.get('local')):<{WHERE_W}}"
        timing = f"{_secs(rec.get('latency_ms')):>6}  {_tokens(rec.get('usage'))}".rstrip()
        notes += [timing, f"{found}, kept local" if found else "", _failed(rec.get("failed_attempts"))]
        if rec.get("cancelled"):
            notes.append("client left before the end")
        if rec.get("prompt_truncated"):
            notes.append("prompt cut to fit")
    else:
        what = rec.get("error") or "failed"
        head = f"✗ {f'{what} {status}':<{MODEL_W}} {where(rec.get('provider'), rec.get('local')) if model else '':<{WHERE_W}}"
        reasons = rec.get("reasons") or []
        last = str(reasons[-1]) if what == "refused" and reasons else ""  # the router's own message, as sent
        if FIRST_MATCH.strip().lower() in last.lower():
            found = _found(rec.get("sensitive"))  # the message says where
        notes += [f"{model}" if model else "", found, last, _failed(rec.get("failed_attempts"))]
    client = rec.get("client")
    if client:
        notes.append(f"from {client}")
    tail = "  ".join(n for n in notes if n)
    text = f"{clock}  {route:<{ROUTE_W}} {head} {tail}".rstrip()
    # `watch` reads whatever log is in the folder: its text must not steer the terminal.
    return text if text.isprintable() else "".join(c if c.isprintable() else "?" for c in text)


def reply_note(route: str, model: str, provider: str | None, local: bool | None, sensitive) -> str:
    """The note `logging.show_work_in_reply` adds to the end of a text answer."""
    found = _found(sensitive)
    return (f"\n\n— Trioditis: {route} → {model} ({where(provider, local)})"
            + (f"; {found}, kept local" if found else ""))


def say(text: str, stream=None) -> None:
    """Print a line without ever failing the request it describes (or stopping `watch`): a console that can't show
    "→" gets "->"."""
    out = stream or sys.stdout
    if out is None:
        return
    try:
        out.write(text + "\n")
        out.flush()
    except UnicodeEncodeError:
        safe = text.replace("→", "->").replace("✗", "x").replace("—", "-").replace("·", "|")
        enc = getattr(out, "encoding", None) or "ascii"
        try:  # a model or client name in another script: "?" for what the console can't show
            out.write(safe.encode(enc, errors="replace").decode(enc) + "\n")
            out.flush()
        except (LookupError, OSError, ValueError, UnicodeError):
            pass
    except (OSError, ValueError):
        pass  # a closed or broken console: the decision log still has the record


class OneLinePerRequest(logging.Filter):
    """uvicorn's access line for a chat request ("POST /v1/chat/completions 200") says less than the line above it,
    so while `serve` prints those lines it is dropped. Only for requests that reached the chat handler, which always
    prints one: a 401 from the key check, or a 413, keeps its access line. Matched by client address and port, which
    a keep-alive connection reuses only after the previous request's access line is out."""

    PATH = "/v1/chat/completions"

    def __init__(self) -> None:
        super().__init__()
        self.shown: set[str] = set()

    def mark(self, client) -> None:
        if client and len(self.shown) < 10_000:  # bounded: with uvicorn's access log off, nothing ever removes one
            self.shown.add(f"{client[0]}:{client[1]}")

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and str(args[2]).split("?")[0] == self.PATH \
                and args[0] in self.shown:
            self.shown.discard(args[0])
            return False
        return True


# ------------------------------------------------------------------ trioditis watch

def _records(raw: str) -> Iterator[dict]:
    for text in raw.splitlines():
        try:
            rec = json.loads(text)
        except (ValueError, RecursionError):
            continue
        if isinstance(rec, dict):
            yield rec


def watch(path: Path, lines: int = 10, follow: bool = True, poll_s: float = 0.5,
          out=None, stop: Callable[[], bool] = lambda: False) -> int:
    """Print the last `lines` records of the decision log, then each new one as `serve` writes it. Follows the log
    across its move to <name>.1 at the size cap (a new file at the same path), reading what was left of the old one
    first. Positions are byte offsets, and a line still being written waits for the next look."""
    out = out or sys.stdout
    if not path.exists() and not follow:
        print(f"error: no decision log at {path}. Start `trioditis serve` in the folder it runs from, or set "
              f"logging.path in config.yaml", file=sys.stderr)
        return 1
    pos, ident = 0, None
    if path.exists():
        data = path.read_bytes()
        pos, ident = data.rfind(b"\n") + 1, _ident(path)
        for rec in list(_records(data[:pos].decode("utf-8", errors="replace")))[-lines:] if lines > 0 else []:
            say(line(rec), out)
    elif follow:
        say(f"waiting for {path} (start `trioditis serve`; Ctrl+C stops)", out)
    while follow and not stop():
        time.sleep(poll_s)
        try:
            now, size = _ident(path), path.stat().st_size
        except OSError:  # not there yet, or moved to .1 between two looks: the next look finds the new file
            continue
        if now != ident:  # moved to .1 and started again
            moved = path.with_name(path.name + ".1")
            if ident is not None and _ident(moved) == ident:
                _show_from(moved, pos, out, whole=True)  # what was written after the last look, before the move
            pos, ident = 0, now
        elif size < pos:  # cut short in place
            pos = 0
        pos = _show_from(path, pos, out)
    return 0


def _show_from(path: Path, pos: int, out, whole: bool = False) -> int:
    """Print the complete lines from byte `pos` on and return where the next look starts. `whole`: the file is
    finished, so a last line without its line end counts too."""
    try:
        with path.open("rb") as f:
            f.seek(pos)
            chunk = f.read()
    except OSError:
        return pos
    end = len(chunk) if whole else chunk.rfind(b"\n") + 1
    for rec in _records(chunk[:end].decode("utf-8", errors="replace")):
        say(line(rec), out)
    return pos + end


def _ident(path: Path) -> tuple[int, int] | None:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_dev, st.st_ino)
