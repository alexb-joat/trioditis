# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""`trioditis oversee` (trioditis/oversee.py): the join to transcripts, the cases, the judge, the cursor."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import subprocess
import time

import httpx
import pytest

from tests.test_effort import raw_config
from trioditis.__main__ import build_parser
from trioditis.config import parse_config
from trioditis.oversee import (
    CASES_PER_CALL,
    JudgeError,
    claude_judge,
    clean_reason,
    ollama_judge,
    read_transcript,
    run,
)
from trioditis.security import fingerprint

T0 = 1_780_000_000.0
NOW = T0 + 86_400  # a day later: every session is quiet


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "hl"))
    (tmp_path / "logs").mkdir()
    (tmp_path / "claude" / "projects" / "proj").mkdir(parents=True)
    cfg = parse_config({**raw_config(), "logging": {"path": str(tmp_path / "logs" / "decisions.jsonl")}})
    return tmp_path, cfg


def iso(t: float) -> str:
    return dt.datetime.fromtimestamp(t, dt.UTC).isoformat().replace("+00:00", "Z")


def user(t, text, **extra):
    return {"type": "user", "timestamp": iso(t), "message": {"role": "user", "content": [{"type": "text", "text": text}]},
            **extra}


def result(t, is_error=False):
    return {"type": "user", "timestamp": iso(t), "message": {"role": "user", "content": [
        {"type": "tool_result", "tool_use_id": "x", "content": "out", **({"is_error": True} if is_error else {})}]}}


def assistant(t, mid, out, tool_ids=()):
    return {"type": "assistant", "timestamp": iso(t), "message": {
        "id": mid, "role": "assistant", "model": "claude-opus-5-5", "usage": {"output_tokens": out},
        "content": [{"type": "text", "text": "ok"}] + [{"type": "tool_use", "id": i, "name": "Bash", "input": {}}
                                                       for i in tool_ids]}}


def write_transcript(root, sid, events):
    p = root / "claude" / "projects" / "proj" / f"{sid}.jsonl"
    p.write_text("".join(json.dumps(e) + "\n" for e in events))
    return p


def shadow_line(sid, text, t, *, sent="medium", pick="high", messages=1, how="fp", turn="first"):
    return {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t)), "shadow": True, "source": "claude-code",
            "router_route": "code", "turn": turn, "messages": messages, "session_fp": fingerprint(sid, kind="session"),
            "prompt_fp": fingerprint(text, kind="prompt") if how == "fp" else "0" * 16,
            "effort_sent": sent, "effort_pick": {"router": pick, "picker": pick, "final": pick},
            "effort_steps": [{"step": "chosen", "route": "code", "by": "picker"}, {"step": "final", "effort": pick}],
            "route_picker": {"outcome": "chose", "route": "code", "ms": 500}}


def write_shadow(root, lines):
    (root / "logs" / "shadow.jsonl").write_text("".join(json.dumps(x) + "\n" for x in lines))


def args(root, **kw):
    base = dict(log=None, judge="claude", max_calls=6, timeout=5.0, dry_run=False, claude_home=str(root / "claude"))
    return argparse.Namespace(**{**base, **kw})


class Fake:
    """A judge that records its calls and answers high for every case."""

    def __init__(self, effort="high", reason="a normal fix with some retries", fail=False):
        self.calls, self.effort, self.reason, self.fail = [], effort, reason, fail

    def __call__(self, cases):
        self.calls.append(cases)
        if self.fail:
            raise JudgeError("the judge was down")
        return [{"id": c["id"], "effort": self.effort, "reason": self.reason} for c in cases]


def oversight(root):
    p = root / "logs" / "oversight.jsonl"
    return [json.loads(x) for x in p.read_text().splitlines()] if p.exists() else []


PROMPT = "fix the failing python test in the parser"
NEXT = "no, that is still broken, look at the second case again"


def one_session(root, sid="sess-1", text=PROMPT, nxt=NEXT):
    ev = [user(T0, text), assistant(T0 + 5, "m1", 40, ["u1", "u2"]), assistant(T0 + 6, "m1", 55, ["u1", "u2"]),
          result(T0 + 10, is_error=True), result(T0 + 12), assistant(T0 + 120, "m2", 100)]
    if nxt:
        ev += [user(T0 + 300, nxt), assistant(T0 + 310, "m3", 10)]
    return write_transcript(root, sid, ev)


# ------------------------------------------------------------------ the join and the case

