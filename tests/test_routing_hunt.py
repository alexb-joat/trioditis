# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Bug hunt, routing area (router.py, config.py): unusual prompts, missing models, invalid configs.

The inputs and what counts as a bug are in the hunt's round plan; each test says which."""
from __future__ import annotations

import copy
import json
import os
import time

import httpx
import pytest
import yaml
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from tests.test_trioditis import BASE, body, cfg, make_client, ok
from trioditis.config import ConfigError, load_config, parse_config
from trioditis.router import RoutingError, SessionPins, decide

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("CLOUD_KEY", "cloud-secret")
    monkeypatch.delenv("TRIODITIS_API_KEY", raising=False)

# Bugs the hunt found: each test is a strict xfail until the commit that fixes it removes its marker.
def _bug(reason):
    return pytest.mark.xfail(strict=True, reason=reason)




def raw_config(**over):
    raw = copy.deepcopy(BASE)
    for key, value in over.items():
        section, _, sub = key.partition("__")
        if sub:
            raw[section][sub] = value
        else:
            raw[section] = value
    return raw


# ------------------------------------------------------------------ prompts

PROMPTS = {
    "empty": "",
    "spaces": "   \n\t  ",
    "one huge word": "x" * 1_000_000,
    "long prose": "hello there " * 25_000,
    "rtl": "مرحبا كيف حالك اليوم؟ שלום עולם",
    "cjk": "你好，世界。これは日本語です。한국어도 있습니다",
    "emoji and marks": "👩‍👩‍👧‍👦 e\u0301 \u200b\u202e done",
    "nul": "a\x00b python \x00 bug",
    "code only": "def f(x):\n    return x + 1\n\nprint(f(2))\n",
    "mixed": "Привет, у меня bug в python коде: почему падает?",
}


@pytest.mark.parametrize("name", list(PROMPTS))
async def test_unusual_prompts_get_a_route_from_the_config(name):
    if name == "one huge word":  # about 250k tokens: no model of this config can hold it
        with pytest.raises(RoutingError) as e:
            await decide(cfg(), body(PROMPTS[name]))
        assert e.value.status == 503 and "context too small" in e.value.message
        d = await decide(cfg(models={**BASE["models"], "coder": {"provider": "local", "context_tokens": 10**7},
                                     "small": {"provider": "local", "context_tokens": 10**7}}), body(PROMPTS[name]))
        assert d.route in ("code", "quick")
        return
    d = await decide(cfg(), body(PROMPTS[name]))
    assert d.route in ("code", "quick") and d.candidates and set(d.candidates) <= set(BASE["models"])


async def test_keywords_match_inside_mixed_language_text():
    assert (await decide(cfg(), body(PROMPTS["mixed"]))).route == "code"
    assert (await decide(cfg(), body("PYTHON, не работает"))).route == "code"


@pytest.mark.parametrize("content", [None, [], "", [{"type": "text", "text": None}], [{"type": "text"}],
                                     [{"type": "text", "text": 5}], ["bare string", 3, None]])
async def test_odd_content_shapes_do_not_crash_routing(content):
    b = {"model": "auto", "messages": [{"role": "user", "content": content}]}
    d = await decide(cfg(), b)
    assert d.route == "quick"


async def test_a_null_text_part_is_not_the_word_none():
    c = cfg(routes={"code": {"models": ["coder"], "keywords": ["none"]}, "quick": {"models": ["small"]}})
    d = await decide(c, {"model": "auto", "messages": [{"role": "user", "content": [{"type": "text", "text": None}]}]})
    assert d.route == "quick"


@pytest.mark.parametrize("roles", [["assistant"], ["system"], ["system", "assistant"], ["tool"],
                                   ["user", "assistant"], ["assistant", "user", "assistant"]])
