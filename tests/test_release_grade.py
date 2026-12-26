# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""scripts/release_grade.py: the version number has to fit what the changelog says changed (RELEASING.md)."""

import json
import sys
from datetime import date, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import release_grade as rg  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _own_git(monkeypatch):
    """Run git in each test's own folder. A git hook exports GIT_DIR (absolute in a worktree), which would make
    `git tag` read the real repository's tags instead of the test's folder."""
    for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR"):
        monkeypatch.delenv(name, raising=False)


def section(body: str, version: str = "1.1.0") -> rg.Section:
    return rg.parse_changelog(f"# Changelog\n\n## {version} (2026-12-03)\n\n{body}\n\n## 0.0.1 (2026-01-01)\n")[version]


def problems(body: str, prev: str, new: str, contract=()) -> list[str]:
    found, _, _ = rg.judge(section(body, new), rg.parse_version(prev), rg.parse_version(new), list(contract))
    return found


# ---- reading the changelog ----------------------------------------------------------------------------------------

def test_reads_bold_and_hash_headings_and_the_grade_line():
    s = section("Minor: adds `watch`.\n\n**Added**\n- `watch`\n- a key\n\n### Fixed\n- a crash\n\n**Docs**\n- typo")
    assert s.stated == "minor"
    assert s.headings == {"added": 2, "fixed": 1, "docs": 1}
    assert s.unknown == [] and s.loose == 0


def test_a_heading_with_nothing_under_it_does_not_count():
    assert section("Patch: fixes x.\n\n**Added**\n\n**Fixed**\n- x").headings == {"fixed": 1}


def test_topic_headings_and_loose_entries_are_reported_not_guessed():
    s = section("**Security and engineering**\n- pinned\n\n**Spending**\n- caps")
    assert s.unknown == ["Security and engineering", "Spending"] and s.headings == {}
    assert section("- one\n- two").loose == 2


def test_upgrading_may_run_on_but_other_headings_must_match_exactly():
    s = section("Major: the promise.\n\n**Upgrading from 0.x**\n- pipx upgrade\n\n**Changed**\n- classifier")
    assert s.headings == {"upgrading": 1, "changed": 1} and s.unknown == []


def test_ninshubur_style_headings_parse():
    text = "## Unreleased\n\n### Added\n\n- a\n\n## 0.3.1 - 2026-11-29\n\nPatch: fixes b.\n\n### Fixed\n\n- b\n"
    got = rg.parse_changelog(text)
    assert got["Unreleased"].headings == {"added": 1}
    assert got["0.3.1"].headings == {"fixed": 1} and got["0.3.1"].stated == "patch"


# ---- the grade ----------------------------------------------------------------------------------------------------

def test_a_patch_that_adds_something_is_refused_and_names_the_right_number():
    found = problems("Patch: adds watch.\n\n**Added**\n- `watch`\n\n**Fixed**\n- x", "1.0.0", "1.0.1")
    assert any("need minor" in p and "1.1.0" in p and "Added (1)" in p for p in found)


def test_a_minor_with_only_fixes_is_refused():
    found = problems("Minor: fixes.\n\n**Fixed**\n- x", "1.0.1", "1.1.0")
    assert any("the changes need patch" in p and "1.0.2" in p for p in found)


def test_fitting_releases_pass():
    assert problems("Minor: adds watch.\n\n**Added**\n- watch\n\n**Fixed**\n- x", "1.0.1", "1.1.0") == []
    assert problems("Patch: fixes x.\n\n**Fixed**\n- x\n\n**Dependencies**\n- pin", "1.1.0", "1.1.1") == []
    assert problems("Major: drops `plan`.\n\n**Breaking**\n- `plan` removed", "1.4.2", "2.0.0") == []


def test_docs_only_is_nothing_to_release():
    found = problems("Patch: docs.\n\n**Docs**\n- readme\n\n**Known**\n- slow", "0.8.0", "0.8.1")
    assert any("Nothing to release" in p for p in found)


