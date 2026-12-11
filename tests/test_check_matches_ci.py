# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""scripts/check.py must run every test and lint step CI runs, or say why it doesn't."""

import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import check  # noqa: E402


def normalise(line: str) -> str:
    """One command, with the program's directory dropped: /tmp/audit/bin/pip-audit -> pip-audit."""
    words = line.split()
    if not words:
        return ""
    words[0] = words[0].rsplit("/", 1)[-1]
    return " ".join(words)


def ci_commands() -> list[str]:
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    lines = []
    for job in workflow["jobs"].values():
        for step in job.get("steps", []):
            for line in str(step.get("run", "")).splitlines():
                if line.strip():
                    lines.append(normalise(line.strip()))
    return lines


def test_every_ci_command_is_run_by_check_or_listed_as_ci_only():
    covered = {normalise(s.ci) for s in check.STEPS}
    missing = [c for c in ci_commands() if c not in covered and not any(key in c for key in check.CI_ONLY)]
    assert not missing, f"ci.yml runs these but scripts/check.py doesn't (add a Step, or a CI_ONLY entry with its reason): {missing}"


def test_every_check_step_still_exists_in_ci():
    commands = set(ci_commands())
    stale = [s.name for s in check.STEPS if normalise(s.ci) not in commands]
    assert not stale, f"scripts/check.py steps whose ci command is gone from ci.yml: {stale}"


def test_dry_run_lists_default_steps_only(capsys):
    assert check.main(["--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "pytest" in out and "smoke.py" in out
    assert "docker_smoke" not in out and "audit" not in out


def test_exit_code_counts_failed_steps(capsys):
    steps = [
        check.Step("pass", ["python", "-c", "pass"], ci=""),
        check.Step("fail1", ["python", "-c", "raise SystemExit(3)"], ci=""),
        check.Step("fail2", ["python", "-c", "print('boom'); raise SystemExit(1)"], ci=""),
        check.Step("absent", ["python", "-c", "pass"], ci="", when="full", needs=["no-such-program-xyz"]),
        check.Step("nomodule", ["python", "-c", "pass"], ci="", when="full", modules=["no_such_module_xyz"], hint="pip install it"),
        check.Step("required", ["python", "-c", "pass"], ci="", modules=["no_such_module_xyz"]),
    ]
    assert check.main(["--full"], steps=steps) == 3
    out = capsys.readouterr().out
    assert "ok    pass" in out and "FAIL  fail1" in out and "boom" in out
    assert "skip  absent" in out and "FAIL  required" in out  # a default step that cannot run fails the push
    assert "skip  nomodule" in out and "no_such_module_xyz not installed" in out and "pip install it" in out