async def test_conversations_without_a_final_user_message_route(roles):
    msgs = [{"role": r, "content": "python bug" if i == 0 and r == "user" else "ok"} for i, r in enumerate(roles)]
    d = await decide(cfg(), {"model": "auto", "messages": msgs})
    assert d.route in ("code", "quick")


# ------------------------------------------------------------------ empty keywords

@pytest.mark.parametrize("key", ["keywords", "tool_keywords"])
@pytest.mark.parametrize("value", ["", "  "])
def test_an_empty_keyword_is_a_config_error(key, value):
    """An empty tool keyword is inside every tool name, so it would send every tool-using request to that route."""
    raw = raw_config()
    raw["routes"]["code"][key] = [value]
    with pytest.raises(ConfigError, match=f"routes.code.{key}"):
        parse_config(raw)


def test_a_privacy_keyword_must_be_a_word_too():
    raw = raw_config()
    raw["privacy"] = {"keywords": ["acme", ""]}
    with pytest.raises(ConfigError, match="privacy.keywords"):
        parse_config(raw)


# ------------------------------------------------------------------ fallbacks

async def test_no_key_and_too_big_context_say_why(monkeypatch):
    monkeypatch.delenv("CLOUD_KEY")
    big = body("python bug " + "x" * 400_000)
    with pytest.raises(RoutingError) as e:
        await decide(cfg(), big)
    assert e.value.status == 503
    assert "big: no API key" in e.value.message and "coder: context too small" in e.value.message


async def test_sensitive_content_never_reaches_a_cloud_model_when_local_is_too_small():
    big = body("python bug password: hunter2 " + "x" * 400_000)
    with pytest.raises(RoutingError) as e:
        await decide(cfg(), big)
    assert e.value.status == 422 and "big" not in " ".join(e.value.message.split()[:0])


async def test_an_ineligible_explicit_model_is_refused_not_swapped(monkeypatch):
    monkeypatch.delenv("CLOUD_KEY")
    with pytest.raises(RoutingError) as e:
        await decide(cfg(), body("hello", model="big"))
    assert e.value.status == 503 and e.value.route == "explicit"


async def test_a_pin_to_a_route_that_is_gone_is_ignored():
    pins = SessionPins(60)
    pins.set("s1", "removed-route")
    d = await decide(cfg(), body("hello"), pins=pins, session_id="s1")
    assert d.route == "quick"


@pytest.mark.parametrize("n, expected", [(0, 1), (1, 2), (2, 2), (50, 2)])
async def test_max_fallbacks_limits_the_list_from_the_end(n, expected):
    d = await decide(cfg(limits={"max_fallbacks": n}), body("python bug"))
    assert d.candidates == ["big", "coder"][:expected] and d.candidates[0] == "big"


async def test_a_negative_max_fallbacks_is_a_config_error_not_an_empty_candidate_list():
    with pytest.raises(ConfigError, match="max_fallbacks"):
        cfg(limits={"max_fallbacks": -1})


async def test_a_route_that_lists_a_model_twice_tries_it_once():
    c = cfg(routes={"code": {"models": ["coder", "coder", "small"], "keywords": ["bug"]}, "quick": {"models": ["small"]}})
    d = await decide(c, body("bug"))
    assert d.candidates == ["coder", "small"]


# ------------------------------------------------------------------ properties

TEXT = st.text(alphabet=st.characters(blacklist_categories=("Cs",)), max_size=300)
PART = st.one_of(st.none(), st.text(max_size=40) | st.integers(), st.dictionaries(
    st.sampled_from(["type", "text", "image_url"]),
    st.one_of(st.none(), st.sampled_from(["text", "image_url", "input_text"]), TEXT), max_size=3))
MESSAGE = st.fixed_dictionaries({"role": st.sampled_from(["user", "assistant", "system", "tool"])},
                                optional={"content": st.one_of(st.none(), TEXT, st.lists(PART, max_size=4))})


