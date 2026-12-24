# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A mistake in config.yaml is one line, `config error in <file>: ...`, exit 1, naming the key or the
line: never a Python traceback (step 5 F2, F3, F4)."""
from __future__ import annotations

import copy

import pytest
import yaml

from trioditis.__main__ import main
from trioditis.config import load_config

BASE = {
    "providers": {"local": {"base_url": "http://127.0.0.1:11434/v1", "local": True}},
    "models": {"small": {"provider": "local", "id": "llama3.2:3b"}},
    "routes": {"quick": {"models": ["small"]}},
    "default_route": "quick",
}


def config_error(tmp_path, text: str) -> str:
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        main(["--config", str(path), "check"])
    message = e.value.code
    assert isinstance(message, str), message      # sys.exit(str): exit status 1, the message on stderr
    assert message.startswith(f"config error in {path}: "), message
    assert "Traceback" not in message and "\n" not in message
    return message.removeprefix(f"config error in {path}: ")


def with_(**sections) -> str:
    raw = copy.deepcopy(BASE)
    for key, value in sections.items():
        section, _, sub = key.partition("__")
        if sub:
            raw.setdefault(section, {})[sub] = value
        else:
            raw[section] = value
    return yaml.safe_dump(raw)


@pytest.mark.parametrize("key, value, says", [
    ("limits__max_fallbacks", "three", "limits.max_fallbacks must be a whole number (got 'three')"),
    ("limits__upstream_timeout_s", "3s", "limits.upstream_timeout_s must be a number (got '3s')"),
    ("limits__max_body_bytes", [1], "limits.max_body_bytes must be a whole number (got [1])"),
])
def test_a_wrong_type_names_the_key_and_the_value(tmp_path, key, value, says):
    assert config_error(tmp_path, with_(**{key: value})) == says


def test_a_wrong_model_number_names_the_model(tmp_path):
    raw = copy.deepcopy(BASE)
    raw["models"]["small"]["context_tokens"] = "8k"
    assert config_error(tmp_path, yaml.safe_dump(raw)) == "models.small.context_tokens must be a whole number (got '8k')"


@pytest.mark.parametrize("key, value, says", [
    ("routes__quick", ["small"], "routes.quick must be a mapping"),
    ("models__small", "llama3.2:3b", "models.small must be a mapping"),
    ("providers__local", None, "providers.local must be a mapping"),
    ("limits", ["max_fallbacks: 3"], "limits must be a mapping"),
])
def test_a_section_written_as_something_else_names_it(tmp_path, key, value, says):
    assert config_error(tmp_path, with_(**{key: value})).startswith(says)


@pytest.mark.parametrize("text, line, column", [
    ("routes:\n  quick: {models: [small}\n", 2, 25),               # unclosed [
    ("limits:\n  max_fallbacks: 3\n   upstream_timeout_s: 3\n", 3, 22),  # indented one space too far
])
def test_a_yaml_syntax_error_names_the_line_and_column(tmp_path, text, line, column):
    says = config_error(tmp_path, text)
    assert says.startswith(f"YAML syntax error at line {line}, column {column}: "), says
    assert "<unicode string>" not in says


def test_load_plan_settings_names_the_line_too(tmp_path):
    from trioditis.config import ConfigError, load_plan_settings
    path = tmp_path / "config.yaml"
    path.write_text("plan: [\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="YAML syntax error at line 2"):
        load_plan_settings(path)


@pytest.mark.parametrize("where, section", [
    ("models", "routes.quick"), ("keywords", "routes.quick"), ("patterns", "routes.quick"),
    ("examples", "routes.quick"), ("tool_keywords", "routes.quick"),
    ("capabilities", "models.small"), ("keywords", "privacy"), ("patterns", "privacy"),
])
def test_a_string_where_a_list_belongs_is_an_error_not_split_into_letters(tmp_path, where, section):
    raw = copy.deepcopy(BASE)
    group, _, name = section.partition(".")
    block = raw[group][name] if name else raw.setdefault(group, {})
    block[where] = "small"
    says = config_error(tmp_path, yaml.safe_dump(raw))
    assert says == f"{section}.{where} must be a list: write [small], or each item on its own '- ' line"


def test_embeddings_without_a_model_says_so(tmp_path):
    says = config_error(tmp_path, with_(embeddings={"provider": "local"}))
    assert says.startswith("embeddings.model must be the embedding model's id")


def test_a_shape_not_checked_by_name_is_still_one_line(tmp_path, monkeypatch):
    def unchecked(value, where):
        raise TypeError("a shape no check knows")
    monkeypatch.setattr("trioditis.config._effort_levels", unchecked)
    says = config_error(tmp_path, yaml.safe_dump(BASE))
    assert says.startswith("a value has the wrong type or is missing (TypeError: ")
    assert says.endswith("compare that part with config.example.yaml")


# ---- hunt: values YAML reads as something else (22 Dec) -------------------------------------------------------------

TWICE = """providers: {l: {base_url: 'http://127.0.0.1:11434/v1', local: true}}
models: {m: {provider: l}}
routes:
  quick: {models: [m]}
