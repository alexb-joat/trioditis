#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Check that a release's version number fits what its changelog says changed.

The rules are in RELEASING.md. In short, the changelog's section headings set the grade:

  Breaking                              -> major   (a stable item removed, renamed or given a new meaning)
  Added, Changed, Deprecated, Removed   -> minor
  Fixed, Security, Dependencies         -> patch
  Docs, Known, Upgrading                -> no grade (a release with only these is refused)

The first line under a release heading states the grade and its cause, for example "Minor: adds `watch`."
The grade must match exactly: a patch that adds something is refused, and so is a minor with nothing new in it.
The one exception is the first 1.0.0, which is a promise and may carry any change.

Before 1.0 the headings set no grade: every release is a patch (0.8.1, 0.8.2, ...), new features included. The middle
number moves only for a milestone named in advance, written on the first line: "Minor (milestone: Approvals): adds
...". A Breaking entry before 1.0 waits for such a milestone, so a patch never breaks anyone's pin (~=0.8.1).

  python scripts/release_grade.py --next                     what number ## Unreleased needs
  python scripts/release_grade.py --tag v1.1.0               check one release (the release workflow runs this)
  python scripts/release_grade.py --tag v1.1.0 --contract docs/compatibility.md
  python scripts/release_grade.py --history                  every past tag: the grade it got and the one it needed

--contract FILE (repeatable) also compares FILE's tables between the previous tag and now. A row is an item in
backticks followed by its label (stable, experimental or internal). A new row needs at least a minor, and a stable
row removed or relabelled needs a major. Internal rows are ignored.

Exit codes: 0 fits, 1 does not fit (the message names the heading that sets the grade), 2 bad input.
Standard library only. Every repo that uses this carries the same file; keep the copies identical.
"""

from __future__ import annotations

import argparse
import itertools
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

GRADES: dict[str, str | None] = {
    "breaking": "major",
    "added": "minor", "changed": "minor", "deprecated": "minor", "removed": "minor",
    "fixed": "patch", "security": "patch", "dependencies": "patch",
    "docs": None, "known": None, "upgrading": None,
}
RANK = {None: 0, "patch": 1, "minor": 2, "major": 3}
HEADINGS_HELP = "Breaking, Added, Changed, Deprecated, Removed, Fixed, Security, Dependencies, Docs, Known, Upgrading"

VERSION_HEADING = re.compile(r"^## +\[?(Unreleased|\d+\.\d+\.\d+)\]?(?=[\s(\-]|$)", re.IGNORECASE)
SUB_HEADING = re.compile(r"^(?:#{3,4} +(?P<h>\S.*?)|\*\*(?P<b>[^*]+?)\*\*:?)\s*$")
GRADE_LINE = re.compile(r"^(Major|Minor|Patch)(?:\s*\(milestone:\s*(?P<ms>[^)]*?)\s*\))?:\s+\S", re.IGNORECASE)
TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)$")

Version = tuple[int, int, int]


def parse_version(text: str) -> Version:
    m = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", text.strip())
    if not m:
        raise ValueError(f"'{text}' is not a version like 1.2.3 or v1.2.3")
    return int(m[1]), int(m[2]), int(m[3])


def show(v: Version) -> str:
    return ".".join(map(str, v))


@dataclass
class Section:
    """One release's part of the changelog."""

    version: str                                   # "1.2.3" or "Unreleased"
    stated: str | None = None                      # grade named on the first line: "major", "minor", "patch"
    milestone: str | None = None                   # "Minor (milestone: <name>): ..." on the first line
    first_line: str = ""
    headings: dict[str, int] = field(default_factory=dict)   # standard heading (lower case) -> lines under it
    unknown: list[str] = field(default_factory=list)          # headings outside the list, as written
    loose: int = 0                                 # list entries outside any standard heading