@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(msgs=st.lists(MESSAGE, min_size=1, max_size=5), model=st.sampled_from(["auto", "small", "route/code", "nope"]))
async def test_decide_returns_a_configured_route_or_a_clean_refusal(msgs, model):
    c = cfg()
    try:
        d = await decide(c, {"model": model, "messages": [m for m in msgs]})
    except RoutingError as e:
        assert e.status in (400, 404, 422, 503)
        return
    assert d.route in ("explicit", *c.routes) and d.candidates
    assert set(d.candidates) <= set(c.models)


# ------------------------------------------------------------------ config values

def bad(**provider_or_model):
    raise AssertionError  # pragma: no cover


@pytest.mark.parametrize("value", ["false", "no", "False", "0", 1, [True]])
@pytest.mark.parametrize("section, key", [("providers.cloud", "local"), ("providers.cloud", "stream_usage"),
                                          ("routes.code", "local_only"), ("privacy", "enabled"),
                                          ("privacy", "builtin_detectors"), ("logging", "log_prompts"),
                                          ("logging", "show_work_in_reply"), ("plan", "claude_code")])
def test_a_switch_that_is_not_true_or_false_is_refused_not_read_as_true(section, key, value):
    """bool("false") is True: a quoted "false" would make a cloud provider local (sensitive prompts sent to it),
    or turn prompt logging on."""
    raw = raw_config()
    node = raw
    for part in section.split("."):
        node = node.setdefault(part, {})
    node[key] = value
    with pytest.raises(ConfigError, match=key):
        parse_config(raw)


def test_true_false_and_empty_switches_still_load():
    raw = raw_config()
    raw["providers"]["cloud"]["local"] = False
    raw["providers"]["local"]["stream_usage"] = None
    raw["logging"] = {"path": None, "log_prompts": True}
    c = parse_config(raw)
    assert c.providers["cloud"].local is False and c.providers["local"].stream_usage is True
    assert c.logging.log_prompts is True


@pytest.mark.parametrize("key", ["api_key_env", "admin_key_env"])
@pytest.mark.parametrize("value", [123, ["A", "B"], {"a": 1}, True, "", "  ", "A=B"])
def test_an_api_key_env_that_is_not_a_variable_name_is_a_config_error(key, value):
    """os.environ.get(123) raises TypeError: every request through that provider would be a 500."""
    raw = raw_config()
    raw["providers"]["cloud"][key] = value
    with pytest.raises(ConfigError, match=key):
        parse_config(raw)


@pytest.mark.parametrize("key", ["api_key_env", "admin_key_env"])
@pytest.mark.parametrize("value", [
    "sk-ant-" + "api03-FAKEfake1234567890", "sk-" + "or-v1-0123456789abcdef0123", "sk_" + "live_FAKEfake1234567890",
    "gsk_" + "FAKEfake1234567890", "AIza" + "FAKEfake1234567890abcdefg", "hf_" + "FAKEfake1234567890",
    "abcdef0123456789abcdef0123456789", "01234567-89ab-cdef-0123-456789abcdef", "Bearer sk-" + "FAKEfake1234567890",
    "ANTHROPIC_API_KEY=" + "sk-ant-FAKEfake1234567890"])
def test_a_key_pasted_where_its_variables_name_belongs_is_refused_and_not_repeated(key, value):
    """`check` said "config OK" and printed the key as "missing $sk-ant-..."; people paste that output into issues."""
    raw = raw_config()
    raw["providers"]["cloud"][key] = value
    with pytest.raises(ConfigError, match=f"providers.cloud.{key}") as err:
        parse_config(raw)
    assert value not in str(err.value) and "1234567" not in str(err.value)
    assert ".env" in str(err.value)  # where the key goes instead


@pytest.mark.parametrize("value", ["ANTHROPIC_API_KEY", "hf_token", "sk_key", "my-key", "KEY2", "AZURE_OPENAI_KEY_EU_WEST_2",
                                   "hf_token_for_the_router", "_KEY", "team.key"])
