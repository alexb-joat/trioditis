# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Effort routing for Claude Code (trioditis/effort.py, shadow.py, evallog.py): config, shadow picks, the table."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.test_gate import SSE, TOKEN, sse_response
from tests.test_route_picker import reply
from tests.test_shadow import PROMPT, TOOLS, cc_body, drained, lines, post
from tests.test_trioditis import BASE
from trioditis.app import create_app
from trioditis.config import ConfigError, parse_config
from trioditis.evallog import effort_table, format_report, read_log, read_shadow, summarise
from trioditis.security import fingerprint
from trioditis.shadow import Shadow
from trioditis_metrics import BudgetCaps, BudgetGuard, MetricsDB, Prices


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    monkeypatch.delenv("TRIODITIS_GATE_UPSTREAM", raising=False)
    return tmp_path


def raw_config(mode="shadow", ceiling=None, picker=True, code="high", quick="low", **over) -> dict:
    raw = json.loads(json.dumps(BASE))
    raw["routes"]["code"].update(description="Writing or debugging code", tool_keywords=["edit_file"])
    raw["routes"]["quick"]["description"] = "Short questions"
    if code:
        raw["routes"]["code"]["effort"] = code
    if quick:
        raw["routes"]["quick"]["effort"] = quick
    if picker:
        raw["route_picker"] = {"provider": "local", "model": "qwen2.5-coder:7b", "timeout_ms": 2000,
                               "shadow_claude_code": True}
    if mode:
        raw["effort"] = {"claude_code": mode, **({"ceiling": ceiling} if ceiling else {})}
    raw.update(over)
    return raw


def make_app(home: Path, *, picker_answer="code", **kw):
    calls = {"picker": 0, "upstream": []}

    async def handler(req: httpx.Request):
        if req.url.host == "localhost":
            if req.url.path != "/v1/chat/completions":
                return httpx.Response(404)
            calls["picker"] += 1
            return reply(picker_answer)
        calls["upstream"].append(req.content)
        return sse_response()

    c = parse_config({**raw_config(**kw), "logging": {"path": str(home / "logs" / "decisions.jsonl")}})
    metrics = MetricsDB(home / "metrics.db")
    app = create_app(c, transport=httpx.MockTransport(handler), metrics=metrics,
                     budget=BudgetGuard(metrics, BudgetCaps()), prices=Prices(home / "prices.json"),
                     hardware_file=home / "hardware.json", accounts_file=home / "accounts.json")
    return app, calls


def turn_body(text, history=(), effort="medium", thinking=None, tools=TOOLS) -> bytes:
    """A request whose last message is `text` typed by the person, after `history` (messages as dicts)."""
    msgs = [*history, {"role": "user", "content": [{"type": "text", "text": text}]}]
    b = {"model": "claude-opus-5-5", "max_tokens": 32, "stream": True, "messages": msgs, "tools": tools}
    if effort:
        b["output_config"] = {"effort": effort}
    if thinking:
        b["thinking"] = {"type": thinking}
    return json.dumps(b).encode()


def tool_round(use_id, is_error=False):
    return [{"role": "assistant", "content": [{"type": "tool_use", "id": use_id, "name": "Bash", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": use_id, "content": "x",
                                          **({"is_error": True} if is_error else {})}]}]


# ------------------------------------------------------------------ config

def test_defaults_are_off_and_xhigh():
    c = parse_config(raw_config(mode=None))
    assert c.effort.claude_code == "off" and c.effort.ceiling == "xhigh"
    assert c.routes["code"].effort == "high" and parse_config(raw_config(mode=None, code=None)).routes["code"].effort is None


def test_a_bad_route_effort_names_the_key_the_value_and_the_allowed_values():
    with pytest.raises(ConfigError) as e:
        parse_config(raw_config(code="extreme"))
    msg = str(e.value)
    assert "routes.code.effort" in msg and "'extreme'" in msg and "low, medium, high, xhigh, max" in msg
    with pytest.raises(ConfigError, match="routes.code.effort"):
        parse_config(raw_config(code=5))


def test_the_effort_section_is_strict():
    for bad in ({"claude_code": "maybe"}, {"ceiling": "ultra"}, {"claude_code": True}, {"claude_cde": "shadow"}, "shadow"):
        with pytest.raises(ConfigError, match="effort"):
            parse_config(raw_config(mode=None, effort=bad))
    with pytest.raises(ConfigError, match=r"effort.ceiling must be one of low, medium, high, xhigh, max \(got 'ultra'\)"):
        parse_config(raw_config(mode=None, effort={"ceiling": "ultra"}))
    with pytest.raises(ConfigError, match=r"effort.claude_code must be one of off, shadow, apply \(got 'maybe'\)"):
        parse_config(raw_config(mode=None, effort={"claude_code": "maybe"}))