def parse_changelog(text: str) -> dict[str, Section]:
    """{version: Section} for every '## <version>' heading. Headings are '### Name', '#### Name' or a line that is
    only '**Name**', named exactly as in the list ('Upgrading' may run on: 'Upgrading from 0.x'). A heading counts when lines
    follow it. The grade line is the first line of text before any heading."""
    sections: dict[str, Section] = {}
    current: Section | None = None
    heading: str | None = None
    seen_heading = False
    for raw in text.splitlines():
        line = raw.strip()
        m = VERSION_HEADING.match(raw)
        if m:
            name = m[1] if m[1][0].isdigit() else "Unreleased"
            current = sections.setdefault(name, Section(name))
            heading, seen_heading = None, False
            continue
        if raw.startswith("## "):                  # any other level-2 heading ends the release
            current = None
            continue
        if current is None or not line:
            continue
        s = SUB_HEADING.match(line)
        if s:
            title = (s["h"] or s["b"]).strip().rstrip(":")
            key = title.lower()
            key = "upgrading" if key.startswith("upgrading") else key
            heading, seen_heading = (key if key in GRADES else None), True
            if heading is None:
                current.unknown.append(title)
            continue
        is_entry = line[:2] in ("- ", "* ")
        if not seen_heading and not current.first_line and not is_entry:
            current.first_line = line
            g = GRADE_LINE.match(line)
            current.stated = g[1].lower() if g else None
            current.milestone = (g["ms"] or None) if g else None
        elif heading is not None:
            current.headings[heading] = current.headings.get(heading, 0) + 1
        elif is_entry and not raw.startswith((" ", "\t")):
            current.loose += 1
    return sections


def tables(text: str) -> dict[str, dict[str, str]]:
    """Rows of every table, by the '## ' heading above it: {heading: {item: label}}. A row counts when its first
    cell is one code span (the item) and its second cell starts with the label."""
    out: dict[str, dict[str, str]] = {}
    heading = ""
    for line in text.splitlines():
        if line.startswith("## "):
            heading = line[3:].strip()
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.lstrip().startswith("|") else []
        if len(cells) < 2 or not re.fullmatch(r"`[^`]+`", cells[0]):
            continue
        label = re.sub(r"[*_]", "", cells[1]).split(" ")[0].lower()
        out.setdefault(heading, {})[cells[0].strip("`")] = label
    return out


def contract_changes(old: str, new: str, name: str) -> list[tuple[str, str]]:
    """[(grade, reason)] for the rows of one contract file that changed between two versions of it."""
    def flat(text: str) -> dict[tuple[str, str], str]:
        return {(h, item): label for h, rows in tables(text).items() for item, label in rows.items()}

    before, after = flat(old), flat(new)
    found: list[tuple[str, str]] = []
    for key, label in after.items():
        if key not in before and label != "internal":
            found.append(("minor", f"{name} gained `{key[1]}` ({label})"))
    for key, label in before.items():
        if key not in after and label != "internal":
            grade = "major" if label == "stable" else "minor"
            found.append((grade, f"{name} lost `{key[1]}` ({label})"))
        elif key in after and after[key] != label:
            was, now = label, after[key]
            grade = "major" if was == "stable" else ("minor" if "stable" in (now, was) else None)
            if grade:
                found.append((grade, f"{name} relabelled `{key[1]}` from {was} to {now}"))
    return found


def git(*args: str, repo: Path) -> str | None:
    try:
        done = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True, check=False)  # noqa: S603,S607
    except OSError:
        return None
    return done.stdout if done.returncode == 0 else None


def tagged_versions(repo: Path) -> list[Version]:
    out = git("tag", "--list", "v*", repo=repo) or ""
    return sorted(parse_version(t) for t in out.split() if TAG.match(t))


def bump_kind(prev: Version, new: Version) -> str | None:
    if new == (prev[0] + 1, 0, 0):
        return "major"
    if new == (prev[0], prev[1] + 1, 0):
        return "minor"
    if new == (prev[0], prev[1], prev[2] + 1):
        return "patch"
    return None


