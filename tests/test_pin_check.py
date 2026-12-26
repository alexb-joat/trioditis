# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""scripts/pin_check.py notices an unpinned action or image, two digests for one tag, and a tag that moved on."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import pin_check  # noqa: E402

OLD, NEW = "sha256:" + "a" * 64, "sha256:" + "b" * 64
SHA = "0" * 40


@pytest.fixture
def repo(tmp_path):
    def write(path: str, text: str):
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return tmp_path

    write("Dockerfile", f"FROM python:3.15-slim@{OLD} AS build\nFROM build\n")
    write(".github/workflows/ci.yml", f"      - uses: actions/checkout@{SHA} # v5\n      - uses: ./local\n"
                                      f"        image: postgres:17-alpine@{OLD}\n")
    write("deploy/postgres/compose.yml", f"    image: postgres:17-alpine@{OLD}\n")
    write("deploy/image/compose.yml", "    image: ghcr.io/alexb-joat/trioditis:1.4.0\n")
    write("scripts/smoke.py", f'K3S = "rancher/k3s:v1@{OLD}"\n')
    return write


def test_the_repository_passes():
    assert pin_check.problems(ROOT) == []
    found = {ref.split("@")[0] for _, ref in pin_check.images(ROOT)}
    for name in ("python:3.15-slim", "postgres:17-alpine", "ollama/ollama:", "rancher/k3s:"):
        assert any(image.startswith(name) for image in found), f"{name} is not looked at"


def test_a_pinned_repository_has_no_problems(repo):
    assert pin_check.problems(repo("README.md", "")) == []


@pytest.mark.parametrize("path, text, says", [
    (".github/workflows/x.yml", "      - uses: actions/checkout@v5\n", "action not pinned"),
    ("Dockerfile", "FROM python:3.15-slim\n", "image not pinned"),
    ("Dockerfile", "FROM --platform=linux/amd64 alpine:3\n", "image not pinned"),
    ("deploy/kubernetes/x.yaml", "          image: postgres:17-alpine\n", "image not pinned"),
    ("deploy/kubernetes/x.yaml", f"          image: postgres:17-alpine@{NEW}\n", "two digests"),
    # A script's image with no digest, or one that is cut short or in capitals.
    ("scripts/x.py", 'IMAGE = "rancher/k3s:v1"\n', "image not pinned"),
    ("scripts/x.py", f'IMAGE = "rancher/k3s:v1@{OLD[:-1]}"\n', "image not pinned"),
    ("scripts/x.py", f'IMAGE = "rancher/k3s:v1@sha256:{"A" * 64}"\n', "image not pinned"),
    ("scripts/x.py", f'IMAGE = "postgres:17-alpine@{NEW}"\n', "two digests"),
    ("scripts/x.py", f'IMAGE = "ollama/ollama:latest@{OLD[:-1]}"\n', "image not pinned"),
    # The other spellings GitHub, Compose, Kubernetes and Docker accept.
    (".github/workflows/x.yaml", "      - uses: actions/checkout@v5\n", "action not pinned"),
    (".github/workflows/x.yaml", "        image: postgres:17\n", "image not pinned"),
    ("compose.yaml", "    image: postgres:17\n", "image not pinned"),
    ("deploy/kubernetes/x.yaml", "        - {name: pg, image: postgres:17}\n", "image not pinned"),
    (".github/workflows/x.yml", "      - {uses: actions/checkout@v5}\n", "action not pinned"),
    ("Dockerfile", "  FROM alpine\n", "image not pinned"),
])
def test_each_rule_can_fail(repo, path, text, says):
    found = pin_check.problems(repo(path, text))
    assert found and all(says in problem for problem in found), found


def test_a_tag_that_moved_on_is_reported_with_every_file_that_holds_it(repo):
    root = repo("README.md", "")
    now = {"postgres:17-alpine": NEW, "python:3.15-slim": OLD, "rancher/k3s:v1": OLD}
    found = pin_check.moved(root, now.__getitem__)
    assert len(found) == 2
    assert all("postgres:17-alpine" in line and NEW in line for line in found)
    assert any(line.startswith("deploy/postgres/compose.yml:") for line in found)


def test_an_image_from_another_registry_is_not_asked_for(repo):
    root = repo("deploy/x.yml", f"    image: quay.io/a/b:1@{OLD}\n")
    asked = []
    pin_check.moved(root, lambda name: asked.append(name) or OLD)
    assert asked and not any(name.startswith(("quay.io", "ghcr.io")) for name in asked)


def test_a_docker_hub_image_named_with_its_registry_is_asked_for(repo):
    root = repo("deploy/x.yml", f"    image: docker.io/library/nginx:1@{OLD}\n")
    now = {"postgres:17-alpine": OLD, "python:3.15-slim": OLD, "rancher/k3s:v1": OLD, "library/nginx:1": NEW}
    found = pin_check.moved(root, now.__getitem__)
    assert len(found) == 1 and "nginx" in found[0] and NEW in found[0], found