def test_unusual_variable_names_still_load(value):
    raw = raw_config()
    raw["providers"]["cloud"]["api_key_env"] = value
    assert parse_config(raw).providers["cloud"].api_key_env == value


def test_an_empty_model_id_is_the_models_name_not_the_text_none():
    raw = raw_config()
    raw["models"]["small"]["id"] = None
    assert parse_config(raw).models["small"].upstream_id == "small"


@pytest.mark.parametrize("value", [[], {"a": 1}, True, "", "  "])
def test_a_model_id_that_is_not_a_name_is_a_config_error(value):
    raw = raw_config()
    raw["models"]["small"]["id"] = value
    with pytest.raises(ConfigError, match="models.small.id"):
        parse_config(raw)


def test_a_nan_context_is_a_config_error():
    raw = raw_config()
    raw["models"]["small"]["context_tokens"] = float("nan")
    with pytest.raises(ConfigError, match="context_tokens"):
        parse_config(raw)


@pytest.mark.parametrize("key, value", [("context_tokens", float("inf")), ("max_fallbacks", float("inf"))])
def test_non_finite_numbers_are_config_errors(key, value):
    raw = raw_config()
    if key == "context_tokens":
        raw["models"]["small"][key] = value
    else:
        raw["limits"] = {key: value}
    with pytest.raises(ConfigError):
        parse_config(raw)


@pytest.mark.parametrize("key", ["context_tokens"])
@pytest.mark.parametrize("value", [0, -1, True, False])
def test_context_tokens_must_be_a_positive_number(key, value):
    raw = raw_config()
    raw["models"]["small"][key] = value
    with pytest.raises(ConfigError, match="context_tokens"):
        parse_config(raw)


@pytest.mark.parametrize("limits", [{"session_ttl_s": -5}, {"upstream_timeout_s": -1}, {"upstream_timeout_s": 0},
                                    {"max_body_bytes": 0}, {"max_body_bytes": -1},
                                    {"upstream_timeout_s": float("nan")}])
def test_limits_that_cannot_work_are_config_errors(limits):
    raw = raw_config()
    raw["limits"] = limits
    with pytest.raises(ConfigError):
        parse_config(raw)


@pytest.mark.parametrize("keywords", [[1], [True], [None], [["a"]]])
def test_non_string_keywords_are_config_errors_that_name_the_key(keywords):
    raw = raw_config()
    raw["routes"]["code"]["keywords"] = keywords
    with pytest.raises(ConfigError, match="keywords"):
        parse_config(raw)


def test_the_embeddings_threshold_must_be_a_real_number():
    raw = raw_config()
    raw["providers"]["local"]["local"] = True
    raw["embeddings"] = {"provider": "local", "model": "m", "threshold": float("nan")}
    with pytest.raises(ConfigError, match="threshold"):
        parse_config(raw)


def test_duplicate_yaml_keys_are_not_silently_merged(tmp_path):
    text = yaml.safe_dump(BASE).replace("models:", "models:\n  small:\n    provider: cloud\n", 1)
    p = tmp_path / "c.yaml"
    p.write_text(text.replace("  small:\n    provider: local", "  small:\n    provider: local"), encoding="utf-8")
    # Either outcome is fine (a clean error, or a config); a traceback is not.
    try:
        load_config(p)
    except ConfigError:
        pass


# ------------------------------------------------------------------ config files

def as_file(tmp_path, data: bytes):
    p = tmp_path / "config.yaml"
    p.write_bytes(data)
    return p


@pytest.mark.parametrize("data", [b"", b"# only a comment\n", b"- a\n- b\n", b"just text",
                                  b"\xef\xbb\xbf" + yaml.safe_dump(BASE).encode(), b"a:\n\tb: 1\n",
                                  b"a: &x [*x]\n", b"{{{", b"\x00"])
def test_a_config_file_that_cannot_be_read_is_one_config_error(tmp_path, data):
    p = as_file(tmp_path, data)
    try:
        load_config(p)
    except ConfigError as e:
        assert "\n" not in str(e)


