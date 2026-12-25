# Releasing

What a Trioditis version number means, and when a new one is made.

## When there is a release

- **Minor or major: when a milestone is finished.** The milestone is named before its work starts ("1.1.0: …"). Nothing ships just because time has passed or a few commits piled up.
- **Patch: only for a bug someone hit in a released version, or a security fix** ([SECURITY.md](SECURITY.md)). A privacy miss counts as a security fix, even when our own tests found it: data that reaches a place the docs promise it won't (the cloud, a log, a file, a third party). Other problems found by our own tests ship with the next milestone.
- **Never for docs alone.** The README on GitHub is always current; the PyPI page catches up at the next release.

Between releases, finished work is on `main` and listed under `## Unreleased` in the [CHANGELOG](CHANGELOG.md).

## Which number

[Semantic Versioning 2.0.0](https://semver.org/spec/v2.0.0.html), read off the changelog's section headings:

| Heading | Grade |
|---|---|
| Breaking (a **stable** item removed, renamed or given a new meaning) | major |
| Added, Changed, Deprecated, Removed | minor |
| Fixed, Security, Dependencies | patch |
| Docs, Known, Upgrading | none: a release with only these isn't made |

The strongest heading sets the grade, and the number must match it exactly. A patch can't add anything; a minor must add or change something. Anything new counts, stable or experimental: a command, flag, config key, environment variable, endpoint, header, log field, database column or supported Python version. The labels are in [docs/compatibility.md](docs/compatibility.md).

## Every release entry

- The heading is `## X.Y.Z (YYYY-MM-DD)`. Its first line states the grade and its cause: `Minor: adds trioditis watch.`
- Sections use only the headings above.
- The tag message is `Trioditis X.Y.Z: <that first line>`.

## Steps (maintainer)

1. `python scripts/release_grade.py --next --contract docs/compatibility.md --contract docs/configuration.md` prints the number `## Unreleased` needs, and why.
2. Set `__version__` in `trioditis/__init__.py` (the only place it is written). Rename `## Unreleased` to `## X.Y.Z (YYYY-MM-DD)` and write the grade line.
3. `python scripts/release_grade.py --tag vX.Y.Z --contract docs/compatibility.md --contract docs/configuration.md` must print `OK`. It refuses while a price in `docs/vendor-facts.json` was read more than 30 days ago: read the page it names again, correct the file and set `_fetched`. `tests/test_vendor_facts.py` then names each price sample in the docs that differs.
4. **Soak, alongside the release.** A release doesn't wait for it. From the tag on, the released version runs in the maintainer's daily use for three days, and a crash, privacy failure or wrong answer found there is a bug someone hit: it gets a patch ([TESTING.md](TESTING.md)). A patch inside those three days doesn't start them over; a new big version with fundamental changes starts a fresh soak for that version. The soak holds nothing: no release, merge or other work waits for it, and it replaces none of the checks above.
5. Push and wait for CI. Then `git tag -a vX.Y.Z -m "Trioditis X.Y.Z: …" && git push origin vX.Y.Z`.
6. `.github/workflows/release.yml` checks the tag against the version, runs the same grade check, builds the sdist and wheel with hash-pinned tools, and installs the wheel in a clean venv (`init`, `check`). Then it publishes to PyPI through trusted publishing (no token exists) and attaches the files to the GitHub release. Its `docker` job builds the image from the tag, runs `scripts/docker_smoke.py` on it and pushes `ghcr.io/alexb-joat/trioditis:X.Y.Z` with the job's own token; the version in `deploy/image/compose.yml` moves with the release commit (`tests/test_workflows.py` fails until it does). Run it by hand for a dry run: it only builds, smoke-tests the image and prints what `--next` says. With `image_of` set to an existing tag it pushes that tag's image, for a release made before the job existed: `gh workflow run release.yml -f image_of=v1.3.0`.

## Releases before this policy

Before 3 December 2026, version numbers followed no written rule. `python scripts/release_grade.py --history --contract docs/compatibility.md --contract docs/configuration.md` grades every past tag. 0.9.1, 0.9.2, 0.9.3 and 1.0.1 each needed a minor, and 0.8.1 changed only docs. Entries before 0.9.0 are sorted by topic and can't be graded.