def test_before_1_0_everything_is_a_patch_and_the_middle_number_needs_a_milestone():
    assert problems("Patch: adds a.\n\n**Added**\n- a\n\n**Changed**\n- b", "0.3.0", "0.3.1") == []
    found = problems("Minor: adds a.\n\n**Added**\n- a", "0.3.1", "0.4.0")
    assert any("release it as 0.3.2, or name the milestone" in p for p in found)
    assert problems("Minor (milestone: Approvals): adds a.\n\n**Added**\n- a", "0.3.1", "0.4.0") == []
    found = problems("Patch: adds a.\n\n**Added**\n- a", "0.3.1", "0.3.2")
    assert found == [] and section("Minor (milestone: Approvals): adds a.\n\n**Added**\n- a").milestone == "Approvals"


def test_before_1_0_a_breaking_change_waits_for_a_milestone():
    breaking = "\n\n**Breaking**\n- `--x` is `--y`"
    assert any("Breaking entry before 1.0" in p for p in problems("Minor: renames a flag." + breaking, "0.3.1", "0.4.0"))
    assert any("needs minor" in p for p in problems("Patch: renames a flag." + breaking, "0.3.1", "0.3.2"))
    assert problems("Minor (milestone: Flags): renames a flag." + breaking, "0.3.1", "0.4.0") == []


def test_from_1_0_a_milestone_line_changes_nothing():
    found = problems("Minor (milestone: X): fixes.\n\n**Fixed**\n- x", "1.0.1", "1.1.0")
    assert any("the changes need patch" in p for p in found)


def test_the_first_1_0_0_is_a_promise_and_may_carry_any_change():
    assert problems("Major: the promise.\n\n**Changed**\n- classifier", "0.9.4", "1.0.0") == []


def test_a_skipped_number_is_refused():
    found = problems("Minor: adds a.\n\n**Added**\n- a", "1.0.1", "1.2.0")
    assert any("does not follow 1.0.1" in p and "1.1.0" in p for p in found)


def test_the_grade_line_is_required_and_must_match_the_number():
    assert any("must state the grade" in p for p in problems("**Fixed**\n- x", "1.0.0", "1.0.1"))
    assert any("first line says Minor" in p for p in problems("Minor: oops.\n\n**Fixed**\n- x", "1.0.0", "1.0.1"))


def test_unknown_headings_and_loose_entries_block_a_release():
    assert any("not a standard heading" in p for p in problems("Minor: x.\n\n**Lighter**\n- y", "0.4.0", "0.5.0"))
    assert any("1 entry sits outside" in p for p in problems("Minor: x.\n\n- y\n\n**Added**\n- z", "0.4.0", "0.5.0"))


# ---- the contract tables ------------------------------------------------------------------------------------------

OLD = "## Commands\n\n| Item | Label |\n|---|---|\n| `a` | stable |\n| `b` | experimental |\n| `c` | internal |\n"


def test_a_new_row_needs_a_minor_even_when_experimental():
    new = OLD + "| `watch` | experimental | follows the log |\n"
    assert rg.contract_changes(OLD, new, "compat.md") == [("minor", "compat.md gained `watch` (experimental)")]


def test_removing_or_demoting_a_stable_row_needs_a_major_and_internal_rows_are_ignored():
    gone = OLD.replace("| `a` | stable |\n", "").replace("| `c` | internal |\n", "")
    assert rg.contract_changes(OLD, gone, "c.md") == [("major", "c.md lost `a` (stable)")]
    demoted = OLD.replace("| `a` | stable |", "| `a` | experimental |")
    assert rg.contract_changes(OLD, demoted, "c.md") == [("major", "c.md relabelled `a` from stable to experimental")]


def test_a_contract_change_raises_the_grade_the_headings_ask_for():
    found = problems("Patch: fixes.\n\n**Fixed**\n- x", "1.0.0", "1.0.1", [("minor", "c.md gained `watch` (experimental)")])
    assert any("need minor" in p and "gained `watch`" in p for p in found)


