# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Effort routing, apply mode: one pin per session, set through the gate on later requests, never beyond its rules."""
from __future__ import annotations

import asyncio
import json
import time

import pytest
from fastapi.testclient import TestClient

from tests.test_effort import make_app, tool_round, turn_body
from tests.test_shadow import PROMPT, drained, lines, post
from tests.test_trioditis import BASE
from trioditis.config import ConfigError, parse_config
from trioditis.effort import PINS_MAX, Pin, Pins, apply_pin, is_short_continuation
from trioditis.shadow import Shadow

LOCAL = "http://127.0.0.1:8787"
HISTORY = [{"role": "user", "content": [{"type": "text", "text": PROMPT}]}]


@pytest.fixture
def ehome(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    return tmp_path


def continuation(effort="medium", thinking=None, tools=True, history=HISTORY) -> bytes:
    """A tool-result continuation: the same session's next request after the typed turn."""
    b = {"model": "claude-opus-5-5", "max_tokens": 32, "stream": True, "messages": [*history, *tool_round("t1")]}
    if tools:
        b["tools"] = [{"name": "Bash", "input_schema": {"type": "object"}}]
    if effort:
        b["output_config"] = {"effort": effort}
    if thinking:
        b["thinking"] = {"type": thinking}
    return json.dumps(b).encode()


def effort_of(raw: bytes):
    return (json.loads(raw).get("output_config") or {}).get("effort")


def pinned_session(client, app, first=None, **kw):
    """Send the first typed turn and wait for the pick: the session is pinned from the next request on."""
    post(client, first or turn_body(PROMPT), **kw)
    drained(app, client)


# ------------------------------------------------------------------ the pin

def test_the_first_pick_pins_the_session_and_later_requests_carry_it(ehome):
    app, calls = make_app(ehome, mode="apply")
    first, cont = turn_body(PROMPT, effort="medium"), continuation("medium")
    with TestClient(app, base_url=LOCAL) as client:
        post(client, first)
        # the request that triggered the pick went as sent: there was no pin yet
        drained(app, client)
        post(client, cont)
        post(client, cont)
        health = client.get("/health").json()
    assert calls["upstream"][0] == first
    assert [effort_of(b) for b in calls["upstream"]] == ["medium", "high", "high"]
    # nothing else in the body changed
    sent, got = json.loads(cont), json.loads(calls["upstream"][1])
    sent["output_config"]["effort"] = "high"
    assert got == sent
    [rec] = lines(ehome)
    assert rec["effort_pin"] == {"from": "medium", "to": "high", "route": "code"}
    assert health["effort_apply"] == {"pins": 1, "rewrites": 2} and health["status"] == "ok"


def test_the_pin_is_never_changed_by_a_later_typed_turn(ehome):
    app, calls = make_app(ehome, mode="apply")
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app)
        later_history = [*HISTORY, {"role": "assistant", "content": [{"type": "text", "text": "done"}]}]
        post(client, turn_body("what time is it", later_history, effort="medium"))  # a quick-sounding turn
        drained(app, client)
        post(client, continuation("medium"))
    a, b = lines(ehome)
    assert "effort_pin" in a and "effort_pin" not in b and b["turn"] == "later"
    assert effort_of(calls["upstream"][-1]) == "high" and app.state.shadow.pins.pinned == 1


def test_an_effort_is_never_added_where_the_client_sent_none(ehome):
    app, calls = make_app(ehome, mode="apply")
    bare = continuation(effort=None)
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app)
        post(client, bare)
    assert calls["upstream"][-1] == bare and app.state.shadow.pins.rewrites == 0


def test_side_calls_subagents_other_sessions_and_count_tokens_are_untouched(ehome):
    app, calls = make_app(ehome, mode="apply")
    side, cont = continuation(tools=False), continuation()
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app)
        post(client, side)
        post(client, cont, **{"x-claude-code-agent-id": "agent-7"})
        post(client, cont, **{"x-claude-code-session-id": "another-session"})
        client.post("/v1/messages/count_tokens", content=cont,
                    headers={"x-claude-code-session-id": "5f0c6c1e-session", "content-type": "application/json"})
        post(client, cont)
    assert calls["upstream"][1:5] == [side, cont, cont, cont]  # all four as sent
    assert effort_of(calls["upstream"][5]) == "high"
    assert app.state.shadow.pins.rewrites == 1


