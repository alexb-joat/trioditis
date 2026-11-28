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


def test_every_copy_source_is_in_the_build_context():
    copies = re.findall(r"^(?:COPY|ADD)\s+(?!--from)(.+?)\s+\S+\s*$",
                        (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M)
    assert copies, "no COPY lines found"
    for src in copies:
        for rel in src.split():
            assert not _ignored(rel.rstrip("/"), _rules()), f"COPY {rel} is ignored by .dockerignore"
