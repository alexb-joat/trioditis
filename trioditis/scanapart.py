# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The privacy scan of a long prompt, in a process of its own.

Python's `re` holds the interpreter lock from the start of a search to its end, and on 5 MB of text one detector takes
over 2 s (25 December 2026, a laptop). A worker thread doesn't help: every other request, open stream and /health stood
still meanwhile. Another process has its own lock. It runs the same `detect_sensitive` on the whole text, so it finds the
same; the text goes to it through a pipe and nowhere else.

The caller waits for the answer before anything is sent to a model. Whatever goes wrong with the process, also when it
doesn't answer in time, the scan is then done here, in the caller's thread: slower for the others, never left out.
"""

from __future__ import annotations

import atexit
import json
import os
import re
import signal
import subprocess
import sys
import threading
from pathlib import Path

from .config import Privacy
from .security import detect_sensitive

MAX_SCANS = min(4, os.cpu_count() or 1)  # at the same time; the next one waits
KEEP_CHARS = 1_000_000  # after a longer text the process ends, which gives its memory back; a new one takes about 0.3 s
# How long a scan may take before its process is stopped: about ten times what a busy laptop needed (6 s for 2 million
# characters, 36 s for 15 million), as a machine that swaps is slow, not stuck.
LIMIT_S = 20
LIMIT_S_PER_MILLION = 20

_CHILD = "import json, sys; sys.path[:] = json.loads(sys.argv[1]); from trioditis.scanapart import serve; serve()"
_slots = threading.BoundedSemaphore(MAX_SCANS)
_lock = threading.Lock()  # for _idle and _warned
_idle: _Scanner | None = None  # one process is kept for the next long prompt (about 35 MB)
_warned = False


def limit_s(chars: int) -> float:
    return LIMIT_S + LIMIT_S_PER_MILLION * chars / 1_000_000


class _Scanner:
    def __init__(self):
        path = [*sys.path, str(Path(__file__).resolve().parent.parent)]
        # -I: nothing is imported from the folder the server runs in before the path is this process's own.
        self.proc = subprocess.Popen([sys.executable, "-I", "-c", _CHILD, json.dumps(path)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def ask(self, text: str, privacy: Privacy) -> list[str]:
        # Killed, the process closes its pipes, which ends a write or read that waits for it with an error.
        timer = threading.Timer(limit_s(len(text)), self.proc.kill)
        timer.daemon = True
        timer.start()
        try:
            return self._ask(text, privacy)
        finally:
            timer.cancel()

    def _ask(self, text: str, privacy: Privacy) -> list[str]:
        data = text.encode("utf-8", "surrogatepass")
        rules = {**vars(privacy), "patterns": [(p.pattern, p.flags) for p in privacy.patterns]}
        self.proc.stdin.write(json.dumps({"bytes": len(data), "privacy": rules}).encode() + b"\n")
        self.proc.stdin.write(data)
        self.proc.stdin.flush()
        found = json.loads(self.proc.stdout.readline())
        if not isinstance(found, list):
            raise ValueError("no list of names")
        return found

    def stop(self) -> None:
        self.proc.kill()  # it holds nothing to save
        self.proc.wait()
        for pipe in (self.proc.stdin, self.proc.stdout):
            try:
                pipe.close()
            except OSError:  # text that was never read
                pass


def serve() -> None:
    """The process's side: one line of JSON with the rules and the text's size, the text, one line back with the names of
    the detectors that fired. Ends when the server does, as its input ends then."""
    # Ctrl-C and a service's stop reach the whole group; the server decides when to stop.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    asked, answer = sys.stdin.buffer, sys.stdout.buffer
    while line := asked.readline():
        ask = json.loads(line)
        data = asked.read(ask["bytes"])
        if len(data) < ask["bytes"]:
            return
        rules = ask["privacy"]
        privacy = Privacy(**{**rules, "keywords": tuple(rules["keywords"]),
                             "patterns": tuple(re.compile(p, flags) for p, flags in rules["patterns"])})
        answer.write(json.dumps(detect_sensitive(data.decode("utf-8", "surrogatepass"), privacy)).encode() + b"\n")
        answer.flush()


def detect_apart(text: str, privacy: Privacy) -> list[str]:
    """`detect_sensitive`, run in another process. Blocks: call it from a worker thread."""
    global _idle
    if not privacy.enabled or not text:
        return []
    with _slots:
        with _lock:
            scanner, _idle = _idle, None
        try:
            if scanner is None or scanner.proc.poll() is not None:
                scanner = _Scanner()
            found = scanner.ask(text, privacy)
        except (OSError, ValueError, TypeError) as err:
            if scanner is not None:
                scanner.stop()
            _warn(err)
            return detect_sensitive(text, privacy)
        with _lock:
            if _idle is None and len(text) <= KEEP_CHARS:
                scanner, _idle = None, scanner
        if scanner is not None:
            scanner.stop()
        return found


def _warn(err: Exception) -> None:
    global _warned
    with _lock:
        said, _warned = _warned, True
    if not said:
        print(f"warning: the process that scans long prompts for private data failed or took too long "
              f"({type(err).__name__}); they are scanned inside the server instead, and other requests wait meanwhile", file=sys.stderr)


@atexit.register
def close() -> None:
    global _idle
    with _lock:
        scanner, _idle = _idle, None
    if scanner is not None:
        scanner.stop()