def test_a_pin_above_high_is_not_set_on_a_request_that_thinks_between_tools(ehome):
    app, calls = make_app(ehome, mode="apply", code="xhigh", ceiling="max")
    between, plain = continuation("medium", thinking="between_tools"), continuation("medium", thinking="adaptive")
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app)
        post(client, between)
        post(client, plain)
    assert calls["upstream"][1] == between                   # kept: xhigh is rejected with between_tools
    assert effort_of(calls["upstream"][2]) == "xhigh"        # the same session, a request without it


def test_a_pin_of_high_may_be_set_with_between_tools(ehome):
    app, calls = make_app(ehome, mode="apply")  # code -> high
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app)
        post(client, continuation("medium", thinking="between_tools"))
    assert effort_of(calls["upstream"][1]) == "high"


def test_the_ceiling_caps_the_pin(ehome):
    app, calls = make_app(ehome, mode="apply", code="max", ceiling="medium")
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app, first=turn_body(PROMPT, effort="low"))
        post(client, continuation("low"))
    assert effort_of(calls["upstream"][1]) == "medium"
    assert lines(ehome)[0]["effort_pin"]["to"] == "medium"


def test_shadow_mode_never_rewrites(ehome):
    app, calls = make_app(ehome, mode="shadow")
    cont = continuation("medium")
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app)
        post(client, cont)
        health = client.get("/health").json()
    assert calls["upstream"][1] == cont and "effort_apply" not in health and "effort_pin" not in lines(ehome)[0]


def test_a_route_without_effort_pins_nothing_and_the_next_typed_turn_may(ehome):
    app, calls = make_app(ehome, mode="apply", code=None, quick="low", picker_answer="code")
    cont = continuation("medium")
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app)
        post(client, cont)
    assert calls["upstream"][1] == cont and app.state.shadow.pins.pinned == 0


def test_a_change_the_person_makes_themselves_ends_the_pin(ehome):
    app, calls = make_app(ehome, mode="apply")
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app, first=turn_body(PROMPT, effort="medium"))
        post(client, continuation("medium"))                  # rewritten to high
        mine = continuation("low")                            # /effort low: theirs now
        post(client, mine)
        post(client, continuation("medium"))                  # back to the old value: the pin is gone for good
        later = [*HISTORY, {"role": "assistant", "content": [{"type": "text", "text": "done"}]}]
        post(client, turn_body("another typed turn", later, effort="low"))
        drained(app, client)
    assert calls["upstream"][2] == mine and effort_of(calls["upstream"][3]) == "medium"
    assert app.state.shadow.pins.pinned == 1 and app.state.shadow.pins.rewrites == 1


# ------------------------------------------------------------------ failure and safety

def test_a_body_that_cannot_be_parsed_or_rewritten_goes_up_as_it_came(ehome, monkeypatch):
    app, calls = make_app(ehome, mode="apply")
    broken = b'{"output_config": {"effort": "low"} not json'
    cont = continuation("medium")
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app)
        post(client, broken)
        monkeypatch.setattr("trioditis.shadow.apply_pin", lambda *a: (_ for _ in ()).throw(RuntimeError("boom")))
        post(client, cont)
    assert calls["upstream"][1] == broken and calls["upstream"][2] == cont
    assert app.state.shadow.pins.rewrites == 0


LISTED = {"claude-opus-4-5": ("anthropic", ("low", "medium", "high")),
          "claude-sonnet-4-6": ("anthropic", ("low", "medium", "high", "max")),
          "gpt-9": ("openai", ("low",))}


def on_model(model: str, effort="medium") -> bytes:
    return json.dumps({**json.loads(continuation(effort)), "model": model}).encode()