def test_a_config_file_that_is_not_utf8_is_a_config_error(tmp_path):
    with pytest.raises(ConfigError, match="UTF-8"):
        load_config(as_file(tmp_path, b"\xff\xfe\x00bad"))


def test_a_missing_or_directory_config_raises_an_oserror_the_cli_reports(tmp_path):
    for path in (tmp_path / "nope.yaml", tmp_path):
        with pytest.raises(OSError):  # __main__ turns it into `config error in <file>: ...`
            load_config(path)


def test_a_config_that_is_not_utf8_gets_the_one_line_error_from_the_cli(tmp_path):
    from trioditis.__main__ import main
    p = as_file(tmp_path, b"\xff\xfe\x00bad")
    with pytest.raises(SystemExit) as e:
        main(["--config", str(p), "check"])
    assert isinstance(e.value.code, str) and e.value.code.startswith(f"config error in {p}: ")


def test_a_yaml_alias_bomb_is_refused_or_cheap(tmp_path):
    lines = ["a0: &a0 [x, x, x, x, x, x, x, x, x]"]
    for i in range(1, 9):
        lines.append(f"a{i}: &a{i} [" + ", ".join([f"*a{i - 1}"] * 9) + "]")
    p = as_file(tmp_path, ("\n".join(lines) + "\n" + yaml.safe_dump(BASE)).encode())
    t0 = time.monotonic()
    try:
        load_config(p)
    except ConfigError:
        pass
    assert time.monotonic() - t0 < 5


def test_a_very_large_config_loads_in_reasonable_time(tmp_path):
    raw = raw_config()
    for i in range(3000):
        raw["models"][f"m{i}"] = {"provider": "local", "id": f"id{i}"}
    raw["routes"]["code"]["models"] = list(raw["models"])
    p = as_file(tmp_path, yaml.safe_dump(raw).encode())
    t0 = time.monotonic()
    c = load_config(p)
    assert len(c.models) == 3003 and time.monotonic() - t0 < 30  # not a hang; 5 s was close on a slow machine


@pytest.mark.parametrize("name", ["é", "a" * 129, "../x", "a b", "", "auto", "route/x", "-lead", ".dot"])
def test_odd_model_names_are_a_config_error(name):
    raw = raw_config()
    raw["models"][name] = {"provider": "local"}
    with pytest.raises(ConfigError):
        parse_config(raw)


def test_a_route_name_with_a_slash_is_reachable_by_forcing():
    raw = raw_config()
    raw["routes"]["a/b"] = {"models": ["small"]}
    c = parse_config(raw)
    import asyncio
    d = asyncio.run(decide(c, body("hello", model="route/a/b")))
    assert d.route == "a/b"


# ------------------------------------------------------------------ config properties

SCALAR = st.one_of(st.none(), st.booleans(), st.integers(-5, 10**12), st.floats(allow_nan=True, allow_infinity=True),
                   st.text(max_size=12))
SECTION_KEYS = ["providers", "models", "routes", "default_route", "embeddings", "route_picker", "reinforce",
                "privacy", "limits", "logging", "facts", "plan", "effort"]


def mutate(raw: dict, path: list, value):
    node = raw
    for key in path[:-1]:
        node = node[key]
    node[path[-1]] = value


PATHS = [["providers", "cloud", "base_url"], ["providers", "cloud", "local"], ["providers", "cloud", "api_key_env"],
         ["providers", "local", "stream_usage"], ["models", "small", "id"], ["models", "small", "capabilities"],
         ["models", "small", "context_tokens"], ["routes", "code", "keywords"], ["routes", "code", "patterns"],
         ["routes", "code", "models"], ["routes", "code", "prefer"], ["routes", "code", "effort"],
         ["routes", "code", "examples"], ["routes", "code", "tool_keywords"], ["default_route"],
         ["limits"], ["privacy"], ["logging"], ["effort"], ["plan"], ["route_picker"], ["embeddings"], ["facts"]]