default_route: quick
"""


@pytest.mark.parametrize("extra, key, line", [
    ("privacy:\n  keywords: [secretco]\nprivacy:\n  enabled: true\n", "privacy", 8),
    ("limits:\n  max_fallbacks: 0\n  max_fallbacks: 3\n", "max_fallbacks", 8),
])
def test_a_key_written_twice_is_an_error_not_a_silent_last_one_wins(tmp_path, extra, key, line):
    message = config_error(tmp_path, TWICE + extra)
    assert message.startswith(f"the key {key!r} is written twice") and f"line {line}" in message


def test_local_only_written_twice_in_a_route_is_an_error(tmp_path):
    text = TWICE.replace("{models: [m]}", "{models: [m], local_only: true, local_only: false}")
    assert "'local_only' is written twice" in config_error(tmp_path, text)


def test_a_merged_key_may_be_overridden(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text(TWICE.replace("  quick: {models: [m]}", "  quick: &q {models: [m], local_only: true}\n"
                                  "  other: &o\n    <<: *q\n    local_only: false\n  third: {<<: *o}"), encoding="utf-8")
    routes = load_config(path).routes
    assert [routes[n].local_only for n in ("quick", "other", "third")] == [True, False, False]


@pytest.mark.parametrize("key, value, says", [
    ("limits__max_fallbacks", 0.9, "limits.max_fallbacks must be a whole number (got 0.9)"),
    ("limits__max_body_bytes", 1.5, "limits.max_body_bytes must be a whole number (got 1.5)"),
    ("logging__path", True, "logging.path must be the path of the log file"),
    ("logging__path", ["a"], "logging.path must be the path of the log file"),
    ("logging__path", 5, "logging.path must be the path of the log file"),
])
def test_a_value_of_another_kind_is_not_bent_into_shape(tmp_path, key, value, says):
    assert says in config_error(tmp_path, with_(**{key: value}))


@pytest.mark.parametrize("off", ["off", "false", "null", "''"])
def test_logging_path_can_be_switched_off(tmp_path, off):
    path = tmp_path / "config.yaml"
    path.write_text(TWICE + f"logging:\n  path: {off}\n", encoding="utf-8")
    assert load_config(path).logging.path is None


@pytest.mark.parametrize("route, says", [
    ("examples: [Fix this: the build fails]", "routes.quick.examples"),   # YAML reads a mapping
    ("examples: [1]", "routes.quick.examples"),
    ("capabilities", "models.m.capabilities"),
])
def test_a_list_of_words_holds_only_words(tmp_path, route, says):
    if route == "capabilities":
        text = TWICE.replace("{provider: l}", "{provider: l, capabilities: [on]}")
    else:
        text = TWICE.replace("  quick: {models: [m]}", f"  quick:\n    models: [m]\n    {route}")
    assert says in config_error(tmp_path, text)


@pytest.mark.parametrize("section, line", [
    ("routes: {quick: {models: [small],\n  examples: [2026-13-45]}}", 4),
    ("routes: {quick: {models: [small]}}\nlimits: {max_fallbacks: 2026-02-30}", 4),
])
def test_an_impossible_date_names_its_line(tmp_path, section, line):
    text = ("providers: {local: {base_url: 'http://127.0.0.1:11434/v1', local: true}}\n"
            f"models: {{small: {{provider: local}}}}\n{section}\ndefault_route: quick\n")
    assert config_error(tmp_path, text) == (f"the value at line {line} looks like a date or a number and is not a "
                                            "possible one: if it is text, put it in quotes")


@pytest.mark.parametrize("sections, where", [({"routes": {"quick": {"models": ["small"], "patterns": ["a{99999999999}"]}}},
                                              "route quick"), ({"privacy__patterns": ["a{99999999999}"]}, "privacy")])
def test_a_pattern_with_too_large_a_count_is_a_bad_regex(tmp_path, sections, where):
    assert config_error(tmp_path, with_(**sections)).startswith(f"{where}: bad regex 'a{{99999999999}}': ")


@pytest.mark.parametrize("section, command", [("plan", ["check"]), ("plan", ["plan", "import", "nothing.json"]),
                                              ("reinforce", ["check"]), ("route_picker", ["check"])])
def test_unknown_keys_that_are_not_text_are_named(tmp_path, section, command):
    path = tmp_path / "config.yaml"
    path.write_text(with_(**{section: {True: "x", 3: "y"}}), encoding="utf-8")
    with pytest.raises(SystemExit) as e:
        main(["--config", str(path), *command])
    assert f"{section}: unknown key(s) 3, True; use" in str(e.value.code)