def test_a_pin_above_what_the_requests_model_lists_is_stepped_down_to_a_level_it_lists():
    # A pin is per session and outlives /model: a session pinned at xhigh that moves to a model whose facts entry
    # stops at high would have carried xhigh to it.
    pin = Pin("xhigh", "medium", "reasoning", time.time())
    for model in ("claude-opus-4-5", "claude-sonnet-4-6", "claude-opus-4-5-20251101"):
        out, why = apply_pin(on_model(model), pin, "max", LISTED)
        assert (effort_of(out), why) == ("high", "rewritten"), model
    top = Pin("max", "medium", "reasoning", time.time())
    assert effort_of(apply_pin(on_model("claude-sonnet-4-6"), top, "max", LISTED)[0]) == "max"   # listed: as pinned
    assert effort_of(apply_pin(on_model("claude-opus-4-5"), top, "max", LISTED)[0]) == "high"
    # a model the facts file doesn't list, another provider's entry, no facts file: the pin as it is
    assert effort_of(apply_pin(on_model("claude-new-9"), pin, "max", LISTED)[0]) == "xhigh"
    assert effort_of(apply_pin(on_model("gpt-9"), pin, "max", LISTED)[0]) == "xhigh"
    assert effort_of(apply_pin(on_model("claude-opus-4-5"), pin, "max", {})[0]) == "xhigh"
    assert effort_of(apply_pin(on_model("claude-opus-4-5"), pin, "max")[0]) == "xhigh"
    assert effort_of(apply_pin(json.dumps({**json.loads(continuation()), "model": ["x"]}).encode(), pin, "max", LISTED)[0]) == "xhigh"


def test_a_pin_that_cannot_raise_the_effort_on_this_model_leaves_the_request_as_sent():
    # The pin wants more than the client sent, and the model lists nothing between: never lower it instead.
    pin = Pin("xhigh", "high", "reasoning", time.time())
    assert apply_pin(on_model("claude-opus-4-5", "high"), pin, "max", LISTED) == (None, "not_listed")
    only_low = {"claude-opus-4-5": ("anthropic", ("low",))}
    assert apply_pin(on_model("claude-opus-4-5", "medium"), Pin("high", "medium", "code", 0), "max", only_low) \
        == (None, "not_listed")
    # a pin that lowers the effort still does, to the nearest listed level at or below it
    down = Pin("medium", "high", "writing", 0)
    assert effort_of(apply_pin(on_model("claude-opus-4-5", "high"), down, "max", only_low)[0]) == "low"
    assert apply_pin(on_model("claude-opus-4-5", "high"), Pin("low", "high", "quick", 0), "max",
                     {"claude-opus-4-5": ("anthropic", ("medium", "high"))}) == (None, "not_listed")


def test_the_gate_steps_a_pin_down_by_the_facts_levels(ehome):
    app, calls = make_app(ehome, mode="apply")
    app.state.shadow.levels = {"claude-opus-5-5": ("anthropic", ("low", "medium"))}  # the pin is high (route code)
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app, turn_body(PROMPT, effort="low"))
        post(client, continuation("low"))
    assert effort_of(calls["upstream"][1]) == "medium" and app.state.shadow.pins.rewrites == 1


def test_apply_pin_reasons():
    pin = Pin("high", "medium", "code", time.time())
    body = json.loads(continuation("medium"))
    out, why = apply_pin(json.dumps(body).encode(), pin, "xhigh")
    assert why == "rewritten" and effort_of(out) == "high"
    assert apply_pin(continuation("high"), pin, "xhigh") == (None, "released")      # not what the pin saw
    same = Pin("medium", "medium", "code", 0)
    assert apply_pin(continuation("medium"), same, "xhigh") == (None, "same")
    assert apply_pin(continuation(effort=None), pin, "xhigh") == (None, "no_effort")
    assert apply_pin(continuation(tools=False), pin, "xhigh") == (None, "not_main")
    assert apply_pin(b"[1, 2]", pin, "xhigh") == (None, "not_main")
    assert apply_pin(b"{nope", pin, "xhigh") == (None, "error")
    assert apply_pin(continuation("medium", thinking="between_tools"), Pin("xhigh", "medium", "r", 0), "xhigh") \
        == (None, "between_tools")
    unseen = Pin("high", None, "code", 0)  # the client sent no effort on the triggering turn, one later
    assert apply_pin(continuation("low"), unseen, "xhigh")[1] == "rewritten"