def test_an_unquoted_off_is_read_as_off():
    assert parse_config(raw_config(mode=None, effort={"claude_code": False})).effort.claude_code == "off"


def test_a_warning_when_the_shadow_it_runs_with_is_not_on():
    c = parse_config(raw_config(picker=False))
    assert any("route_picker.shadow_claude_code" in w for w in c.warnings)
    assert not parse_config(raw_config()).warnings
    assert not parse_config(raw_config(mode=None, picker=False)).warnings


# ------------------------------------------------------------------ shadow picks, every typed turn

def test_every_typed_turn_gets_a_line_with_the_effort_fields(home):
    app, calls = make_app(home)
    first = turn_body(PROMPT)
    second_history = [{"role": "user", "content": [{"type": "text", "text": PROMPT}]},
                      {"role": "assistant", "content": [{"type": "text", "text": "done"}]}]
    second = turn_body("hello there", second_history, effort="high", thinking="between_tools")
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        assert post(client, first).content == b"".join(SSE)
        drained(app, client)
        post(client, second)
        drained(app, client)
    assert calls["upstream"] == [first, second]  # no request changed
    a, b = lines(home)
    assert a["turn"] == "first" and b["turn"] == "later"
    assert a["effort_sent"] == "medium" and b["effort_sent"] == "high" and b["thinking_type"] == "between_tools"
    assert a["body_bytes"] == len(first) and b["body_bytes"] == len(second)
    assert a["prompt_fp"] != b["prompt_fp"] and a["session_fp"] == b["session_fp"]
    assert a["router_route"] == "code" and a["effort_pick"] == {"router": "high", "picker": "high", "final": "high"}
    assert a["tool_calls"] == 0 and a["tool_errors"] == 0
    steps = [s["step"] for s in a["effort_steps"]]
    assert steps == ["router", "picker", "chosen", "route_effort", "ceiling", "final"]
    assert a["effort_steps"][1]["route"] == "code" and a["effort_steps"][1]["ms"] is not None
    assert a["effort_steps"][2] == {"step": "chosen", "route": "code", "by": "picker"}
    assert a["effort_steps"][5] == {"step": "final", "effort": "high"}


def test_a_first_request_that_ends_with_a_system_message_is_still_the_first_typed_turn(home):
    # Captured 5 Dec from `claude -p "go"` (Claude Code 2.1.337): messages = [user (reminders + typed text), system
    # ("# Environment ...")]. messages[-1] is the system message, so no session's first turn was logged for a day.
    app, calls = make_app(home)
    body = json.loads(turn_body("go"))
    body["messages"].append({"role": "system", "content": [{"type": "text", "text": "# Environment\nYou have been invoked"}]})
    raw = json.dumps(body).encode()
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        post(client, raw)
        drained(app, client)
    assert calls["upstream"] == [raw]
    [rec] = lines(home)
    assert rec["turn"] == "first" and rec["messages"] == 2 and rec["short_continuation"] is True
    assert rec["tool_calls"] == 0 and rec["tool_errors"] == 0


def test_tool_continuations_side_calls_and_retries_are_not_typed_turns(home):
    app, calls = make_app(home)
    typed = turn_body(PROMPT)
    cont_history = [{"role": "user", "content": [{"type": "text", "text": PROMPT}]}, *tool_round("t1")]
    cont = json.dumps({"model": "m", "tools": TOOLS, "messages": cont_history}).encode()
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        post(client, turn_body("write a title", tools=None))   # a side call: no tools
        post(client, cont)                                       # a tool-result continuation
        post(client, typed, **{"x-claude-code-agent-id": "a1"})  # a subagent
        post(client, typed)
        post(client, typed)                                      # Claude Code's retry of the same request
        drained(app, client)
    [rec] = lines(home)
    assert rec["turn"] == "first" and calls["picker"] == 1


def test_a_tool_result_with_claude_codes_own_text_beside_it_is_not_a_typed_turn(home):
    # Seen live 4 Dec: after ToolSearch, Claude Code sends the tool result plus a text block "Tool loaded."
    # in the same user message. That text is Claude Code's, not the person's, and must not pick (or pin) an effort.
    app, calls = make_app(home)
    loaded = [{"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "ToolSearch", "input": {}}]},
              {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "x"},
                                           {"type": "text", "text": "Tool loaded."}]}]
    hist = [{"role": "user", "content": [{"type": "text", "text": PROMPT}]}, *loaded]
    cont = json.dumps({"model": "m", "tools": TOOLS, "messages": hist}).encode()
    later = turn_body("thanks, now the docs", [*hist, *tool_round("t2", is_error=True),
                                               {"role": "assistant", "content": [{"type": "text", "text": "done"}]}])
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        post(client, cont)
        post(client, later)
        drained(app, client)
    [rec] = lines(home)
    # only the typed turn, and its context runs back past the "Tool loaded." message to the typed prompt
    assert rec["prompt_fp"] != fingerprint("Tool loaded.", kind="prompt")
    assert rec["tool_calls"] == 2 and rec["tool_errors"] == 1 and calls["picker"] == 1


