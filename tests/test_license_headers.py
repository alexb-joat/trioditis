# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Every source file names the licence and the copyright holder, and the package agrees.

A new file without the two SPDX header lines fails here, and so does a pyproject.toml or
LICENSE that names a different licence from the headers.
"""

import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
LICENSE_ID = "Apache-2.0"
SPDX = f"# SPDX-License-Identifier: {LICENSE_ID}"
COPYRIGHT = "# SPDX-FileCopyrightText: 2026 Alex Bubnov"
PATTERNS = ("*.py", "*.sh", "*.ps1", "Dockerfile")


def _source_files() -> list[str]:
    try:
        out = subprocess.run(["git", "ls-files", *PATTERNS], cwd=ROOT, capture_output=True,
                             text=True, check=True, timeout=30).stdout
    except (OSError, subprocess.SubprocessError):
        pytest.skip("not a git checkout, so the tracked source files can't be listed")
    return out.split()


def test_every_source_file_has_the_licence_header():
    files = _source_files()
    assert files, "git ls-files found no source files"
    missing = []
    for rel in files:
        head = (ROOT / rel).read_text(encoding="utf-8").splitlines()[:3]
        if SPDX not in head or COPYRIGHT not in head:
            missing.append(rel)
    assert not missing, (f"{len(missing)} source file(s) lack the two header lines "
                         f"({SPDX!r} and {COPYRIGHT!r}) in their first 3 lines: {missing[:10]}")


def test_package_metadata_names_the_same_licence():
    assert f'license = "{LICENSE_ID}"' in (ROOT / "pyproject.toml").read_text(encoding="utf-8")


def test_license_file_is_the_apache_licence():
    head = (ROOT / "LICENSE").read_text(encoding="utf-8").split()[:4]
    assert head == ["Apache", "License", "Version", "2.0,"]