def test_the_rewrite_keeps_non_ascii_text_as_text():
    body = {"model": "m", "tools": [{"name": "t"}], "output_config": {"effort": "low"},
            "messages": [{"role": "user", "content": [{"type": "text", "text": "Привет, Beograd: čćž ✓ \U0001F600"}]}]}
    out, why = apply_pin(json.dumps(body, ensure_ascii=False).encode(), Pin("high", "low", "code", 0), "xhigh")
    assert why == "rewritten" and "Привет, Beograd: čćž ✓ \U0001F600".encode() in out
    assert json.loads(out)["messages"] == body["messages"]


# ------------------------------------------------------------------ bounds and expiry

def test_pins_expire_with_the_session_ttl_and_are_bounded():
    pins = Pins()
    pins.set("a", Pin("high", None, "code", 1000.0))
    assert pins.get("a", 1800, now=2000.0) is not None       # used at 2000: the clock restarts
    assert pins.get("a", 1800, now=2000.0 + 1801) is None     # idle past the ttl: gone
    assert pins.get("a", 1800, now=2000.0 + 1802) is None
    for i in range(PINS_MAX + 5):
        pins.set(f"s{i}", Pin("low", None, "quick", 0.0))
    assert len(pins.pins) == PINS_MAX and "s0" not in pins.pins and f"s{PINS_MAX + 4}" in pins.pins
    for i in range(PINS_MAX + 5):
        pins.release(f"r{i}")
    assert len(pins.released) == PINS_MAX


def test_an_expired_pin_is_replaced_at_the_next_typed_turn(ehome):
    app, calls = make_app(ehome, mode="apply", limits={"session_ttl_s": 1})
    cont = continuation("medium")
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app)
        time.sleep(1.2)
        post(client, cont)                                   # idle past the ttl: not rewritten
        later = [*HISTORY, {"role": "assistant", "content": [{"type": "text", "text": "done"}]}]
        post(client, turn_body("another typed python turn", later))
        drained(app, client)
        post(client, cont)
    assert calls["upstream"][1] == cont and effort_of(calls["upstream"][-1]) == "high"
    assert app.state.shadow.pins.pinned == 2


def test_config_still_rejects_a_bad_mode():
    with pytest.raises(ConfigError, match="effort.claude_code"):
        parse_config({**json.loads(json.dumps(BASE)), "effort": {"claude_code": "always"}})


# ------------------------------------------------------------------ the cost of the rewrite

def synthetic_body(megabytes: float) -> bytes:
    """A conversation shaped like Claude Code's: many text and tool-result blocks, tool definitions, non-ASCII text."""
    block = ("Привет, Beograd: the quick brown fox jumps over the lazy dog, again and again. " * 60)[:4000]
    msgs, size = [], 0
    while size < megabytes * 1_000_000:
        msgs.append({"role": "user", "content": [{"type": "text", "text": block}]})
        msgs.append({"role": "assistant", "content": [{"type": "tool_use", "id": f"t{len(msgs)}", "name": "Bash",
                                                       "input": {"command": "ls -la"}}]})
        msgs.append({"role": "user", "content": [{"type": "tool_result", "tool_use_id": f"t{len(msgs) - 1}",
                                                  "content": block}]})
        size += 2 * len(block.encode()) + 300
    tools = [{"name": f"tool{i}", "description": "does a thing " * 30,
              "input_schema": {"type": "object", "properties": {"a": {"type": "string"}}}} for i in range(40)]
    return json.dumps({"model": "claude-opus-5-5", "max_tokens": 32000, "stream": True, "tools": tools,
                       "thinking": {"type": "adaptive"}, "output_config": {"effort": "medium"},
                       "messages": msgs}, ensure_ascii=False, separators=(",", ":")).encode()