def test_a_turn_is_joined_by_prompt_hash_and_the_case_says_what_followed(env, capsys):
    root, cfg = env
    one_session(root)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0 + 2)])
    judge = Fake()
    assert run(cfg, args(root), judge=judge, now=NOW) == 0
    [[case]] = judge.calls
    assert case["prompt"] == PROMPT and case["next_message"] == NEXT and case["effort_sent"] == "medium"
    assert case["followed_by"] == {"tool_calls": 2, "tool_errors": 1, "output_tokens": 155 + 0, "minutes": 2.0}
    assert case["trioditis"]["pick"] == "high" and case["trioditis"]["route"] == "code"
    [rec] = oversight(root)
    assert rec["joined"] == "fp" and rec["effort_judge"] == "high" and rec["agree_pick"] is True
    assert rec["agree_sent"] is False and rec["effort_sent"] == "medium" and rec["judge"] == "claude"
    out = capsys.readouterr().out
    assert "by prompt hash 1, by time 0, not at all 0" in out and "equals the pick: 1/1" in out


def test_a_line_whose_hash_matches_nothing_falls_back_to_the_nearest_earlier_message_in_time(env, capsys):
    root, cfg = env
    one_session(root)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0 + 2, how="time"),
                        shadow_line("sess-1", PROMPT, T0 + 5000, how="time", messages=9)])  # 80 minutes after: too far
    judge = Fake()
    run(cfg, args(root), judge=judge, now=NOW)
    assert [r["joined"] for r in oversight(root)] == ["time"]
    assert "by prompt hash 0, by time 1, not at all 1" in capsys.readouterr().out


def test_a_time_join_never_takes_a_message_another_line_joined_by_hash(env, capsys):
    # Seen live 4 Dec: a request Claude Code sent right after a turn ended matched no typed message, and the time
    # join would have judged the typed turn a second time with that request's numbers.
    root, cfg = env
    one_session(root, nxt=None)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0 + 2),
                        shadow_line("sess-1", "not typed by anyone", T0 + 200, how="time", messages=9)])
    judge = Fake()
    run(cfg, args(root), judge=judge, now=NOW)
    assert [r["joined"] for r in oversight(root)] == ["fp"]
    assert "by prompt hash 1, by time 0, not at all 1" in capsys.readouterr().out


def test_a_session_without_a_transcript_joins_nothing_and_stays_pending(env, capsys):
    root, cfg = env
    write_shadow(root, [shadow_line("ghost", PROMPT, NOW - 3600)])
    judge = Fake()
    run(cfg, args(root), judge=judge, now=NOW)
    assert judge.calls == [] and oversight(root) == []
    assert "not at all 1 (1 with no transcript" in capsys.readouterr().out
    assert not (root / "logs" / "oversight.cursor.json").exists()


def test_a_line_that_joined_nothing_for_a_week_is_dropped_from_the_pending_list(env, capsys):
    root, cfg = env
    write_shadow(root, [shadow_line("ghost", PROMPT, NOW - 8 * 86_400)])
    run(cfg, args(root), judge=Fake(), now=NOW)
    capsys.readouterr()
    run(cfg, args(root), judge=Fake(), now=NOW)
    assert "1 reviewed already, 0 pending" in capsys.readouterr().out


def test_the_prompt_and_the_next_message_are_cut(env):
    root, cfg = env
    long = "python " + "x" * 5000
    one_session(root, text=long, nxt="y" * 900)
    write_shadow(root, [shadow_line("sess-1", long, T0 + 1)])
    judge = Fake()
    run(cfg, args(root), judge=judge, now=NOW)
    case = judge.calls[0][0]
    assert len(case["prompt"]) == 2000 and case["prompt_chars"] == len(long) and len(case["next_message"]) == 300


def test_a_turn_still_open_waits_and_is_judged_once_the_session_is_quiet(env, capsys):
    root, cfg = env
    one_session(root, nxt=None)  # no next message: the outcome is not known while the session may still run
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0 + 2)])
    judge = Fake()
    run(cfg, args(root), judge=judge, now=T0 + 200)
    assert judge.calls == [] and "1 turns are still open" in capsys.readouterr().out
    run(cfg, args(root), judge=judge, now=T0 + 120 + 601)
    assert len(judge.calls) == 1 and judge.calls[0][0]["next_message"] is None