def needed(section: Section, contract: list[tuple[str, str]]) -> tuple[str | None, list[str]]:
    """The grade the changes need, and one reason per heading or contract row, strongest first."""
    reasons: list[tuple[str | None, str]] = [(GRADES[h], f"{h.capitalize()} ({n})") for h, n in section.headings.items()]
    reasons += contract
    reasons.sort(key=lambda r: -RANK[r[0]])
    grade = reasons[0][0] if reasons else None
    return grade, [f"{g or 'none'}: {why}" for g, why in reasons]


def pre_1_0(grade: str | None, milestone: str | None) -> str | None:
    """The grade a 0.x -> 0.x release needs: minor for a named milestone, patch for everything else."""
    if grade is None:
        return None
    return "minor" if milestone or grade == "major" else "patch"


BREAKING_WAITS = ("A Breaking entry before 1.0 ships only with a named milestone: write it on the first line "
                  "('Minor (milestone: <name>): ...'), or keep the entry under Unreleased until one is named.")


def judge(section: Section, prev: Version, new: Version, contract: list[tuple[str, str]],
          need_grade_line: bool = True) -> tuple[list[str], str | None, list[str]]:
    """(problems, needed grade, reasons). No problems means the number fits."""
    problems: list[str] = []
    bump = bump_kind(prev, new)
    grade, reasons = needed(section, contract)
    for title in section.unknown:
        problems.append(f"'{title}' is not a standard heading. Use one of: {HEADINGS_HELP}.")
    if section.loose:
        n = f"{section.loose} {'entry sits' if section.loose == 1 else 'entries sit'}"
        problems.append(f"{n} outside a standard heading: put each under one of {HEADINGS_HELP}.")
    if bump is None:
        nexts = ", ".join(show(v) for v in [(prev[0] + 1, 0, 0), (prev[0], prev[1] + 1, 0), (prev[0], prev[1], prev[2] + 1)])
        problems.append(f"{show(new)} does not follow {show(prev)}: the next numbers are {nexts}.")
    if grade is None and not section.loose and not section.unknown:
        problems.append("Nothing to release: no Added, Changed, Fixed or other graded heading has entries "
                        "(Docs and Known alone ship with the next release).")
    promise = prev[0] == 0 and new == (1, 0, 0)
    want = pre_1_0(grade, section.milestone) if prev[0] == 0 and new[0] == 0 else grade
    if want and prev[0] == 0 and new[0] == 0 and grade == "major" and not section.milestone:
        problems.append(BREAKING_WAITS)
    if bump and grade and not promise and bump != want:
        right = {"major": (prev[0] + 1, 0, 0), "minor": (prev[0], prev[1] + 1, 0),
                 "patch": (prev[0], prev[1], prev[2] + 1)}[want]
        if prev[0] == 0 and new[0] == 0:
            why = (f"milestone: {section.milestone}" if section.milestone else
                   "before 1.0 the middle number moves only for a named milestone")
            problems.append(f"The number says {bump}, the release needs {want} ({why}): release it as {show(right)}"
                            + ("." if section.milestone or want == "minor" else
                               ", or name the milestone on the first line ('Minor (milestone: <name>): ...')."))
        else:
            problems.append(f"The number says {bump}, the changes need {want} ({reasons[0]}): release it as "
                            f"{show(right)}, or move entries that don't belong under that heading.")
    if need_grade_line:
        if section.stated is None:
            problems.append(f"The first line under '## {section.version}' must state the grade, "
                            f"for example '{(bump or 'minor').capitalize()}: {'fixes' if bump == 'patch' else 'adds'} ...'.")
        elif bump and section.stated != bump:
            problems.append(f"The first line says {section.stated.capitalize()}, but {show(prev)} -> {show(new)} "
                            f"is a {bump} bump.")
    return problems, want, reasons


def read_contracts(files: list[str], old_ref: str, new_ref: str | None, repo: Path) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for name in files:
        old = git("show", f"{old_ref}:{name}", repo=repo)
        if old is None:
            continue                               # the file did not exist at the previous tag
        if new_ref is None:
            path = repo / name
            new = path.read_text(encoding="utf-8") if path.exists() else ""
        else:
            new = git("show", f"{new_ref}:{name}", repo=repo) or ""
        found += contract_changes(old, new, name)
    return found


