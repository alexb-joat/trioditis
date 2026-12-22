# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Run CI's test and lint steps on this machine, in one command, before a push.

    python scripts/check.py            # tests, smoke test, example-config check, lint
    python scripts/check.py --full     # also the Docker image smoke test (needs Docker)
    python scripts/check.py --online   # also the dependency audit (needs the network)
    python scripts/check.py --dry-run  # list the steps and their commands, run nothing

One line per step: ok or FAIL with its duration. A failed step prints the end of
its output. The exit code is the number of failed steps, so 0 means all passed. A default
step that cannot run (its program or module is missing) counts as failed; a --full or
--online step that cannot run is skipped.

The steps mirror .github/workflows/ci.yml. tests/test_check_matches_ci.py fails when
CI gains a step that is neither here nor listed in CI_ONLY with a reason.
The pre-push hook in .githooks runs this file: `git config core.hooksPath .githooks`.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import time
import venv
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TAIL_LINES = 40


@dataclass(frozen=True)
class Step:
    name: str
    argv: list[str]  # "python" means the interpreter running this script
    ci: str  # the ci.yml command this step stands for (kept equal by the test)
    when: str = "always"  # always | full | online
    needs: list[str] = field(default_factory=list)  # programs that must be on PATH, else the step is skipped
    modules: list[str] = field(default_factory=list)  # must import in this interpreter, else the step is skipped
    hint: str = ""  # how to get what a skipped step needs


DEV = "pip install --require-hashes --no-deps -r requirements-dev.txt"

STEPS = [
    Step("tests", ["python", "-m", "pytest", "-q"], ci="python -m pytest -q", modules=["pytest"], hint=DEV),
    Step("smoke", ["python", "scripts/smoke.py"], ci="python scripts/smoke.py"),
    Step("config", ["python", "-m", "trioditis", "--config", "config.example.yaml", "check"],
         ci="python -m trioditis --config config.example.yaml check"),
    Step("lint", ["python", "-m", "ruff", "check", "."], ci="ruff check --output-format=github .",
         modules=["ruff"], hint=DEV),
    Step("docker", ["python", "scripts/docker_smoke.py"], ci="python3 scripts/docker_smoke.py", when="full", needs=["docker"],
         hint="install Docker, or leave out --full"),
    Step("kubernetes", ["python", "scripts/kubernetes_smoke.py"], ci="python3 scripts/kubernetes_smoke.py", when="full",
         needs=["docker"], hint="install Docker, or leave out --full"),
    Step("audit", ["audit"], ci="pip-audit -r requirements.txt -r requirements-postgres.txt --require-hashes --strict", when="online"),
]

# CI commands that are deliberately not run here, each with its reason.
CI_ONLY = {
    "pip install": "environment setup: run it once in your own virtualenv instead (CONTRIBUTING.md)",
    "python -m pytest -q tests/test_postgres.py": "needs a Postgres server: TESTING.md has the two commands",
    "python -m venv /tmp/audit": "part of the audit step, which builds its own throwaway environment here",
}


def run_audit() -> subprocess.CompletedProcess[str]:
    """pip-audit from its own hash-pinned lockfile, in a throwaway environment, as CI does."""
    with tempfile.TemporaryDirectory(prefix="trioditis-audit-") as tmp:
        venv.create(tmp, with_pip=True)
        py = Path(tmp) / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        install = subprocess.run([str(py), "-m", "pip", "install", "-q", "--require-hashes", "--no-deps",
                                  "-r", "requirements-audit.txt"], cwd=ROOT, capture_output=True, text=True)
        if install.returncode:
            return install
        return subprocess.run([str(py), "-m", "pip_audit", "-r", "requirements.txt",
                               "-r", "requirements-postgres.txt", "--require-hashes", "--strict"],
                              cwd=ROOT, capture_output=True, text=True)


def run_step(step: Step) -> tuple[str, float, str]:
    """Return (status, seconds, output tail); status is ok, FAIL or skip."""
    hint = f"; {step.hint}" if step.hint else ""
    missing = [p for p in step.needs if shutil.which(p) is None]
    if missing:
        return "skip", 0.0, f"{', '.join(missing)} not found on PATH{hint}"
    absent = [m for m in step.modules if importlib.util.find_spec(m) is None]
    if absent:
        return "skip", 0.0, f"{', '.join(absent)} not installed in {sys.executable}{hint}"
    start = time.monotonic()
    if step.argv == ["audit"]:
        proc = run_audit()
    else:
        argv = [sys.executable if a == "python" else a for a in step.argv]
        proc = subprocess.run(argv, cwd=ROOT, capture_output=True, text=True)
    took = time.monotonic() - start
    out = (proc.stdout + proc.stderr).rstrip().splitlines()
    return ("ok" if proc.returncode == 0 else "FAIL"), took, "\n".join(out[-TAIL_LINES:])


def selected(steps: list[Step], full: bool, online: bool) -> list[Step]:
    return [s for s in steps if s.when == "always" or (s.when == "full" and full) or (s.when == "online" and online)]


def main(argv: list[str] | None = None, steps: list[Step] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Run CI's test and lint steps locally.")
    ap.add_argument("--full", action="store_true", help="also run the slow steps (Docker image smoke test)")
    ap.add_argument("--online", action="store_true", help="also run steps that need the network (dependency audit)")
    ap.add_argument("--dry-run", action="store_true", help="list the steps and commands; run nothing")
    args = ap.parse_args(argv)
    every = steps if steps is not None else STEPS
    todo = selected(every, args.full, args.online)
    if args.dry_run:
        for s in todo:
            print(f"{s.name:<8} {' '.join(s.argv)}")
        return 0
    failed = 0
    for s in todo:
        status, took, tail = run_step(s)
        if status == "skip" and s.when == "always":
            status = "FAIL"  # a default step that cannot run would let a push through untested
        print(f"{status:<5} {s.name:<8} {took:6.1f} s" + (f"  ({tail})" if status == "skip" else ""), flush=True)
        if status == "FAIL":
            failed += 1
            print("      " + tail.replace("\n", "\n      "), flush=True)
    skipped = [s.name for s in every if s not in todo]
    if skipped:
        print(f"not run: {', '.join(skipped)} (see --full, --online)")
    return min(failed, 125)


if __name__ == "__main__":
    sys.exit(main())