def test_transcript_reading_skips_subagent_meta_and_compaction_lines(env):
    root, _ = env
    p = write_transcript(root, "s", [
        user(T0, PROMPT), user(T0 + 1, "meta text from a skill", isMeta=True),
        user(T0 + 2, "a subagent's prompt", isSidechain=True), user(T0 + 3, "summary of the earlier chat",
                                                                    isCompactSummary=True),
        user(T0 + 4, "<system-reminder>x</system-reminder>"), assistant(T0 + 5, "m", 7)])
    [turn] = read_transcript(p)
    assert turn.text == PROMPT and turn.followed()["output_tokens"] == 7


def test_a_tool_result_with_claude_codes_own_text_beside_it_is_not_a_turn(env):
    root, _ = env
    loaded = result(T0 + 2, is_error=True)
    loaded["message"]["content"].append({"type": "text", "text": "Tool loaded."})
    p = write_transcript(root, "s", [user(T0, PROMPT), assistant(T0 + 1, "m1", 5, ["t1"]), loaded,
                                     assistant(T0 + 3, "m2", 7)])
    [turn] = read_transcript(p)
    assert turn.text == PROMPT and turn.followed()["output_tokens"] == 12 and turn.errors == 1


def test_a_subagents_hand_back_is_not_a_turn(env):
    root, _ = env
    back = 'Another Claude session sent a message: <agent-message from="a2261f9">\n[Subagent hand-back] done\n</agent-message>'
    p = write_transcript(root, "s", [user(T0, PROMPT), assistant(T0 + 1, "m1", 5), user(T0 + 2, back),
                                     assistant(T0 + 3, "m2", 7)])
    [turn] = read_transcript(p)
    assert turn.text == PROMPT and turn.followed()["output_tokens"] == 12


# ------------------------------------------------------------------ what is written

def test_oversight_lines_hold_no_prompt_text_and_are_private(env):
    root, cfg = env
    one_session(root)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0 + 2)])
    run(cfg, args(root), judge=Fake(reason="  ".join(["word"] * 40)), now=NOW)
    raw = (root / "logs" / "oversight.jsonl").read_text()
    assert "failing" not in raw and "parser" not in raw and "still broken" not in raw
    [rec] = oversight(root)
    assert len(rec["reason"].split()) == 20
    if os.name == "posix":
        assert (root / "logs" / "oversight.jsonl").stat().st_mode & 0o777 == 0o600
        assert (root / "logs" / "oversight.cursor.json").stat().st_mode & 0o777 == 0o600


def test_a_reason_that_quotes_the_prompt_is_dropped():
    assert clean_reason("the user asked to fix the failing python test so it needs more", PROMPT) == ""
    assert clean_reason("a routine bug fix with retries", PROMPT) == "a routine bug fix with retries"
    assert clean_reason("x " * 50, "") == " ".join(["x"] * 20)
    assert clean_reason(None, PROMPT) == ""


def test_a_verdict_with_an_unknown_effort_is_not_recorded_and_the_case_stays_pending(env, capsys):
    root, cfg = env
    one_session(root)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0 + 2)])
    assert run(cfg, args(root), judge=Fake(effort="ultra"), now=NOW) == 1
    assert oversight(root) == [] and "no usable verdict" in capsys.readouterr().out
    run(cfg, args(root), judge=Fake(), now=NOW)  # still pending: the next run judges it
    assert len(oversight(root)) == 1


def test_a_verdict_whose_id_is_a_list_or_a_string_does_not_end_the_run(env, capsys):
    # A judge's answer is model output: {"id": [1]} raised TypeError (unhashable) after the call was paid for,
    # before the cursor was written.
    root, cfg = env
    one_session(root)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0 + 2)])

    def odd(cases):
        return [{"id": [1], "effort": "high", "reason": "ok"}, {"id": {"n": 1}, "effort": "low"}, "not a verdict"]

    assert run(cfg, args(root), judge=odd, now=NOW) == 1
    assert oversight(root) == [] and "no usable verdict" in capsys.readouterr().out
    run(cfg, args(root), judge=lambda cases: [{"id": "1", "effort": "high", "reason": "ok"}], now=NOW)
    assert [v["effort_judge"] for v in oversight(root)] == ["high"]  # "1" is case 1: judges often quote the number


# ------------------------------------------------------------------ cursor, caps, dry run

def test_a_case_is_judged_once(env):
    root, cfg = env
    one_session(root)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0 + 2)])
    judge = Fake()
    run(cfg, args(root), judge=judge, now=NOW)
    run(cfg, args(root), judge=judge, now=NOW)
    assert len(judge.calls) == 1 and len(oversight(root)) == 1
    (root / "logs" / "oversight.cursor.json").unlink()  # even without the cursor, oversight.jsonl remembers
    run(cfg, args(root), judge=judge, now=NOW)
    assert len(judge.calls) == 1


