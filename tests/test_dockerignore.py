# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""The Docker build context sends only what the Dockerfile copies (audit S14)."""

import fnmatch
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _ignored(rel: str, rules: list[str]) -> bool:
    """Docker's last-match-wins rule for a top-level path (enough for this allowlist)."""
    out = False
    for rule in rules:
        neg = rule.startswith("!")
        pat = rule.lstrip("!").rstrip("/")
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(rel.split("/")[0], pat):
            out = not neg
    return out


def _rules() -> list[str]:
    lines = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    return [ln.strip() for ln in lines if ln.strip() and not ln.startswith("#")]


def test_secrets_and_local_state_stay_out_of_the_build_context():
    rules = _rules()
    for rel in (".env", ".env.bak-1", "config.yaml", "config.yaml.bak", "logs", ".git", ".venv",
                "build", "tests", "scripts", "docs"):
        assert _ignored(rel, rules), f"{rel} would be sent to the Docker daemon"


def test_untracked_junk_inside_the_copied_packages_stays_out():
    """Found in step 5: a stray trioditis/.venv (6.1 MB) went into a locally built image, because the
    allowlist takes trioditis/ whole."""
    rules = _rules()
    for pkg in ("trioditis", "trioditis_metrics", "trioditis/templates"):
        for junk in (".venv", "venv", ".env", ".env.local", "__pycache__", "x.pyc", ".pytest_cache",
                     ".ruff_cache", ".mypy_cache", ".hypothesis", "trioditis.egg-info", ".DS_Store", "x.swp"):
            assert _ignored(f"{pkg}/{junk}", rules), f"{pkg}/{junk} would go into the image"
    for kept in ("trioditis/app.py", "trioditis/templates/env.example", "trioditis/data/routes-heldout.csv"):
        assert not _ignored(kept, rules), f"{kept} is needed in the image"


def test_every_copy_source_is_in_the_build_context():
    copies = re.findall(r"^(?:COPY|ADD)\s+(?!--from)(.+?)\s+\S+\s*$",
                        (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M)
    assert copies, "no COPY lines found"
    for src in copies:
        for rel in src.split():
            assert not _ignored(rel.rstrip("/"), _rules()), f"COPY {rel} is ignored by .dockerignore"
