# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Bug hunt, effort area (effort.py, routedeffort.py, shadow.py, oversee.py, the effort keys of config.py).

The inputs and what counts as a bug are in the hunt's round plan; each test says which. Models, servers and
the clock are mocked; transcripts are made up."""
from __future__ import annotations

import asyncio
import copy
import json

import httpx
import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from trioditis import oversee, routedeffort
from trioditis.config import EFFORTS, ConfigError, parse_config
from trioditis.effort import Pin, Pins, apply_pin, capped, is_short_continuation, sent_effort, thinking_type
from trioditis.routedeffort import (
    OllamaThinking,
    OpenRouterLevels,
    at_or_below,
    for_candidate,
    levels_by_api_id,
    openrouter_levels,
    thinking_levels,
)
from trioditis.shadow import is_typed, prompt_of

# Bugs the hunt found: each test is a strict xfail until the commit that fixes it removes its marker.


def _bug(reason):
    return pytest.mark.xfail(strict=True, reason=reason)


OPENAI = "https://api.openai.com/v1"
FACTS = {"gpt-x": ("openai", ("low", "medium", "high"))}


def candidate(body, *, route="high", mode="apply", ceiling="xhigh", stated=(), asked=None, base=OPENAI,
              upstream="gpt-x", explicit=False):
    return for_candidate(body, explicit=explicit, route_effort=route, mode=mode, ceiling=ceiling,
                         upstream_id=upstream, base_url=base, levels=FACTS, asked=asked, stated=stated)


# ------------------------------------------------------------------ round 1: a client's effort of every type

CLIENT_VALUES = [None, True, False, 0, 1, 1.5, float("nan"), [], ["high"], {}, {"a": 1}, "", "high", "HIGH", "High",
                 "bogus", " high", "high ", "x" * 20, "x" * 21, "x" * 10_000, "ünï", "\x00", "высокий", "\ud83d",
                 "a\nb"]


@pytest.mark.parametrize("value", CLIENT_VALUES, ids=lambda v: repr(v)[:20])
@pytest.mark.parametrize("mode", ["off", "apply"])
def test_any_client_effort_value_goes_through_without_a_crash_a_mutation_or_a_raw_log_entry(value, mode):
    body = {"model": "m", "reasoning_effort": value, "messages": []}
    before = copy.deepcopy(body)
    out, log = candidate(body, mode=mode)
    assert body == before or (value != value)  # NaN != NaN: compare the rest
    if value != value:
        assert out["messages"] == []
    if log is not None:
        text = json.dumps(log)
        assert len(text) < 300, text   # the log never carries a long client value
        assert "x" * 21 not in text
    sent = out.get("reasoning_effort", "<dropped>")
    assert sent in (value, "<dropped>", "high") or (value != value)


@pytest.mark.parametrize("value", CLIENT_VALUES, ids=lambda v: repr(v)[:20])
def test_sent_effort_and_thinking_type_take_any_value_and_return_a_short_lowercase_word_or_none(value):
    for body in ({"output_config": {"effort": value}}, {"thinking": {"type": value}}, {"output_config": value},
                 {"thinking": value}):
        for fn in (sent_effort, thinking_type):
            r = fn(body)
            assert r is None or (isinstance(r, str) and len(r) <= 12 and r.islower())


# ------------------------------------------------------------------ round 2: config lists and the ceiling

def _cfg(**over):
    from tests.test_effort import raw_config
    return parse_config({**raw_config(), **over})


def _with_efforts(value):
    from tests.test_trioditis import BASE
    raw = json.loads(json.dumps(BASE))
    name = next(iter(raw["models"]))
    raw["models"][name]["efforts"] = value
    return parse_config(raw)


@pytest.mark.parametrize("value", [[], "low", ["low", "low"], ["LOW"], ["low", 1], [None], [["low"]], [True],
                                   {"low": 1}, 5, ["x" * 13], [""], ["low high"], ["lo-w"], ["ünï"]],
                         ids=lambda v: repr(v)[:20])
def test_a_bad_efforts_list_is_a_config_error_not_a_traceback(value):
    with pytest.raises(ConfigError):
        _with_efforts(value)


@pytest.mark.parametrize("value", [["high", "low", "medium"], ["none", "minimal", "low"], ["max", "xhigh"],
                                   ["unknownlevel"]])
def test_an_unordered_or_unknown_efforts_list_parses_and_sends_the_nearest_listed_level_at_or_below(value):
    cfg = _with_efforts(value)
    m = next(iter(cfg.models.values()))
    assert m.efforts == tuple(value)
    for route in EFFORTS:
        out, _ = candidate({"messages": []}, route=route, stated=m.efforts, base="https://example.org/v1")
        sent = out.get("reasoning_effort")
        if sent is not None:
            assert sent in m.efforts and EFFORTS.index(sent) <= EFFORTS.index(route)


@pytest.mark.parametrize("bad", ["", "HIGH", "super", 3, True, [], {}, "xhigh "])
def test_a_bad_ceiling_or_route_effort_is_a_config_error(bad):
    with pytest.raises(ConfigError):
        _cfg(effort={"claude_code": "shadow", "ceiling": bad})
    from tests.test_effort import raw_config
    raw = raw_config()
    raw["routes"]["code"]["effort"] = bad
    with pytest.raises(ConfigError):
        parse_config(raw)


@pytest.mark.parametrize("ceiling", EFFORTS)
@pytest.mark.parametrize("route", EFFORTS)
def test_the_ceiling_caps_every_route_level_and_never_raises_one(ceiling, route):
    got = capped(route, ceiling)
    assert EFFORTS.index(got) == min(EFFORTS.index(route), EFFORTS.index(ceiling))
    out, _ = candidate({"messages": []}, route=route, ceiling=ceiling, stated=EFFORTS, base="https://example.org/v1")
    assert out["reasoning_effort"] == got


# ------------------------------------------------------------------ round 3: the apply pin

def _req(effort="medium", model="claude-opus-5-5", thinking=None, tools=True, text="work on it"):
    b = {"model": model, "messages": [{"role": "user", "content": [{"type": "text", "text": text}]}]}
    if tools:
        b["tools"] = [{"name": "Bash"}]
    if effort is not None:
        b["output_config"] = {"effort": effort}
    if thinking:
        b["thinking"] = {"type": thinking}
    return json.dumps(b).encode()


def test_a_pin_rewrites_only_the_effort_and_leaves_every_other_byte_of_the_body_equal():
    body = json.loads(_req("medium"))
    body["metadata"] = {"user_id": "ünï", "n": [1, 2.5, None, True]}
    out, why = apply_pin(json.dumps(body).encode(), Pin("high", "medium", "code", 0.0), "xhigh")
    assert why == "rewritten"
    new = json.loads(out)
    assert new["output_config"]["effort"] == "high"
    new["output_config"]["effort"] = "medium"
    assert new == body


@pytest.mark.parametrize("raw", [b"", b"null", b"[]", b"{", b"\xff\xfe", b'{"tools":[1],"output_config":[]}',
                                 b'{"tools":[1],"output_config":{"effort":["high"]}}',
                                 b'{"tools":[1],"messages":"x","output_config":{"effort":"low"}}',
                                 b'{"tools":[1],"messages":[null,1,[]],"output_config":{"effort":"low"}}',
                                 b"[" * 100_000, b'{"tools":[1],"output_config":{"effort":"low"},"x":NaN}',
                                 b'{"tools":[1],"output_config":{"effort":"low"},"x":1e999}',
                                 b'{"tools":[1],"output_config":{"effort":"low"},"x":"\\ud800"}'])
def test_apply_pin_survives_any_body_and_returns_none_or_valid_json(raw):
    out, why = apply_pin(raw, Pin("high", "low", "code", 0.0), "xhigh")
    assert why in {"rewritten", "same", "no_effort", "not_main", "side_request", "between_tools", "not_listed",
                   "released", "error"}
    if out is not None:
        json.loads(out, parse_constant=lambda c: pytest.fail(f"{c} in the rewritten body"))


def test_a_pin_after_a_model_switch_steps_down_to_what_the_new_model_lists_and_never_up():
    levels = {"claude-small": ("anthropic", ("low", "medium", "high"))}
    out, why = apply_pin(_req("low", model="claude-small"), Pin("max", "low", "code", 0.0), "max", levels)
    assert why == "rewritten" and json.loads(out)["output_config"]["effort"] == "high"
    out, why = apply_pin(_req("high", model="claude-small"), Pin("max", "high", "code", 0.0), "max", levels)
    assert out is None and why == "same" or why == "not_listed"


def test_a_pin_never_goes_above_a_ceiling_that_was_lowered_after_the_pin():
    out, why = apply_pin(_req("low"), Pin("max", "low", "code", 0.0), "medium")
    assert json.loads(out)["output_config"]["effort"] == "medium"


def test_pins_of_two_sessions_are_separate_and_expire_at_the_ttl_edge():
    pins = Pins()
    pins.set("a", Pin("high", "low", "code", 100.0))
    assert pins.get("b", 60, now=100.0) is None
    assert pins.get("a", 60, now=160.0) is not None      # exactly ttl: still there
    assert pins.get("a", 60, now=160.0 + 60.1) is None   # a use refreshed it, then ttl passed
    assert "a" not in pins.pins


def test_the_pin_tables_stay_bounded(monkeypatch):
    from trioditis import effort
    monkeypatch.setattr(effort, "PINS_MAX", 5)
    pins = Pins()
    for i in range(20):
        pins.set(f"s{i}", Pin("high", None, "code", 0.0))
        pins.release(f"r{i}")
    assert len(pins.pins) == 5 and len(pins.released) == 5


# ------------------------------------------------------------------ round 4: short continuations

@pytest.mark.parametrize("text,expected", [
    ("go", True), ("Go.", True), ("yes, do it", True), ("yes do it please", True), ("давай дальше", True),
    ("ок, давай", True), ("nastavi dalje", True), ("go ahead and continue", True),
    ("go go go go go go", True), ("go go go go go go go", False), ("", False), ("...", False), ("???", False),
    ("   ", False), ("go 1", False), ("yes, build the rule", False), ("do it now", True), ("don't", False),
    ("ok!", True), ("OK", True), ("Да", True), ("ДА", True), ("proceed\nwith it", False), ("go\ngo", True),
    ("y", True), ("k", True), ("и", False), ("😀", False), ("go 😀", True), ("go\u200b", True),
])
def test_the_short_continuation_rule(text, expected):
    assert is_short_continuation(text) is expected


def test_the_short_continuation_rule_is_not_slow_on_a_huge_prompt():
    import time
    t = time.perf_counter()
    assert is_short_continuation("go " * 500_000) is False
    assert time.perf_counter() - t < 1.0


# ------------------------------------------------------------------ round 5: prompts of the wrong shape

def test_a_text_block_whose_text_is_null_is_no_text_not_the_word_none():
    body = {"messages": [{"role": "user", "content": [{"type": "text", "text": None}]}]}
    assert prompt_of(body)[0] == ""
    assert not is_typed(body["messages"][0])


@pytest.mark.parametrize("content", [None, 5, "x", [], [None], ["x"], [{"type": "text"}], [{"type": "text", "text": 5}],
                                     [{"type": "text", "text": ["a"]}], {"type": "text", "text": "x"}])
def test_prompt_of_and_is_typed_take_any_content_shape(content):
    m = {"role": "user", "content": content}
    prompt_of({"messages": [m]})
    assert is_typed(m) in (True, False)


def test_a_huge_unclosed_reminder_does_not_stall_the_prompt_reading():
    import time
    text = "<system-reminder>" * 20_000 + "tail"
    t = time.perf_counter()
    prompt_of({"messages": [{"role": "user", "content": [{"type": "text", "text": text}]}]})
    is_typed({"role": "user", "content": text})
    assert time.perf_counter() - t < 2.0


# ------------------------------------------------------------------ round 9: the lookups and the clock

class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


class Client:
    """Counts calls; answers with `make()` or raises what `make()` raises."""

    def __init__(self, make):
        self.make, self.calls = make, 0

    async def post(self, url, **kw):
        self.calls += 1
        return self.make()

    get = post


def _json(obj, status=200):
    return lambda: httpx.Response(status, json=obj)


def run(coro):
    return asyncio.run(coro)


SHOW = {"capabilities": ["thinking"], "thinking": {"values": ["low", "high"]}}


def test_ollama_answers_are_kept_for_ten_minutes_and_asked_again_after():
    clock, client = Clock(), Client(_json(SHOW))
    o = OllamaThinking(client, clock)

    async def go():
        for dt, calls in ((0, 1), (599.9, 1), (600.1, 2)):
            clock.t = 1000.0 + dt
            assert await o.levels("http://h/v1", None, "m") == ("low", "high")
            assert client.calls == calls, dt
    run(go())


def test_ollama_with_no_answer_is_asked_again_after_thirty_seconds_not_before():
    clock = Clock()

    def boom():
        raise httpx.ConnectError("down")
    client = Client(boom)
    o = OllamaThinking(client, clock)

    async def go():
        assert await o.levels("http://h/v1", None, "m") is None
        clock.t += 29.9
        assert await o.levels("http://h/v1", None, "m") is None and client.calls == 1
        clock.t += 0.2
        assert await o.levels("http://h/v1", None, "m") is None and client.calls == 2
    run(go())


def test_twenty_first_calls_at_once_are_one_question():
    client = Client(_json(SHOW))
    o = OllamaThinking(client, Clock())

    async def go():
        return await asyncio.gather(*(o.levels("http://h/v1", None, "m") for _ in range(20)))
    got = run(go())
    assert client.calls == 1 and all(g == ("low", "high") for g in got)


@pytest.mark.parametrize("what", ["deep", "list", "string", "empty", "binary"])
def test_a_show_answer_of_any_shape_never_raises_out_of_levels(what):
    body = {"deep": b"[" * 200_000, "list": b"[1,2]", "string": b'"x"', "empty": b"", "binary": b"\xff\xfe\x00"}[what]
    client = Client(lambda: httpx.Response(200, content=body))
    o = OllamaThinking(client, Clock())
    assert run(o.levels("http://h/v1", None, "m")) in (None, (), routedeffort.EFFORTS)


def test_the_openrouter_list_is_kept_six_hours_a_failed_refresh_keeps_the_old_list_and_retries_in_five_minutes():
    clock = Clock()
    answers = [httpx.Response(200, json={"data": [{"id": "a/b", "reasoning": {"supported_efforts": ["low", "high"]}}]}),
               httpx.Response(500), httpx.Response(500)]
    client = Client(lambda: answers.pop(0))
    r = OpenRouterLevels(client, clock)

    async def go():
        assert await r.levels("https://openrouter.ai/api/v1", "a/b") == ("low", "high")
        clock.t += 6 * 3600 - 1
        await r.levels("https://openrouter.ai/api/v1", "a/b")
        assert client.calls == 1
        clock.t += 2
        assert await r.levels("https://openrouter.ai/api/v1", "a/b") == ("low", "high")   # refresh failed: old list
        assert client.calls == 2
        clock.t += 299
        await r.levels("https://openrouter.ai/api/v1", "a/b")
        assert client.calls == 2
        clock.t += 2
        await r.levels("https://openrouter.ai/api/v1", "a/b")
        assert client.calls == 3
    run(go())


@pytest.mark.parametrize("listing", [None, [], {}, {"data": None}, {"data": [None, 1, "x", [], {}]},
                                     {"data": [{"id": 5, "reasoning": {"supported_efforts": None}}]},
                                     {"data": [{"id": "a", "reasoning": {"supported_efforts": "high"}}]},
                                     {"data": [{"id": "a", "reasoning": {"supported_efforts": [["low"], {}, None, "max"]}}]},
                                     {"data": [{"id": "a", "reasoning": []}]}])
def test_an_openrouter_listing_of_any_shape_gives_a_table_not_a_traceback(listing):
    out = openrouter_levels(listing)
    assert all(isinstance(k, str) and all(v in routedeffort.OPENROUTER_FIELD_VALUES for v in vs)
               for k, vs in out.items())


@pytest.mark.parametrize("show", [None, [], {}, {"capabilities": None}, {"capabilities": ["thinking"]},
                                  {"capabilities": ["thinking"], "thinking": None},
                                  {"capabilities": ["thinking"], "thinking": {"values": [[], {}, None]}},
                                  {"capabilities": ["thinking"], "thinking": {"values": [True, "low"]}},
                                  {"capabilities": [["thinking"]]}, {"capabilities": ["thinking"], "thinking": {"values": "high"}}])
def test_thinking_levels_takes_any_shape(show):
    r = thinking_levels(show)
    assert r is None or isinstance(r, tuple)


@pytest.mark.parametrize("facts", [None, [], {}, {"providers": []}, {"providers": {"p": None}},
                                   {"providers": {"p": {"models": []}}},
                                   {"providers": {"p": {"models": {"m": {"apiId": ["x"], "efforts": ["low"]}}}}},
                                   {"providers": {"p": {"models": {"m": {"apiId": "x", "efforts": [1]}}}}},
                                   {"providers": {"p": {"models": {"m": {"apiId": "x", "efforts": ["LOW", "High"]}}}}}])
def test_a_facts_file_of_any_shape_gives_a_table(facts):
    out = levels_by_api_id(facts)
    assert all(isinstance(k, str) for k in out)
    if facts and facts.get("providers", {}) == {"p": {"models": {"m": {"apiId": "x", "efforts": ["LOW", "High"]}}}}:
        assert out == {"x": ("p", ("low", "high"))}


# ------------------------------------------------------------------ round 7: judge answers of the wrong shape

@pytest.mark.parametrize("v", ["1", " 2 ", "²", "①",
                               "٣", "1.0", "-1", "", True, None, 1.5, [1], {"a": 1}, 10 ** 30,
                               "9" * 5000], ids=lambda v: repr(v)[:12])
def test_a_case_id_of_any_shape_is_a_number_or_no_verdict(v):
    n = oversee._case_number({"id": v})
    assert n is None or isinstance(n, int)


@pytest.mark.parametrize("text", ["", "[", "]", "][", "[1,2", "[" * 5000 + "]" * 5000, "```json\n[{\"id\":1}]\n```",
                                  "no array here", "[{'id': 1}]", "[null, 1, \"x\", {\"id\": 1}]"])
def test_a_judge_answer_of_any_shape_is_an_array_of_dicts_or_a_judge_error(text):
    try:
        out = oversee._array(text)
    except oversee.JudgeError:
        return
    assert isinstance(out, list) and all(isinstance(o, dict) for o in out)


@pytest.mark.parametrize("reason", [None, 5, 1.5, [], ["a b c"], {"a": "b"}, "x " * 5000, "\x00" * 10, True])
def test_a_reason_of_any_shape_is_a_short_string(reason):
    out = oversee.clean_reason(reason, "some prompt text here", "the next message")
    assert isinstance(out, str) and len(out) <= 200 and len(out.split()) <= oversee.REASON_WORDS


# ------------------------------------------------------------------ round 10: properties

levels_st = st.lists(st.sampled_from(["none", "minimal", "low", "medium", "high", "xhigh", "max", "weird"]),
                     unique=True, max_size=7).map(tuple)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(want=st.one_of(st.none(), st.sampled_from(EFFORTS), st.text(max_size=8)), accepted=levels_st)
def test_at_or_below_is_a_listed_route_level_at_or_below_the_wish(want, accepted):
    got = at_or_below(want, accepted)
    if got is not None:
        assert got in accepted and got in EFFORTS and want in EFFORTS and EFFORTS.index(got) <= EFFORTS.index(want)
    elif want in EFFORTS:
        assert not any(e in accepted for e in EFFORTS[:EFFORTS.index(want) + 1])


client_values = st.one_of(st.none(), st.booleans(), st.integers(), st.floats(allow_nan=False), st.text(max_size=40),
                          st.lists(st.text(max_size=5), max_size=3), st.dictionaries(st.text(max_size=3), st.integers(), max_size=2))


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(client=client_values, route=st.one_of(st.none(), st.sampled_from(EFFORTS)), ceiling=st.sampled_from(EFFORTS),
       mode=st.sampled_from(["off", "apply"]), stated=levels_st, present=st.booleans(),
       host=st.sampled_from(["https://api.openai.com/v1", "https://example.org/v1", "https://api.anthropic.com/v1"]))
def test_for_candidate_never_mutates_never_exceeds_the_ceiling_or_the_list_and_logs_json(client, route, ceiling, mode,
                                                                                         stated, present, host):
    body = {"model": "x", "messages": [{"role": "user", "content": "hi"}]}
    if present:
        body["reasoning_effort"] = client
    before = copy.deepcopy(body)
    out, log = candidate(body, route=route, ceiling=ceiling, mode=mode, stated=stated, base=host)
    assert body == before
    json.dumps(log)
    assert len(json.dumps(log) if log else "") < 400
    if "reasoning_effort" in body and "reasoning_effort" not in out:
        assert host == OPENAI and mode in ("off", "apply") and not stated   # only a provider that rejects unlisted levels
    elif out.get("reasoning_effort") != body.get("reasoning_effort"):
        sent = out["reasoning_effort"]
        assert mode == "apply" and route is not None and sent in EFFORTS
        assert EFFORTS.index(sent) <= min(EFFORTS.index(route), EFFORTS.index(ceiling))
        assert (sent in stated) if stated else (host == OPENAI and sent in FACTS["gpt-x"][1])
        assert "anthropic" not in host
    assert {k: v for k, v in out.items() if k != "reasoning_effort"} == {k: v for k, v in body.items() if k != "reasoning_effort"}


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(to=st.sampled_from(EFFORTS), current=st.one_of(st.sampled_from(EFFORTS), st.just("none"), st.just("weird")),
       from_=st.one_of(st.none(), st.sampled_from(EFFORTS)), ceiling=st.sampled_from(EFFORTS),
       listed=st.one_of(st.none(), levels_st), thinking=st.sampled_from([None, "enabled", "between_tools"]))
def test_apply_pin_only_changes_the_effort_and_respects_ceiling_list_and_between_tools(to, current, from_, ceiling,
                                                                                       listed, thinking):
    levels = {"claude-x": ("anthropic", listed)} if listed else None
    raw = _req(current, model="claude-x", thinking=thinking)
    out, why = apply_pin(raw, Pin(to, from_, "code", 0.0), ceiling, levels)
    if out is None:
        return
    new, old = json.loads(out), json.loads(raw)
    got = new["output_config"]["effort"]
    new["output_config"]["effort"] = old["output_config"]["effort"]
    assert new == old
    assert got in EFFORTS and EFFORTS.index(got) <= EFFORTS.index(ceiling) and got != current
    if listed:
        assert got in listed
    if thinking == "between_tools":
        assert EFFORTS.index(got) <= EFFORTS.index("high")
    assert from_ is None or from_ == current


# ------------------------------------------------------------------ rounds 6-8: oversee on files and answers of the wrong shape

from tests.test_oversee import (  # noqa: E402,F401  (fixtures are used by name)
    NEXT,
    NOW,
    PROMPT,
    T0,
    Fake,
    args,
    assistant,
    one_session,
    oversight,
    result,
    shadow_line,
    user,
    write_shadow,
    write_transcript,
)

DEEP = "[" * 200_000


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    (tmp_path / "logs").mkdir()
    (tmp_path / "claude" / "projects" / "proj").mkdir(parents=True)
    from tests.test_effort import raw_config
    return tmp_path, parse_config({**raw_config(), "logging": {"path": str(tmp_path / "logs" / "decisions.jsonl")}})


def test_a_deeply_nested_judge_answer_is_a_judge_error_not_a_traceback():
    with pytest.raises(oversee.JudgeError):
        oversee._array(DEEP + "]" * 200_000)


def test_claude_p_output_nested_too_deep_is_a_judge_error():
    class P:
        returncode, stderr, stdout = 0, "", DEEP

    judge = oversee.claude_judge(5, runner=lambda *a, **k: P(), which=lambda _: "claude")
    with pytest.raises(oversee.JudgeError):
        judge([{"id": 1}])


def test_a_local_judge_reply_nested_too_deep_is_a_judge_error(env):
    root, cfg = env
    client = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200, content=DEEP.encode())))
    judge = oversee.ollama_judge(cfg, "m", 5, client)
    with pytest.raises(oversee.JudgeError):
        judge([{"id": 1}])


def test_a_transcript_line_nested_too_deep_is_skipped(env):
    root, _ = env
    p = write_transcript(root, "s", [user(T0, PROMPT)])
    with open(p, "a") as f:
        f.write('{"type":"user","x":' + DEEP + "\n")
        f.write(json.dumps(assistant(T0 + 5, "m1", 7)) + "\n")
    turns = oversee.read_transcript(p)
    assert len(turns) == 1 and turns[0].out == {"m1": 7}


def test_oversee_reads_shadow_cursor_and_oversight_files_nested_too_deep(env, capsys):
    root, cfg = env
    one_session(root)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0)])
    with open(root / "logs" / "shadow.jsonl", "a") as f:
        f.write(DEEP + "\n")
    (root / "logs" / "oversight.cursor.json").write_text(DEEP)
    (root / "logs" / "oversight.jsonl").write_text(DEEP + "\n")
    judge = Fake()
    assert oversee.run(cfg, args(root), judge=judge, now=NOW) == 0
    assert len(judge.calls) == 1
    last = (root / "logs" / "oversight.jsonl").read_text().splitlines()[-1]
    assert json.loads(last)["effort_judge"] == "high"


@pytest.mark.parametrize("field,value", [("session_fp", ["a"]),
                                         ("session_fp", {"a": 1}),
                                         ("prompt_fp", ["a"]),
                                         ("prompt_fp", {"a": 1}), ("effort_pick", []), ("effort_pick", "high"),
                                         ("effort_steps", "x"), ("effort_steps", [None, 1, "x", []]),
                                         ("ts", ["x"]), ("ts", 10 ** 30), ("ts", float("nan")), ("ts", "9999-99-99"),
                                         ("messages", [1]), ("effort_sent", {"a": 1}), ("effort_sent", [1])])
def test_a_shadow_line_with_a_field_of_the_wrong_shape_does_not_end_the_run(env, capsys, field, value):
    root, cfg = env
    one_session(root)
    good = shadow_line("sess-1", PROMPT, T0)
    bad = {**shadow_line("sess-1", PROMPT, T0), field: value, "messages": 7} if field != "messages" else \
        {**shadow_line("sess-1", PROMPT, T0), field: value}
    write_shadow(root, [bad, good])
    judge = Fake()
    oversee.run(cfg, args(root), judge=judge, now=NOW)
    done = oversight(root)
    assert any(r["prompt_fp"] == good["prompt_fp"] for r in done) or not done
    for r in done:
        json.dumps(r)


@pytest.mark.parametrize("answer", [{"id": 1, "effort": ["high"]}, {"id": 1, "effort": {"a": 1}}, {"id": 1, "effort": None},
                                    {"id": 1, "effort": "HIGH"}, {"id": 1, "effort": "high", "reason": {"a": 1}},
                                    {"id": 1, "effort": "high", "reason": 5}, {"id": "1", "effort": "high"},
                                    {"id": " 1 ", "effort": "high"}, {"id": 1.0, "effort": "high"},
                                    {"id": "²", "effort": "high"},
                                    {"id": "9" * 5000, "effort": "high"}])
def test_a_verdict_of_the_wrong_shape_is_skipped_or_written_whole(env, capsys, answer):
    root, cfg = env
    one_session(root)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0)])
    oversee.run(cfg, args(root), judge=lambda cases: [answer], now=NOW)
    for r in oversight(root):
        assert r["effort_judge"] in EFFORTS and isinstance(r["reason"], str)


def test_a_transcript_in_the_wrong_order_or_with_missing_turns_joins_the_message_before_the_line(env):
    root, cfg = env
    ev = [assistant(T0 + 50, "m9", 5), result(T0 + 40), user(T0 + 100, "second task here"),
          user(T0, PROMPT), assistant(T0 + 5, "m1", 9)]       # lines out of time order
    write_transcript(root, "sess-1", ev)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0)])
    judge = Fake()
    oversee.run(cfg, args(root), judge=judge, now=NOW)
    assert judge.calls and judge.calls[0][0]["prompt"] == PROMPT


@pytest.mark.parametrize("content", [None, 5, "text", [], ["x", 1, None], [{"type": "image"}], [{"type": "text", "text": None}],
                                     [{"type": "tool_result", "is_error": "yes"}], [{"type": "tool_use", "id": ["a"]}]])
def test_transcript_blocks_of_any_shape_are_read_without_a_crash(env, content):
    root, _ = env
    ev = [user(T0, PROMPT), {"type": "assistant", "timestamp": "2026-01-01T00:00:00Z",
                              "message": {"id": "m", "usage": {"output_tokens": "x"}, "content": content}},
          {"type": "user", "timestamp": "2026-01-01T00:00:01Z", "message": {"content": content}},
          {"type": "user", "timestamp": ["x"], "message": {"content": content}}]
    p = write_transcript(root, "s", ev)
    oversee.read_transcript(p)


def test_a_routed_request_still_succeeds_when_the_local_server_answers_show_with_nested_json(tmp_path):
    from tests.test_routed_effort import ask, client, raw

    seen = []

    def handler(req):
        if req.url.path == "/api/show":
            return httpx.Response(200, content=DEEP.encode())
        seen.append(json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}]})
    c = client(parse_config(raw(tmp_path, models=("thinker",))), handler, tmp_path)
    r = ask(c, reasoning_effort="low")
    assert r.status_code == 200 and seen[0]["reasoning_effort"] == "low"


# ------------------------------------------------------------------ round 2 again: the effort section and base URLs

@pytest.mark.parametrize("section", [[], "shadow", 5, True, {"claude_code": None}, {"claude_code": True}, {"claude_code": []},
                                     {"claude_code": "SHADOW"}, {"claude_code": "apply", "ceiling": None},
                                     {"routed": None}, {"routed": True}, {"routed": "yes"}, {"routed": 1},
                                     {"openrouter_levels": "yes"}, {"openrouter_levels": 1}, {"openrouter_levels": None},
                                     {"ceiling": ["max"]}, {"nope": 1}, {1: 2}, {"claude_code": "apply", "ceiling": "low"}])
def test_any_effort_section_parses_or_is_a_config_error(section):
    try:
        cfg = _cfg(effort=section)
    except ConfigError:
        return
    assert cfg.effort.claude_code in ("off", "shadow", "apply") and cfg.effort.ceiling in EFFORTS
    assert cfg.effort.routed in ("off", "apply") and isinstance(cfg.effort.openrouter_levels, bool)


BRACKET = _bug("config._check_url lets urlparse's ValueError ('Invalid IPv6 URL') out of parse_config instead of a "
               "ConfigError (provider parsing is outside this hunt: the fix is one try/except, asked in REVIEW.md)")


@pytest.mark.parametrize("url", [pytest.param("http://[::1/v1", marks=BRACKET), pytest.param("http://[bad]/v1", marks=BRACKET),
                                 "http://exa mple.org/v1", "", "http://", "ftp://x",
                                 "http://x:99999/v1", "http://x:abc/v1"])
def test_a_provider_base_url_urlsplit_cannot_read_is_a_config_error(url):
    from tests.test_trioditis import BASE
    raw = json.loads(json.dumps(BASE))
    next(iter(raw["providers"].values()))["base_url"] = url
    try:
        cfg = parse_config(raw)
    except ConfigError:
        return
    for p in cfg.providers.values():   # accepted: then the effort code must be able to read it
        candidate({"messages": []}, base=p.base_url)
        asyncio.run(routedeffort.Lookups(Client(_json({})), Client(_json({})), openrouter=True).ask(
            {}, explicit=False, route_effort="high", mode="apply", local=p.local, base_url=p.base_url, api_key=None,
            model_id="m"))


def test_twenty_first_openrouter_calls_at_once_are_one_fetch_and_later_calls_get_the_list():
    listing = {"data": [{"id": "a/b", "reasoning": {"supported_efforts": ["low", "high"]}}]}
    client = Client(_json(listing))
    r = OpenRouterLevels(client, Clock())

    async def go():
        await asyncio.gather(*(r.levels("https://openrouter.ai/api/v1", "a/b") for _ in range(20)))
        return await r.levels("https://openrouter.ai/api/v1", "a/b")
    assert run(go()) == ("low", "high") and client.calls == 1


# ------------------------------------------------------------------ rounds 3 and 8 through the gate

SID = "x-claude-code-session-id"


def _gate_post(client, body, sid="5f0c6c1e-session"):
    from tests.test_shadow import post
    return post(client, body, **{SID: sid})


@pytest.mark.parametrize("mutate", [
    lambda b: b.update(output_config="x"), lambda b: b.update(output_config={"effort": ["high"]}),
    lambda b: b.update(output_config={"effort": "HIGH"}), lambda b: b.update(output_config={"effort": "x" * 5000}),
    lambda b: b.update(thinking="x"), lambda b: b.update(thinking={"type": ["between_tools"]}),
    lambda b: b.update(model=None), lambda b: b.update(model=["claude"]), lambda b: b.update(model="m" * 5000),
    lambda b: b.update(tools="Bash"), lambda b: b.update(tools={"a": 1}),
    lambda b: b["messages"].insert(0, None), lambda b: b["messages"].append("text"),
    lambda b: b["messages"].append({"role": "user", "content": None}),
    lambda b: b["messages"].append({"role": "user", "content": [None, 1, "x", {"type": "text"}]}),
    lambda b: b.update(messages="x"), lambda b: b.update(messages=None), lambda b: b.update(messages={}),
])
@pytest.mark.parametrize("mode", ["shadow", "apply"])
def test_a_request_body_of_the_wrong_shape_goes_up_whole_and_never_breaks_the_gate(tmp_path, monkeypatch, mutate, mode):
    from tests.test_effort import make_app, turn_body
    from tests.test_effort_apply import pinned_session
    from tests.test_shadow import drained, lines
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    app, calls = make_app(tmp_path, mode=mode)
    from fastapi.testclient import TestClient
    body = json.loads(turn_body("fix the failing test", history=[{"role": "assistant", "content": "ok"}]))
    mutate(body)
    raw = json.dumps(body).encode()
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        pinned_session(client, app)                       # the session has a pin when the odd body arrives
        _gate_post(client, raw)
        drained(app, client)
        assert client.get("/health").json()["status"] == "ok"
    for rec in lines(tmp_path):
        json.dumps(rec)
    sent = json.loads(calls["upstream"][-1])
    if calls["upstream"][-1] != raw:     # the pin may rewrite a main request that carries an effort: only that value moves
        assert sent["output_config"]["effort"] in EFFORTS
        sent["output_config"]["effort"] = body["output_config"]["effort"]
        assert sent == body


@pytest.mark.parametrize("sid", ["", " ", "a" * 500, "ünï", "a\x00b", "../../x", "a b", "A"])
def test_odd_session_ids_are_pinned_per_id_and_leak_nothing_into_the_log(tmp_path, monkeypatch, sid):
    from fastapi.testclient import TestClient

    from tests.test_effort import make_app, turn_body
    from tests.test_effort_apply import continuation
    from tests.test_shadow import drained, lines
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    app, calls = make_app(tmp_path, mode="apply")
    try:
        with TestClient(app, base_url="http://127.0.0.1:8787") as client:
            _gate_post(client, turn_body("fix the failing test", effort="medium"), sid=sid)
            drained(app, client)
            _gate_post(client, continuation("medium"), sid=sid)
            _gate_post(client, continuation("medium"), sid="another-session")
    except (ValueError, UnicodeError):   # the test client cannot send this header at all
        pytest.skip("header not sendable")
    got = [(json.loads(b).get("output_config") or {}).get("effort") for b in calls["upstream"]]
    assert got[2] == "medium"                      # the other session never got the pin
    for rec in lines(tmp_path):
        assert sid not in json.dumps(rec) or len(sid) < 2


# ------------------------------------------------------------------ properties on the join and the text rules

ts_st = st.one_of(st.none(), st.floats(allow_nan=True, allow_infinity=True), st.integers(-10 ** 20, 10 ** 20),
                  st.text(max_size=30), st.just("2026-12-16T20:00:00+0100"), st.just("2026-12-16T19:00:00Z"))


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(ats=st.lists(st.floats(0, 2e9, allow_nan=False), max_size=6), fps=st.lists(st.sampled_from("abc"), max_size=6),
       want=st.sampled_from("abcd"), ts=ts_st, claimed=st.sets(st.sampled_from("abcd")))
def test_join_returns_a_valid_index_of_a_turn_that_is_not_claimed_by_the_time_rule(ats, fps, want, ts, claimed):
    turns = [oversee.Turn(a, "t", f, last=a) for a, f in zip(ats, fps, strict=False)]
    rec = {"ts": ts, "prompt_fp": want}
    hit = oversee.join(rec, turns, claimed)
    if hit is None:
        return
    how, i = hit
    assert how in ("fp", "time") and 0 <= i < len(turns)
    if how == "fp":
        assert turns[i].fp == want
    else:
        assert turns[i].fp not in claimed and turns[i].fp != want


@settings(max_examples=300, deadline=None)
@given(text=st.text(max_size=80))
def test_a_continuation_stays_one_only_when_every_word_is_a_continuation_word(text):
    r = is_short_continuation(text)
    assert r in (True, False)
    if r:
        assert is_short_continuation(text + " go") or len(text.split()) >= 6   # one more such word keeps it one
        assert is_short_continuation(text + " build the parser") is False


@settings(max_examples=200, deadline=None)
@given(reason=st.one_of(st.none(), st.text(max_size=400), st.integers(), st.lists(st.text(max_size=5), max_size=4)),
       prompt=st.text(max_size=300))
def test_a_reason_that_repeats_five_words_of_the_prompt_is_dropped(reason, prompt):
    out = oversee.clean_reason(reason, prompt)
    assert isinstance(out, str) and len(out) <= 200
    import re
    w = re.findall(r"\w+", prompt.lower())
    ow = re.findall(r"\w+", out.lower())
    grams = {tuple(w[i:i + 5]) for i in range(len(w) - 4)}
    assert not any(tuple(ow[i:i + 5]) in grams for i in range(len(ow) - 4))


# ------------------------------------------------------------------ round 3: the pick itself

@settings(max_examples=150, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(code=st.one_of(st.none(), st.sampled_from(EFFORTS)), quick=st.one_of(st.none(), st.sampled_from(EFFORTS)),
       ceiling=st.sampled_from(EFFORTS), router=st.sampled_from(["code", "quick", "gone", "", None, 5]),
       outcome=st.sampled_from(["chose", "timeout", "cold", "error", None, 7]),
       picked=st.sampled_from(["code", "quick", "gone", "", None, 5]))
def test_the_pick_never_goes_above_the_ceiling_names_a_route_effort_and_is_json(code, quick, ceiling, router, outcome, picked):
    from trioditis.effort import decide
    cfg = _cfg(effort={"claude_code": "shadow", "ceiling": ceiling})
    routes = dict(cfg.routes)
    from dataclasses import replace
    for name, eff in (("code", code), ("quick", quick)):
        routes[name] = replace(routes[name], effort=eff)
    cfg = replace(cfg, routes=routes)
    pick, steps, chosen = decide(cfg, router, {"outcome": outcome, "route": picked, "ms": 5})
    json.dumps([pick, steps])
    for v in pick.values():
        assert v is None or (v in EFFORTS and EFFORTS.index(v) <= EFFORTS.index(ceiling))
    if pick["final"] is not None:
        assert pick["final"] == capped(routes[chosen].effort, ceiling)