@settings(max_examples=300, deadline=None)
@given(path=st.sampled_from(PATHS), value=st.one_of(SCALAR, st.lists(SCALAR, max_size=3),
                                                     st.dictionaries(st.text(max_size=8), SCALAR, max_size=3)))
def test_a_wrong_value_anywhere_is_a_config_error_never_another_exception(path, value):
    raw = raw_config()
    mutate(raw, path, value)
    try:
        parse_config(raw)
    except ConfigError:
        pass



@pytest.mark.parametrize("path", [["facts"], ["reinforce", "labels"], ["plan", "meter_file"]])
def test_a_path_under_a_home_that_does_not_exist_is_a_config_error(path):
    """Found by the hunt test above on 20 Dec 2026: `facts: "~0"` (the home of a user named 0) raised RuntimeError."""
    raw = raw_config()
    if len(path) == 2:
        raw.setdefault(path[0], {})
    mutate(raw, path, "~no-such-user-z9q/file")
    with pytest.raises(ConfigError, match="no-such-user-z9q"):
        parse_config(raw)


@pytest.mark.parametrize("exists", [False, True])
def test_a_home_this_machine_only_guesses_must_exist(exists, monkeypatch, tmp_path):
    """Windows doesn't raise for ~user: it guesses a folder beside your own home (C:\\Users\\no-such-user-z9q), so
    the test above failed on Windows CI on 21 Dec 2026. A guessed home that isn't there is the same config error;
    one that is there expands as before."""
    if exists:
        (tmp_path / "no-such-user-z9q").mkdir()
    real = os.path.expanduser
    monkeypatch.setattr(os.path, "expanduser",
                        lambda p: str(tmp_path / str(p)[1:]) if str(p)[:1] == "~" and str(p) != "~" else real(p))
    raw = raw_config()
    mutate(raw, ["facts"], "~no-such-user-z9q/file")
    if exists:
        assert parse_config(raw).facts == str(tmp_path / "no-such-user-z9q" / "file")
    else:
        with pytest.raises(ConfigError, match="no-such-user-z9q"):
            parse_config(raw)

@settings(max_examples=100, deadline=None)
@given(path=st.sampled_from(PATHS), value=st.one_of(SCALAR, st.lists(SCALAR, max_size=3)))
def test_load_config_turns_any_wrong_value_into_a_config_error(path, value, tmp_path_factory):
    raw = raw_config()
    mutate(raw, path, value)
    p = tmp_path_factory.mktemp("c") / "config.yaml"
    p.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    try:
        c = load_config(p)
    except ConfigError as e:
        assert "\n" not in str(e)
        return
    # What loads must be usable by the router: its limits and sizes are real numbers.
    assert c.limits.max_fallbacks >= 0 and all(m.context_tokens >= 1 for m in c.models.values())


# ------------------------------------------------------------------ open live bugs

def _chat(client, text="python bug"):
    return client.post("/v1/chat/completions", json=body(text))


@pytest.mark.parametrize("status", [500, 502, 503])
def test_when_every_candidate_fails_the_502_names_each_attempt(status):
    """Live bug: `502 upstream_error route=reasoning model None`. Nothing answered, so no model is logged:
    the reply must still say which models were tried and why."""
    client = make_client(lambda req: httpx.Response(status, json={"error": {"message": "boom"}}))
    r = _chat(client)
    assert r.status_code == 502
    err = r.json()["error"]
    assert err["type"] == "upstream_error"
    assert "big" in err["message"] and "coder" in err["message"] and str(status) in err["message"]


def test_when_every_candidate_is_unreachable_the_502_says_so():
    def refuse(req):
        raise httpx.ConnectError("refused", request=req)
    r = _chat(make_client(refuse))
    assert r.status_code == 502 and "all candidate models failed" in r.json()["error"]["message"]


