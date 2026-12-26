#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Are the actions and container images pinned, and is each pin still what its tag means?

Without arguments it reads only this repository: every action is pinned to a commit, every image to a digest, and one
tag has one digest everywhere. `--online` also asks Docker Hub what each tag means now and lists the pins that
differ. That finds a rebuilt tag (17-alpine, 3.15-slim), not a newer tag (ollama:0.40.0 to a later version).
It downloads no image and needs no login.
"""

from __future__ import annotations

import json
import re
import sys
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
OWN_IMAGE = "ghcr.io/alexb-joat/trioditis:"  # built by release.yml and named by its version
KEY = r"(?:^\s*(?:-\s+)?|[{,]\s*)"  # at the start of a line, or inside a flow mapping: {name: pg, image: postgres:17}
USES = re.compile(KEY + r"uses:\s*([^\s#,}]+)", re.M)
IMAGE = re.compile(KEY + r"image:\s*[\"']?([^\s\"'#,}]+)", re.M)
FROM = re.compile(r"^\s*FROM\s+(?:--\S+\s+)*(\S+)(?:\s+AS\s+(\S+))?", re.M | re.I)
# In a script, a quoted string is an image when it has a digest, good or bad, or looks like owner/name:1.2 (so that one
# with no digest is seen). A name with no slash and no digest, such as "alpine:3", is not.
IN_SCRIPT = re.compile(r"[\"']([a-z0-9./_-]+:[A-Za-z0-9._-]+@sha256:[^\"'\s]*"
                       r"|(?:[a-z0-9.-]+/)+[a-z0-9._-]+:v?[0-9][A-Za-z0-9._-]*)[\"']")
WORKFLOWS = (".github/workflows/*.yml", ".github/workflows/*.yaml")


def files(root: Path, *patterns: str) -> list[tuple[str, str]]:
    paths = sorted({path for pattern in patterns for path in root.glob(pattern)})
    return [(path.relative_to(root).as_posix(), path.read_text(encoding="utf-8")) for path in paths]


def images(root: Path) -> list[tuple[str, str]]:
    """(place, image reference) for every image this repository builds from or runs."""
    found = []

    def add(name: str, text: str, match: re.Match) -> None:
        found.append((f"{name}:{text.count(chr(10), 0, match.start(1)) + 1}", match[1]))

    for name, text in files(root, "Dockerfile"):
        stages = {"scratch"}
        for match in FROM.finditer(text):
            if match[1] not in stages:
                add(name, text, match)
            stages.add(match[2])
    for name, text in files(root, "*compose*.yml", "*compose*.yaml", *WORKFLOWS, "deploy/**/*.yml", "deploy/**/*.yaml"):
        for match in IMAGE.finditer(text):
            add(name, text, match)
    for name, text in files(root, "scripts/*.py"):
        for match in IN_SCRIPT.finditer(text):
            add(name, text, match)
    return [(place, ref) for place, ref in found if not ref.startswith(OWN_IMAGE)]


def problems(root: Path) -> list[str]:
    out = []
    for name, text in files(root, *WORKFLOWS):
        for ref in USES.findall(text):
            if not ref.startswith("./") and not re.search(r"@([0-9a-f]{40}|sha256:[0-9a-f]{64})$", ref):
                out.append(f"{name}: action not pinned to a commit: {ref}")
    digests: dict[str, dict[str, str]] = {}
    for place, ref in images(root):
        tag, _, digest = ref.partition("@")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            out.append(f"{place}: image not pinned to a digest: {ref}")
            continue
        digests.setdefault(tag, {}).setdefault(digest, place)
    for tag, seen in digests.items():
        if len(seen) > 1:
            out.append(f"{tag} has two digests: " + ", ".join(f"{d[:19]} at {p}" for d, p in seen.items()))
    return out


def on_docker_hub(tag: str) -> bool:
    first = tag.split("/")[0]
    return "/" not in tag or not ("." in first or ":" in first)


def moved(root: Path, current) -> list[str]:
    """The Docker Hub pins that differ from current(tag), the digest the tag means now."""
    out, asked = [], {}
    for place, ref in images(root):
        tag, _, digest = ref.partition("@")
        if not digest or not on_docker_hub(tag.removeprefix("docker.io/")):
            continue
        name = tag.removeprefix("docker.io/")
        if name not in asked:
            asked[name] = current(name)
        if asked[name] != digest:
            out.append(f"{place}: {tag} is pinned to {digest}, the tag now means {asked[name]}")
    return out


def docker_hub_digest(tag: str) -> str:
    repo, _, version = tag.rpartition(":")
    repo = repo if "/" in repo else "library/" + repo
    url = f"https://auth.docker.io/token?service=registry.docker.io&scope=repository:{repo}:pull"
    with urllib.request.urlopen(url, timeout=30) as response:
        token = json.load(response)["token"]
    kinds = ("oci.image.index.v1+json", "docker.distribution.manifest.list.v2+json")
    request = urllib.request.Request(f"https://registry-1.docker.io/v2/{repo}/manifests/{version}", method="HEAD",
                                     headers={"Accept": ", ".join("application/vnd." + kind for kind in kinds)})
    request.add_unredirected_header("Authorization", "Bearer " + token)
    with urllib.request.urlopen(request, timeout=30) as response:
        return response.headers["Docker-Content-Digest"]


def main(argv: list[str]) -> int:
    if argv not in ([], ["--online"]):
        print("usage: pin_check.py [--online]", file=sys.stderr)
        return 2
    found = problems(ROOT)
    if argv:
        found += moved(ROOT, docker_hub_digest)
    refs = len(images(ROOT))
    print("\n".join(found) or f"{refs} image references and every action: pinned" +
          (", and no Docker Hub tag has moved" if argv else ""))
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