# ---- the real changelog and the command line ----------------------------------------------------------------------

def test_the_real_1_0_1_entry_needed_a_minor():
    """1.0.1 shipped as a patch while it added `trioditis watch` and a config key: the case this check exists for."""
    sections = rg.parse_changelog((REPO / "CHANGELOG.md").read_text(encoding="utf-8"))
    found, want, _ = rg.judge(sections["1.0.1"], (1, 0, 0), (1, 0, 1), [], need_grade_line=False)
    assert want == "minor" and any("release it as 1.1.0" in p for p in found)


def test_next_prints_the_number_unreleased_needs(tmp_path, capsys):
    (tmp_path / "CHANGELOG.md").write_text("## Unreleased\n\n**Added**\n- a\n\n## 1.0.1 (2026-12-02)\n\nPatch: x.\n\n**Fixed**\n- x\n")
    assert rg.main(["--next", "--repo", str(tmp_path)]) == 0
    assert "needs a minor release: 1.1.0 (after 1.0.1)" in capsys.readouterr().out


def test_tag_exits_1_with_the_reason_and_0_when_it_fits(tmp_path, capsys):
    log = tmp_path / "CHANGELOG.md"
    log.write_text("## 1.0.2 (2026-12-03)\n\nPatch: adds a.\n\n**Added**\n- a\n")
    assert rg.main(["--tag", "v1.0.2", "--previous", "1.0.1", "--repo", str(tmp_path)]) == 1
    assert "need minor" in capsys.readouterr().err
    log.write_text("## 1.1.0 (2026-12-03)\n\nMinor: adds a.\n\n**Added**\n- a\n")
    assert rg.main(["--tag", "v1.1.0", "--previous", "1.0.1", "--repo", str(tmp_path)]) == 0
    assert "OK: 1.1.0 is a minor release after 1.0.1" in capsys.readouterr().out


def test_tag_without_its_heading_says_what_to_write(tmp_path, capsys):
    (tmp_path / "CHANGELOG.md").write_text("## Unreleased\n\n**Fixed**\n- x\n")
    assert rg.main(["--tag", "v1.0.2", "--previous", "1.0.1", "--repo", str(tmp_path)]) == 1
    assert "rename '## Unreleased' to '## 1.0.2 (YYYY-MM-DD)'" in capsys.readouterr().err


def test_bad_input_exits_2(tmp_path, capsys):
    assert rg.main(["--next", "--repo", str(tmp_path)]) == 2
    (tmp_path / "CHANGELOG.md").write_text("## Unreleased\n")
    assert rg.main(["--tag", "1.2", "--repo", str(tmp_path)]) == 2
    assert "not a version" in capsys.readouterr().err


@pytest.mark.parametrize("text", ["v1.2.3", "1.2.3"])
def test_versions_read_with_or_without_v(text):
    assert rg.parse_version(text) == (1, 2, 3)


@pytest.mark.parametrize("days, code", [(0, 0), (30, 0), (31, 1), (None, 1)])
def test_a_release_waits_for_vendor_facts_read_in_the_last_30_days(tmp_path, capsys, days, code):
    (tmp_path / "docs").mkdir()
    read = {} if days is None else {"_fetched": str(date.today() - timedelta(days=days))}
    (tmp_path / "docs" / "vendor-facts.json").write_text(
        json.dumps({"_note": "x", "claude-x": {"input": 1, "output": 2, "_source": "https://example.com/prices", **read}}))
    (tmp_path / "CHANGELOG.md").write_text("## 1.0.2 (2026-12-25)\n\nPatch: a repair.\n\n### Fixed\n\n- a repair\n")
    assert rg.main(["--tag", "v1.0.2", "--previous", "1.0.1", "--repo", str(tmp_path)]) == code
    assert ("claude-x" in capsys.readouterr().err) is bool(code)