def previous_version(new: Version, repo: Path, sections: dict[str, Section]) -> Version | None:
    """The newest tag below `new`; without tags, the next lower version heading in the changelog."""
    tags = [v for v in tagged_versions(repo) if v < new]
    if tags:
        return tags[-1]
    lower = sorted(parse_version(s) for s in sections if s[0].isdigit() and parse_version(s) < new)
    return lower[-1] if lower else None


FACTS = "docs/vendor-facts.json"
FACTS_DAYS = 30


def stale_facts(repo: Path) -> list[str]:
    """The models whose prices in docs/vendor-facts.json were last read at the provider's page over 30 days ago."""
    path = repo / FACTS
    if not path.exists():
        return []
    oldest = str(date.today() - timedelta(days=FACTS_DAYS))
    rows = json.loads(path.read_text(encoding="utf-8"))
    return [f"{model}: read {row.get('_fetched') or 'on no date'}, {row.get('_source')}" for model, row in rows.items()
            if not model.startswith("_") and str(row.get("_fetched") or "") < oldest]


def cmd_tag(args: argparse.Namespace, repo: Path, sections: dict[str, Section]) -> int:
    new = parse_version(args.tag)
    section = sections.get(show(new))
    if section is None:
        print(f"{args.changelog} has no '## {show(new)}' heading. In the release commit, rename '## Unreleased' to "
              f"'## {show(new)} (YYYY-MM-DD)' and state the grade on its first line.", file=sys.stderr)
        return 1
    prev = parse_version(args.previous) if args.previous else previous_version(new, repo, sections)
    if prev is None:
        print(f"OK: {show(new)} is the first release; there is nothing to compare it with.")
        return 0
    contract = read_contracts(args.contract, f"v{show(prev)}", None, repo) if args.contract else []
    problems, want, reasons = judge(section, prev, new, contract)
    if stale := stale_facts(repo):
        print(f"{FACTS} is older than {FACTS_DAYS} days. Read each page again, correct the file and the samples that "
              "tests/test_vendor_facts.py names, and set _fetched:", file=sys.stderr)
        for s in stale:
            print(f"  - {s}", file=sys.stderr)
        return 1
    if problems:
        print(f"{show(new)} (after {show(prev)}) does not fit its changelog:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        print("Rules: RELEASING.md", file=sys.stderr)
        return 1
    kind = "the 1.0 promise" if prev[0] == 0 and new == (1, 0, 0) else f"a {want} release"
    print(f"OK: {show(new)} is {kind} after {show(prev)}. " + "; ".join(reasons))
    return 0


def cmd_next(args: argparse.Namespace, repo: Path, sections: dict[str, Section]) -> int:
    section = sections.get("Unreleased")
    tags = tagged_versions(repo)
    untagged = sorted(v for v in (parse_version(s) for s in sections if s[0].isdigit()) if tags and v > tags[-1])
    for v in untagged:
        print(f"'## {show(v)}' is in {args.changelog} but not tagged yet: check it with --tag v{show(v)}.")
    if section is None:
        if not untagged:
            print(f"{args.changelog} has no '## Unreleased' heading: nothing waits to be released.")
        return 0
    released = [parse_version(s) for s in sections if s[0].isdigit()] + tags
    prev = parse_version(args.previous) if args.previous else (max(released) if released else None)
    if prev is None:
        print("No earlier release: the first one can be any number (0.1.0 is usual).")
        return 0
    contract = read_contracts(args.contract, f"v{show(prev)}", None, repo) if args.contract else []
    grade, reasons = needed(section, contract)
    if section.unknown or section.loose:
        what = [f"headings outside the list ({', '.join(section.unknown)})"] if section.unknown else []
        what += [f"{section.loose} {'entry' if section.loose == 1 else 'entries'} under no heading"] if section.loose else []
        print(f"Unreleased has {' and '.join(what)}. Use one of: {HEADINGS_HELP}; then run --next again.")
        return 1
    if grade is None:
        print(f"Unreleased has nothing that needs a release (after {show(prev)}): only Docs or Known entries.")
        return 0
    pre = prev[0] == 0
    want = pre_1_0(grade, section.milestone) if pre else grade
    nxt = {"major": (prev[0] + 1, 0, 0), "minor": (prev[0], prev[1] + 1, 0), "patch": (prev[0], prev[1], prev[2] + 1)}[want]
    if pre and grade == "major" and not section.milestone:
        print(f"Unreleased has a Breaking entry (after {show(prev)}). " + BREAKING_WAITS)
        return 1
    print(f"Unreleased needs a {want} release: {show(nxt)} (after {show(prev)}). " + "; ".join(reasons))
    if pre and section.milestone:
        print(f"Its first line, when released: 'Minor (milestone: {section.milestone}): ...'")
    else:
        print(f"Its first line, when released: '{want.capitalize()}: ...'")
    if pre and not section.milestone:
        print(f"Before 1.0 the middle number ({show((prev[0], prev[1] + 1, 0))}) is only for a milestone named in "
              "advance: then the first line is 'Minor (milestone: <name>): ...'.")
    return 0


def cmd_history(args: argparse.Namespace, repo: Path, sections_now: dict[str, Section]) -> int:
    tags = tagged_versions(repo)
    if not tags:
        print("No v1.2.3 tags in this repo.")
        return 0
    rows = [("tag", "after", "got", "needs", "verdict", "why")]
    for prev, new in itertools.pairwise(tags):
        text = git("show", f"v{show(new)}:{args.changelog}", repo=repo)
        sections = parse_changelog(text) if text else sections_now
        section = sections.get(show(new))
        bump = bump_kind(prev, new) or "skip"
        if section is None:
            rows.append((f"v{show(new)}", show(prev), bump, "?", "no changelog entry", ""))
            continue
        contract = read_contracts(args.contract, f"v{show(prev)}", f"v{show(new)}", repo) if args.contract else []
        _, want, reasons = judge(section, prev, new, contract, need_grade_line=False)
        if section.unknown:
            verdict, want_s = "unreadable: topic headings", "?"
            reasons = [", ".join(section.unknown)]
        elif section.loose or (not section.headings and not contract):
            verdict, want_s = "unreadable: no headings", "?"
        elif prev[0] == 0 and new == (1, 0, 0):
            verdict, want_s = "ok (1.0 promise)", want or "none"
        else:
            want_s = want or "none"
            if want is None:
                verdict = "docs only"
            elif bump == want:
                verdict = "ok"
            elif RANK[want] > RANK.get(bump, 0):
                verdict = f"needs {want}"
            else:
                verdict = f"over: needs {want}"
        rows.append((f"v{show(new)}", show(prev), bump, want_s, verdict, "; ".join(reasons[:3])))
    widths = [max(len(r[i]) for r in rows) for i in range(5)]
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r[:5], widths, strict=True)) + "  " + r[5])
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Check a release's version number against its changelog (RELEASING.md).")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--tag", help="the version being released, e.g. v1.1.0")
    mode.add_argument("--next", action="store_true", help="print the number ## Unreleased needs")
    mode.add_argument("--history", action="store_true", help="grade every past tag")
    p.add_argument("--changelog", default="CHANGELOG.md", help="default: CHANGELOG.md")
    p.add_argument("--contract", action="append", default=[], metavar="FILE",
                   help="a file of labelled tables to compare with the previous tag (repeatable)")
    p.add_argument("--previous", help="the version to compare with (default: the newest lower tag)")
    p.add_argument("--repo", default=".", help="the repository folder (default: the current one)")
    args = p.parse_args(argv)

    repo = Path(args.repo)
    path = repo / args.changelog
    if not path.exists():
        print(f"{path} not found. Run from the repository folder or pass --repo.", file=sys.stderr)
        return 2
    try:
        sections = parse_changelog(path.read_text(encoding="utf-8"))
        if args.tag:
            return cmd_tag(args, repo, sections)
        if args.next:
            return cmd_next(args, repo, sections)
        return cmd_history(args, repo, sections)
    except ValueError as e:
        print(e, file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