def test_max_calls_caps_the_run_in_batches_of_ten(env, capsys):
    root, cfg = env
    ev, lines = [], []
    for i in range(25):
        t = T0 + i * 1000
        ev += [user(t, f"python task number {i}"), assistant(t + 5, f"m{i}", 5)]
        lines.append(shadow_line("sess-1", f"python task number {i}", t + 2, messages=i + 1))
    write_transcript(root, "sess-1", ev)
    write_shadow(root, lines)
    judge = Fake()
    run(cfg, args(root, max_calls=2), judge=judge, now=NOW + 100_000)
    assert [len(c) for c in judge.calls] == [CASES_PER_CALL, CASES_PER_CALL] and len(oversight(root)) == 20
    assert [c["id"] for c in judge.calls[0]] == list(range(1, 11))
    run(cfg, args(root, max_calls=2), judge=judge, now=NOW + 100_000)
    assert [len(c) for c in judge.calls] == [10, 10, 5] and len(oversight(root)) == 25
    assert "25 effort turns" in capsys.readouterr().out


def test_dry_run_counts_shows_one_case_by_lengths_and_writes_nothing(env, capsys):
    root, cfg = env
    one_session(root)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0 + 2)])
    judge = Fake()
    assert run(cfg, args(root, dry_run=True), judge=judge, now=NOW) == 0
    out = capsys.readouterr().out
    assert judge.calls == [] and oversight(root) == [] and not (root / "logs" / "oversight.cursor.json").exists()
    assert "would send 1 cases in 1 call(s)" in out and f"<{len(PROMPT)} characters>" in out
    assert "failing" not in out and "still broken" not in out


def test_a_failing_judge_leaves_everything_pending(env, capsys):
    root, cfg = env
    one_session(root)
    write_shadow(root, [shadow_line("sess-1", PROMPT, T0 + 2)])
    assert run(cfg, args(root), judge=Fake(fail=True), now=NOW) == 1
    assert "failed: the judge was down" in capsys.readouterr().out and oversight(root) == []
    assert run(cfg, args(root), judge=Fake(), now=NOW) == 0 and len(oversight(root)) == 1


# ------------------------------------------------------------------ the judges

def test_the_claude_judge_runs_on_the_subscription_with_no_tools_and_no_settings():
    seen = {}

    def runner(argv, **kw):
        seen.update(argv=argv, **kw)
        text = json.dumps([{"id": 1, "effort": "low", "reason": "tiny"}])
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": "```json\n" + text + "\n```"}), "")

    out = claude_judge(30, runner, which=lambda n: "/usr/bin/claude")([{"id": 1, "prompt": "p"}])
    argv = seen["argv"]
    assert out == [{"id": 1, "effort": "low", "reason": "tiny"}]
    assert argv[:2] == ["/usr/bin/claude", "-p"] and "--bare" not in argv
    assert argv[argv.index("--model") + 1] == "sonnet"
    assert argv[argv.index("--setting-sources") + 1] == "" and argv[argv.index("--tools") + 1] == ""
    assert json.loads(seen["input"]) == {"cases": [{"id": 1, "prompt": "p"}]} and seen["timeout"] == 30


def test_the_claude_judge_names_what_went_wrong():
    ok = lambda n: "/usr/bin/claude"  # noqa: E731
    with pytest.raises(JudgeError, match="not on PATH"):
        claude_judge(5, lambda *a, **k: None, which=lambda n: None)([])

    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 5)
    with pytest.raises(JudgeError, match="did not answer in 5 s"):
        claude_judge(5, slow, which=ok)([])

    def broken(argv, **kw):
        return subprocess.CompletedProcess(argv, 1, "", "login expired")
    with pytest.raises(JudgeError, match="login expired"):
        claude_judge(5, broken, which=ok)([])

    def prose(argv, **kw):
        return subprocess.CompletedProcess(argv, 0, json.dumps({"result": "I think high."}), "")
    with pytest.raises(JudgeError, match="no JSON array"):
        claude_judge(5, prose, which=ok)([])