@pytest.mark.parametrize("megabytes", [1, 5])
def test_the_rewrite_of_a_large_body_is_correct_and_bounded(megabytes):
    raw = synthetic_body(megabytes)
    assert len(raw) >= megabytes * 990_000
    pin = Pin("high", "medium", "code", time.time())
    shadow = Shadow(None, lambda: parse_config({**json.loads(json.dumps(BASE)),
                                                "effort": {"claude_code": "apply"}}), None, None, lambda *a: None)
    shadow.pins.set("s", pin)

    async def once():
        t = time.perf_counter()
        out = await shadow.rewrite({"x-claude-code-session-id": "s"}, raw)
        return out, time.perf_counter() - t

    out, took = asyncio.run(once())
    assert effort_of(out) == "high" and json.loads(out)["messages"] == json.loads(raw)["messages"]
    assert took < 3.0, f"{megabytes} MB took {took:.2f} s"  # a generous ceiling for a slow CI machine


def test_claude_codes_prompt_suggestion_goes_as_sent_and_keeps_the_pin(ehome):
    # The suggestion request often carries a lower effort than the session's: that is Claude Code's choice, not a
    # change the person made, so it must neither be rewritten nor end the pin.
    from tests.test_effort import SUGGESTION
    app, calls = make_app(ehome, mode="apply")
    done = [*HISTORY, {"role": "assistant", "content": [{"type": "text", "text": "done"}]}]
    suggestion = turn_body(SUGGESTION, done, effort="low")
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app, first=turn_body(PROMPT, effort="medium"))
        post(client, suggestion)
        post(client, continuation("medium"))
        drained(app, client)
    assert calls["upstream"][1] == suggestion and effort_of(calls["upstream"][2]) == "high"
    assert app.state.shadow.pins.pinned == 1 and app.state.shadow.pins.rewrites == 1
    assert apply_pin(suggestion, Pin("high", "medium", "code", 0), "xhigh") == (None, "side_request")
    assert len(lines(ehome)) == 1


@pytest.mark.parametrize("text", ["go", "Proceed.", "yes, go ahead", "ok do it", "keep going please", "давай дальше",
                                  "ajde nastavi", "👍 go"])
def test_short_continuations(text):
    assert is_short_continuation(text)


@pytest.mark.parametrize("text", ["yes, build the short-continuation rule", "fix it", "run the tests", "go 2",
                                  "continue the refactor in router.py", "", "go go go go go go go"])
def test_prompts_that_name_the_work_are_not_short_continuations(text):
    assert not is_short_continuation(text)


def test_a_short_continuation_never_pins_and_the_next_real_turn_does(ehome):
    # First oversight run, 5 Dec: picks on "go"-like turns were low or medium, and 26-36 minutes of work followed.
    # After /clear such a turn is often the session's first, so the pin waits for a turn that names the work.
    app, calls = make_app(ehome, mode="apply")
    done = [*HISTORY, {"role": "assistant", "content": [{"type": "text", "text": "done"}]}]
    with TestClient(app, base_url=LOCAL) as client:
        pinned_session(client, app, first=turn_body("proceed", effort="medium"))
        post(client, continuation("medium"))                  # no pin yet: as sent
        pinned_session(client, app, first=turn_body(PROMPT, done, effort="medium"))
        post(client, continuation("medium"))                  # pinned by the real turn
    assert calls["upstream"][1] == continuation("medium") and effort_of(calls["upstream"][3]) == "high"
    go, real = lines(ehome)
    assert go["short_continuation"] is True and go["effort_pin_skipped"] == "short_continuation"
    assert "effort_pin" not in go and go["turn"] == "first"
    assert real["short_continuation"] is False and real["effort_pin"]["to"] == "high"
    assert app.state.shadow.pins.pinned == 1
