"""A mistake in config.yaml is one line, `config error in <file>: ...`, exit 1, naming the key or the
line: never a Python traceback (step 5 F2, F3, F4)."""
from __future__ import annotations

import copy

import pytest
import yaml

from trioditis.__main__ import main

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


def test_a_shape_not_checked_by_name_is_still_one_line(tmp_path):
    raw = copy.deepcopy(BASE)
    raw["routes"]["quick"]["keywords"] = [5]          # a number where a word belongs
    says = config_error(tmp_path, yaml.safe_dump(raw))
    assert says.startswith("a value has the wrong type or is missing (AttributeError: ")
    assert says.endswith("compare that part with config.example.yaml")


@pytest.mark.parametrize("value", ["false", "no", "False", "0", 1, [True]])
@pytest.mark.parametrize("section, key", [("providers.local", "local"), ("providers.local", "stream_usage"),
                                          ("routes.quick", "local_only"), ("privacy", "enabled"),
                                          ("privacy", "builtin_detectors"), ("logging", "log_prompts"),
                                          ("logging", "show_work_in_reply"), ("plan", "claude_code")])
def test_a_switch_that_is_not_true_or_false_is_refused_not_read_as_true(tmp_path, section, key, value):
    """bool("false") is True: a quoted "false" would make a cloud provider local (sensitive prompts sent to it),
    or turn prompt logging on."""
    raw = copy.deepcopy(BASE)
    node = raw
    for part in section.split("."):
        node = node.setdefault(part, {})
    node[key] = value
    says = config_error(tmp_path, yaml.safe_dump(raw))
    assert f"{section}.{key} must be true or false" in says


def test_true_false_and_empty_switches_still_load():
    from trioditis.config import parse_config
    raw = copy.deepcopy(BASE)
    raw["providers"]["local"]["local"] = False
    raw["providers"]["local"]["stream_usage"] = None
    raw["logging"] = {"path": None, "log_prompts": True}
    c = parse_config(raw)
    assert c.providers["local"].local is False and c.providers["local"].stream_usage is True
    assert c.logging.log_prompts is True