def test_a_subagents_hand_back_is_not_a_typed_turn(home):
    # Seen live 4 Dec: Claude Code passes a background subagent's report on as a user message of its own.
    app, calls = make_app(home)
    back = ('Another Claude session sent a message: <agent-message from="a2261f9bf4cb51759">\n'
            "[Subagent hand-back] The research on four contacts is done.\n</agent-message>")
    hist = [{"role": "user", "content": [{"type": "text", "text": PROMPT}]},
            {"role": "assistant", "content": [{"type": "text", "text": "started two agents"}]}]
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        post(client, turn_body(back, hist))
        drained(app, client)
    assert lines(home) == [] and calls["picker"] == 0


def test_context_since_the_previous_typed_turn_is_counted(home):
    app, _ = make_app(home)
    hist = [{"role": "user", "content": [{"type": "text", "text": PROMPT}]},
            *tool_round("t1"), *tool_round("t2", is_error=True), *tool_round("t3", is_error=True),
            {"role": "assistant", "content": [{"type": "text", "text": "I fixed it"}]}]
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        post(client, turn_body("no, that is still broken", hist))
        drained(app, client)
    [rec] = lines(home)
    # a restart left this session unseen and the history has an assistant message: a later turn, not a first one
    assert rec["turn"] == "later" and rec["tool_calls"] == 3 and rec["tool_errors"] == 2


def test_the_ceiling_caps_the_pick_and_the_trace_says_so(home):
    app, _ = make_app(home, code="max", ceiling="medium")
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        post(client, turn_body(PROMPT))
        drained(app, client)
    [rec] = lines(home)
    assert rec["effort_pick"]["final"] == "medium" and rec["effort_pick"]["picker"] == "medium"
    ceil = next(s for s in rec["effort_steps"] if s["step"] == "ceiling")
    assert ceil == {"step": "ceiling", "ceiling": "medium", "capped": True}
    assert next(s for s in rec["effort_steps"] if s["step"] == "route_effort")["effort"] == "max"


def test_a_route_without_effort_gives_no_pick_and_the_router_route_stands_in_for_a_silent_picker(home):
    app, _ = make_app(home, code=None, picker_answer="banana")
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        post(client, turn_body(PROMPT, effort=None))
        drained(app, client)
    [rec] = lines(home)
    assert rec["effort_sent"] is None and rec["effort_pick"] == {"router": None, "picker": None, "final": None}
    assert next(s for s in rec["effort_steps"] if s["step"] == "chosen")["by"] == "router"


def test_the_lines_carry_no_prompt_text(home):
    marker = "zebra-marker-4417"
    app, _ = make_app(home)
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        post(client, turn_body(f"fix the python bug {marker}"))
        drained(app, client)
    raw = (home / "logs" / "shadow.jsonl").read_text()
    assert marker not in raw and "python bug" not in raw and TOKEN not in raw


def test_with_effort_off_only_first_turns_are_logged_and_the_line_is_as_before(home):
    app, _ = make_app(home, mode=None)
    hist = [{"role": "user", "content": [{"type": "text", "text": PROMPT}]},
            {"role": "assistant", "content": [{"type": "text", "text": "done"}]}]
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        post(client, turn_body(PROMPT))
        post(client, turn_body("a second typed turn", hist))
        drained(app, client)
    [rec] = lines(home)
    assert "turn" not in rec and "effort_pick" not in rec and "effort_sent" not in rec


def test_a_mid_task_unseen_session_with_effort_off_stays_unlogged(home):
    app, _ = make_app(home, mode=None)
    hist = [{"role": "user", "content": [{"type": "text", "text": PROMPT}]},
            {"role": "assistant", "content": [{"type": "text", "text": "done"}]}]
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        post(client, turn_body("later turn", hist))
        post(client, cc_body())
        drained(app, client)
    assert lines(home) == []


def test_seen_and_turn_sets_are_bounded(home, monkeypatch):
    monkeypatch.setattr("trioditis.shadow.SEEN_MAX", 3)
    app, _ = make_app(home)
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        for i in range(8):
            post(client, turn_body(f"fix python bug number {i}"))
            drained(app, client)
    sh: Shadow = app.state.shadow
    assert len(sh.turns) == 3 and len(sh.seen) <= 3 and len(lines(home)) == 8


# ------------------------------------------------------------------ eval-routes --log

def _shadow_line(turn, sent, final, route="code", session="s1"):
    return {"shadow": True, "ts": "2026-12-04T10:00:00+0100", "router_route": route, "turn": turn,
            "session_fp": session, "effort_sent": sent, "effort_pick": {"router": final, "picker": final, "final": final},
            "route_picker": {"model": "m", "instruction": 1, "outcome": "chose", "route": route, "ms": 900}}


