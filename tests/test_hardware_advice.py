# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Advice for small computers, bigger builds of a model and two local servers."""
import pytest

from tests.test_hardware import inst, ram_box
from tests.test_trioditis import cfg
from trioditis.hardware import build_report, format_report, suggest


def _local(tag):
    return cfg(models={"big": {"provider": "cloud", "id": "big-1"}, "loc": {"provider": "local", "id": tag}},
               routes={"code": {"description": "code", "models": ["big", "loc"]}}, default_route="code")


@pytest.mark.parametrize("tag, fits", [
    ("qwen2.5-coder:7b", True), ("qwen2.5-coder:7b-instruct-q4_K_M", True),
    ("qwen2.5-coder:7b-instruct-fp16", False), ("llama3.1:13b-instruct-q8_0", False),
    ("foo-13b@q8_0", False), ("foo-13b.Q8_0.gguf", False), ("foo-7b@f16", False), ("Foo-13B-Instruct-8bit", False),
    ("foo-13b@q4_k_m", True), ("foo-13b-4bit", True)])
def test_a_size_guessed_from_a_tag_counts_its_quantization(tag, fits):
    # 16 GB of RAM leaves 11.2 GB. A 7b model at 16 bits is about 14 GB, not the 4.3 GB of its 4-bit build.
    row = build_report(_local(tag), ram_box(16), [])["configured_local"][0]
    assert row["fits"] is fits, row


def test_a_computer_too_small_for_any_model_is_not_told_that_every_route_has_one():
    c = cfg(models={"big": {"provider": "cloud", "id": "big-1"}}, routes={"general": {"description": "x", "models": ["big"]}},
            default_route="general")
    text = format_report(build_report(c, ram_box(4), []))
    assert "already starts with a local model" not in text and "no local model" in text
    ready = cfg(models={"loc": {"provider": "local", "id": "llama3.2:3b"}}, routes={"general": {"description": "x", "models": ["loc"]}},
                default_route="general")
    assert "every route already starts with a local model that fits" in format_report(
        build_report(ready, ram_box(16), [inst("llama3.2:3b", 2.0)]))


def test_the_yaml_for_an_installed_model_names_the_server_that_has_it():
    c = cfg(providers={"ollama": {"base_url": "http://localhost:11434/v1", "local": True},
                       "studio": {"base_url": "http://localhost:1234/v1", "local": True},
                       "cloud": {"base_url": "https://api.example.com/v1", "api_key_env": "TEST_KEY"}},
            models={"big": {"provider": "cloud", "id": "big-1"}}, routes={"code": {"description": "code", "models": ["big"]}},
            default_route="code")
    s = suggest(c, ram_box(16), [inst("my-coder", 4.0, "studio")])[0]
    assert s.model_tag == "my-coder" and "provider: studio" in s.yaml


@pytest.mark.parametrize("inside", [True, False])
def test_a_container_is_told_that_its_memory_limit_is_not_counted(monkeypatch, inside):
    from trioditis import hardware, localcheck
    monkeypatch.setattr(localcheck, "in_container", lambda: inside)
    monkeypatch.setattr(hardware.platform, "system", lambda: "Linux")
    monkeypatch.setattr(hardware, "_linux_mem", lambda: (64 * hardware.GB, 60 * hardware.GB))
    assert any("memory limit" in n for n in hardware.detect().notes) is inside