def test_the_local_judge_asks_a_local_provider_and_nothing_else(env):
    _, cfg = env
    seen = {}

    def handler(req: httpx.Request):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": []})
        seen["url"], seen["body"] = str(req.url), json.loads(req.content)
        return httpx.Response(200, json={"choices": [{"message": {"content": '[{"id": 1, "effort": "high", "reason": "ok"}]'}}]})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    assert ollama_judge(cfg, "qwen2.5:7b", 5, client)([{"id": 1}]) == [{"id": 1, "effort": "high", "reason": "ok"}]
    assert seen["url"] == "http://localhost:11434/v1/chat/completions" and seen["body"]["model"] == "qwen2.5:7b"
    assert seen["body"]["temperature"] == 0 and seen["body"]["stream"] is False
    down = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(JudgeError, match="local judge"):
        ollama_judge(cfg, "m", 5, down)([])


def test_the_local_judge_never_goes_through_a_proxy_from_the_environment(env, monkeypatch):
    # The cases hold prompt text. httpx reads HTTPS_PROXY / ALL_PROXY unless trust_env is off, and a proxy there
    # would have received them, though --judge ollama: says nothing leaves the machine.
    _, cfg = env
    made = []

    class Local(httpx.Client):
        def __init__(self, **kw):
            made.append(kw)
            super().__init__(transport=httpx.MockTransport(lambda r: httpx.Response(
                200, json={"choices": [{"message": {"content": "[]"}}]})), **kw)

    monkeypatch.setenv("ALL_PROXY", "http://proxy.invalid:3128")
    monkeypatch.setattr("trioditis.oversee.httpx.Client", Local)
    assert ollama_judge(cfg, "m", 5)([]) == []
    assert made == [{"trust_env": False, "follow_redirects": False}]


def test_the_local_judge_refuses_a_cloud_provider(env):
    root, _ = env
    raw = raw_config()
    raw["route_picker"]["provider"] = "local"
    raw["providers"] = {"cloud": raw["providers"]["cloud"]}
    raw["models"] = {"big": raw["models"]["big"]}
    raw["routes"] = {"code": {**raw["routes"]["code"], "models": ["big"]}}
    raw["default_route"] = "code"
    raw.pop("route_picker")
    raw.pop("effort")
    cloud_only = parse_config(raw)
    with pytest.raises(SystemExit, match="local: true"):
        ollama_judge(cloud_only, "m", 5)


def test_the_command_line():
    a = build_parser().parse_args(["oversee"])
    assert (a.judge, a.max_calls, a.timeout, a.dry_run, a.log) == ("claude", 6, 300.0, False, None)
    a = build_parser().parse_args(["oversee", "--judge", "ollama:qwen2.5:7b", "--max-calls", "2", "--dry-run"])
    assert a.judge == "ollama:qwen2.5:7b" and a.max_calls == 2 and a.dry_run is True


def test_a_missing_shadow_log_says_how_to_get_one(env):
    root, cfg = env
    with pytest.raises(SystemExit, match="no shadow log"):
        run(cfg, args(root), judge=Fake(), now=NOW)


def test_an_image_pasted_with_no_text_is_a_turn_under_its_marker(env):
    # Seen 4 Dec: Claude Code writes the pasted image as a user line with no text, then a meta line
    # "[Image: source: ...]" at the same moment; the request carries that marker as the prompt.
    root, _ = env
    marker = "[Image: source: /tmp/claude-1000/x/images/7.png]"
    pic = user(T0 + 2, "")
    pic["message"]["content"] = [{"type": "image", "source": {"type": "base64", "data": "x"}}]
    meta = user(T0 + 2, marker, isMeta=True)
    later_meta = user(T0 + 9, marker, isMeta=True)  # a meta marker with no image line just before is not a turn
    p = write_transcript(root, "s", [user(T0, PROMPT), assistant(T0 + 1, "m1", 5), pic, meta,
                                     assistant(T0 + 3, "m2", 7), later_meta])
    first, second = read_transcript(p)
    assert first.text == PROMPT and second.text == marker
    assert second.fp == fingerprint(marker, kind="prompt") and second.followed()["output_tokens"] == 7


def test_a_claude_that_sits_in_the_current_folder_is_not_run(tmp_path, monkeypatch):
    """On Windows `shutil.which` looks in the current folder first, and that folder may be someone else's."""
    (tmp_path / "claude").write_text("invented", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    ran = []
    for found in ("claude", str(tmp_path / "claude")):
        with pytest.raises(JudgeError, match="in the current folder"):
            claude_judge(1, runner=lambda *a, **k: ran.append(a), which=lambda _, exe=found: exe)([{"id": 1, "prompt": "p"}])
    assert ran == []