def test_route_counts_stay_on_first_turns_and_the_effort_table_reads_every_turn(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    rows = [_shadow_line("first", "medium", "high"), _shadow_line("later", "medium", "high"),
            _shadow_line("later", "high", "high", session="s2"), _shadow_line("later", None, "low", "quick", "s2"),
            _shadow_line("later", "high", None, "quick", "s2"),
            {"shadow": True, "router_route": "quick",  # an older line, from before effort routing
             "route_picker": {"model": "m", "instruction": 1, "outcome": "chose", "route": "quick", "ms": 800}}]
    (logs / "shadow.jsonl").write_text("".join(json.dumps(x) + "\n" for x in rows))
    (logs / "decisions.jsonl").write_text("")
    data = read_log(logs / "decisions.jsonl")
    read_shadow(data, logs / "decisions.jsonl")
    assert data.shadow == 2 and len(data.records) == 2 and data.later == 4 and len(data.effort_rows) == 5
    again = read_log(logs / "shadow.jsonl")  # `--log shadow.jsonl` names the shadow log itself: read once
    read_shadow(again, logs / "shadow.jsonl")
    assert again.shadow == 2 and again.later == 4 and len(again.effort_rows) == 5
    s = summarise(parse_config(raw_config()), data.records, Prices(tmp_path / "prices.json"), data.served)
    assert s.n == 2 and s.chose == 2  # the first-turn figure and the old line; the later turns are not in it
    pairs, sessions = effort_table(data.effort_rows)
    assert sessions == 2
    assert pairs[("medium", "high")] == 2 and pairs[("high", "high")] == 1 and pairs[(None, "low")] == 1
    assert pairs[("high", None)] == 1
    report = "\n".join(format_report(data, s, "config.yaml", "2026-12-04", True))
    assert "n = 5 typed turns in 2 sessions" in report
    assert "medium -> high" in report and "default -> low" in report and "high -> none" in report
    assert "Pick differs from what was sent: 2/3 = 66.7%" in report  # both known: 3 turns, 2 differ (medium -> high)
    assert "higher in 2, lower in 0" in report
    assert "4 of these lines are later turns" in report


def test_a_log_with_no_effort_lines_prints_no_effort_section(tmp_path):
    logs = tmp_path / "logs"
    logs.mkdir()
    rec = {"shadow": True, "router_route": "code",
           "route_picker": {"model": "m", "instruction": 1, "outcome": "chose", "route": "code", "ms": 900}}
    (logs / "shadow.jsonl").write_text(json.dumps(rec) + "\n")
    data = read_log(logs / "shadow.jsonl")
    s = summarise(parse_config(raw_config()), data.records, Prices(tmp_path / "prices.json"), data.served)
    assert "Effort:" not in "\n".join(format_report(data, s, "config.yaml", "2026-12-04", True))


SUGGESTION = ("[SUGGESTION MODE: Suggest what the user might naturally type next into Claude Code.]\n\n"
              "FIRST: Look at the user's recent messages and original request.")


def test_claude_codes_prompt_suggestion_is_not_a_typed_turn(home):
    # Seen live 5 Dec (24 of 41 lines): a few seconds after each turn ends, Claude Code sends the whole conversation
    # plus a fixed "[SUGGESTION MODE: ...]" user message, often at a lower effort, with no agent header.
    app, calls = make_app(home)
    hist = [{"role": "user", "content": [{"type": "text", "text": PROMPT}]},
            {"role": "assistant", "content": [{"type": "text", "text": "done"}]}]
    with TestClient(app, base_url="http://127.0.0.1:8787") as client:
        post(client, turn_body(SUGGESTION, hist))
        post(client, turn_body("<system-reminder>r</system-reminder>" + SUGGESTION, hist))
        # the recap after time away, and WebSearch's own one-message request (both checked in Claude Code 2.1.337)
        post(client, turn_body("The user stepped away and is coming back. Recap in under 40 words.", hist))
        post(client, turn_body("Perform a web search for the query: databricks recruiter", (),
                               tools=[{"type": "web_search_20250305", "name": "web_search"}]))
        drained(app, client)
    assert lines(home) == [] and calls["picker"] == 0


def test_the_pick_follows_the_router_when_an_adopted_setting_has_the_router_serve(home):
    from trioditis.effort import decide
    cfg = parse_config(raw_config())
    info = {"outcome": "chose", "route": "quick", "ms": 5, "served": "router"}
    pick, steps, chosen = decide(cfg, "code", info)
    assert chosen == "code" and pick == {"router": "high", "picker": "low", "final": "high"}
    assert {"step": "chosen", "route": "code", "by": "router"} in steps
