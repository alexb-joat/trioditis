# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Every source file points to NOTICE, as section 7 of the AGPL asks for added terms.

The licence says whoever adds terms "must place, in the relevant source files, a
statement of the additional terms ... or a notice indicating where to find the
applicable terms". A new file without the two header lines fails here.
"""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SPDX = "# SPDX-License-Identifier: AGPL-3.0-or-later"
POINTER = "# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE."
PATTERNS = ("*.py", "*.sh", "*.ps1", "Dockerfile")


def _source_files() -> list[str]:
    try:
        out = subprocess.run(["git", "ls-files", *PATTERNS], cwd=ROOT, capture_output=True,
                             text=True, check=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("not a git checkout, so the tracked source files can't be listed")
    return out.split()


def test_every_source_file_points_to_notice():
    files = _source_files()
    assert files, "git ls-files found no source files"
    missing = []
    for rel in files:
        head = (ROOT / rel).read_text(encoding="utf-8").splitlines()[:3]
        if SPDX not in head or POINTER not in head:
            missing.append(rel)
    assert not missing, (f"{len(missing)} source file(s) lack the two header lines "
                         f"(SPDX + NOTICE pointer) in their first 3 lines: {missing[:10]}")


def test_notice_names_both_section_7_terms():
    text = (ROOT / "NOTICE").read_text(encoding="utf-8")
    assert "section 7(c)" in text and "section 7(e)" in text