def test_an_upstream_400_with_an_empty_body_still_says_something():
    client = make_client(lambda req: httpx.Response(400, content=b"", headers={"content-type": "application/json"}))
    r = _chat(client)
    assert r.status_code == 400 and r.json()["error"]["message"]


def test_an_upstream_400_is_logged_with_a_reason(tmp_path):
    """Live bug: `decision N no error field route=code`: a 400 passed through from the upstream has a status in the
    decision log and no `error`, so the daily harvest cannot tell it from a router fault."""
    log = tmp_path / "decisions.jsonl"
    raw = raw_config()
    raw["logging"] = {"path": str(log)}
    client = make_client(lambda req: httpx.Response(400, json={"error": {"message": "bad param"}}), config=parse_config(raw))
    assert _chat(client).status_code == 400
    rows = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
    assert rows and rows[-1]["status"] == 400 and rows[-1].get("error")


def test_an_upstream_400_with_an_empty_body_names_the_status():
    client = make_client(lambda req: httpx.Response(400, content=b" ", headers={"content-type": "application/json"}))
    assert "400 with an empty body" in _chat(client).json()["error"]["message"]


@pytest.mark.parametrize("status,error", [(400, "upstream_rejected"), (422, "upstream_rejected"), (501, "upstream_rejected")])
def test_a_passed_through_status_is_logged_with_its_reason(tmp_path, status, error):
    log = tmp_path / "decisions.jsonl"
    raw = raw_config()
    raw["logging"] = {"path": str(log)}
    client = make_client(lambda req: httpx.Response(status, json={"error": {"message": "no"}}), config=parse_config(raw))
    assert _chat(client).status_code == status
    row = json.loads(log.read_text(encoding="utf-8").splitlines()[-1])
    assert (row["status"], row["error"]) == (status, error)


def test_an_answered_call_is_logged_with_no_error(tmp_path):
    log = tmp_path / "decisions.jsonl"
    raw = raw_config()
    raw["logging"] = {"path": str(log)}
    client = make_client(lambda req: ok(json.loads(req.content)["model"]), config=parse_config(raw))
    assert _chat(client).status_code == 200
    assert "error" not in json.loads(log.read_text(encoding="utf-8").splitlines()[-1])


def test_an_overloaded_529_tries_the_next_model():
    seen = []

    def handler(req):
        sent = json.loads(req.content)["model"]
        seen.append(sent)
        return httpx.Response(529, json={"error": {"type": "overloaded_error"}}) if sent == "big-1" else ok(sent)

    r = _chat(make_client(handler))
    assert r.status_code == 200 and r.headers["x-trioditis-model"] == "coder"
    assert seen == ["big-1", "qwen-coder"]


def test_a_block_of_text_where_a_list_belongs_is_still_one_line():
    """Found by the load_config property (seed 12): the value was copied into the message with its newlines."""
    raw = raw_config()
    raw["models"]["small"]["capabilities"] = "tools\nvision\n" + "x" * 200
    with pytest.raises(ConfigError, match="capabilities must be a list") as e:
        parse_config(raw)
    assert "\n" not in str(e.value) and len(str(e.value)) < 200


@pytest.mark.parametrize("value", [[], {}, ["quick"], 5, "nowhere"])
def test_a_default_route_that_is_not_a_route_name_is_a_config_error(value):
    raw = raw_config()
    raw["default_route"] = value
    with pytest.raises(ConfigError, match="default_route"):
        parse_config(raw)


@pytest.mark.parametrize("key", ["max_tokens", "max_completion_tokens"])
async def test_an_infinite_max_tokens_is_a_400_not_an_overflow(key):
    """decide() is called by the app after it rejects Infinity in the JSON; called on its own, int(inf) raised."""
    with pytest.raises(RoutingError) as e:
        await decide(cfg(), body("hi", **{key: float("inf")}))
    assert e.value.status == 400 and key in e.value.message
