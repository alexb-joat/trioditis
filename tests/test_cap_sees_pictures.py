# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The caps count everything a request sends, not only its text: pictures, files, sound and the other fields of the body
were left out, so a call with a hundred pictures was held, and recorded when its stream was closed early, as a few
tokens. Every request here is invented."""
import asyncio
import base64
import contextlib
import json

import httpx
import pytest

from tests.test_claude_cache import raw, run  # noqa: F401 -- run is a fixture
from tests.test_gate import home  # noqa: F401 -- a fixture
from tests.test_messages_unfinished import _broken_row
from tests.test_streams_hunt import ask_and_leave, leaving  # noqa: F401 -- a fixture
from tests.test_trioditis import _env, body, cfg, make_client, not_ollama, ok  # noqa: F401 -- _env is a fixture
from trioditis.sentsize import held_prompt_tokens, sent_weight
from trioditis_metrics import BudgetCaps
from trioditis_metrics.prices import Prices

BYTES = base64.b64encode(b"\x89PNG" + bytes(300_000)).decode()


def picture(url="https://example.com/a.png", **more):
    return {"type": "image_url", "image_url": {"url": url, **more}}


def asked(*parts, **fields):
    return {**body("hi"), "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}, *parts]}], **fields}


# The most one picture can count, in each provider's own documentation (docs/spending-and-limits.md).
@pytest.mark.parametrize("model, detail, most", [
    ("anthropic/claude-opus-5.6", {}, 4784), ("claude-haiku-5-5", {"detail": "low"}, 4784),
    ("google/gemini-3-pro", {}, 2240), ("gemini-helium", {}, 2240),
    ("gpt-6-astra", {}, 36_000), ("openai/gpt-5.6-sol", {"detail": "auto"}, 36_000), ("gpt-6-astra", {"detail": "high"}, 3000),
    ("gpt-6-astra", {"detail": "low"}, 308), ("gpt-5.5", {}, 12_000), ("gpt-5.4-mini", {"detail": "low"}, 12_000),
    ("gpt-4o", {}, 1445), ("gpt-4o-mini", {"detail": "low"}, 48_169),
    # Nothing is published for these, so they count the most of their maker or of anyone.
    ("gpt-6.2-sol", {"detail": "low"}, 36_000), ("someone/else", {"detail": "low"}, 48_169), ("", {}, 48_169)])
@pytest.mark.parametrize("url", ["https://example.com/a.png", f"data:image/png;base64,{BYTES}"], ids=["address", "bytes"])
def test_a_picture_counts_the_most_its_provider_documents(model, detail, most, url):
    assert most * 3 <= held_prompt_tokens(asked(*[picture(url, **detail)] * 3), model) <= most * 3 + 20


@pytest.mark.parametrize("part", [{"type": "input_image", "image_url": "https://example.com/a.png"},
                                  {"type": "image", "source": {"type": "base64", "data": BYTES}},
                                  {"type": "tool_result", "content": [{"type": "image", "source": {"data": BYTES}}]}])
def test_every_way_to_send_a_picture_counts(part):
    assert 4784 <= held_prompt_tokens(asked(part), "claude-opus-5-6") <= 4900


@pytest.mark.parametrize("fields", [
    {"response_format": {"type": "json_schema", "json_schema": {"name": "x", "schema": {"description": "a" * 30_000}}}},
    {"prediction": {"type": "content", "content": "a" * 30_000}}, {"anything_new": ["a" * 30_000]}])
def test_the_other_fields_of_the_body_count(fields):
    assert 15_000 <= held_prompt_tokens({**body("hi"), **fields}) <= 15_100


@pytest.mark.parametrize("more", [{"refusal": "a" * 30_000}, {"name": "a" * 30_000}, {"reasoning_content": "a" * 30_000},
                                  {"content": [{"type": "refusal", "refusal": "a" * 30_000}]}])
def test_the_other_fields_of_a_message_count(more):
    sent = body("hi")
    sent["messages"].append({"role": "assistant", "content": None, **more})
    assert 15_000 <= held_prompt_tokens(sent) <= 15_100


def pdf(raw):
    data = "data:application/pdf;base64," + base64.b64encode(raw).decode()
    return {"type": "file", "file": {"filename": "a.pdf", "file_data": data}}


@pytest.mark.parametrize("part", [pdf(b"%PDF-1.7"), {"type": "file", "file": {"file_id": "f-1"}},
                                  {"type": "document", "source": {"type": "url", "url": "https://example.com/a.pdf"}},
                                  {"type": "video_url", "video_url": {"url": "data:video/mp4;base64," + BYTES}},
                                  {"type": "input_audio", "input_audio": {"file_id": "f-2"}}])
def test_what_has_no_published_most_counts_the_whole_window(part):
    assert held_prompt_tokens(asked(part), "claude-opus-5-6", 1_000_000) == 1_000_000
    assert held_prompt_tokens(asked(part), "claude-opus-5-6", 8192) > 8192  # context_tokens left at its default


@pytest.mark.parametrize("fields", [{"web_search_options": {}}, {"plugins": [{"id": "web"}]},
                                    {"tools": [{"type": "web_search_20260209", "name": "web_search"}]}])
def test_a_web_search_counts_the_whole_window(fields):
    assert held_prompt_tokens({**body("hi"), **fields}, "claude-opus-5-6", 200_000) == 200_000


def test_only_what_is_open_counts_the_window():
    tool = {"type": "function", "function": {"name": "f", "parameters": {}}}
    assert held_prompt_tokens({**asked(picture()), "tools": [tool]}, "claude-opus-5-6", 200_000) < 6000
    assert held_prompt_tokens(body("hi"), "claude-opus-5-6:online", 200_000) == 200_000
    assert held_prompt_tokens(asked(picture()), "gemini-2.5-flash", 200_000) == 200_000  # grows with its shape


def test_a_pdf_whose_pages_show_counts_at_least_those():
    raw = b"%PDF-1.4 << /Type /Pages /Count 30 >>" + b"<< /Type /Page >> scan" * 30 + bytes(300_000)
    assert 30 * 4568 <= held_prompt_tokens(asked(pdf(raw)), "claude-opus-5-6") <= 30 * 4568 + 100


def test_a_text_file_counts_its_bytes():
    text = {"type": "file", "file": {"file_data": "data:text/csv;base64," + base64.b64encode(b"a,b\n" * 7500).decode()}}
    assert 30_000 <= held_prompt_tokens(asked(text), "claude-opus-5-6", 200_000) <= 41_000


@pytest.mark.parametrize("model, usd", [("gpt-5.6-sol", 0.125), ("openai/gpt-6.2-sol", 0.125), ("gpt-5.5", 0.1), ("other", 0.1)])
def test_a_provider_that_writes_its_cache_unasked_is_held_at_the_write_price(tmp_path, model, usd):
    (tmp_path / "prices.json").write_text(json.dumps({"big": {"input": 1, "output": 0, "cache_write": 1.25}}), encoding="utf-8")
    conf = cfg(models={"big": {"provider": "cloud", "id": model, "context_tokens": 200_000}},
               routes={"c": {"models": ["big"]}}, default_route="c")
    client = make_client(not_ollama(lambda r: ok("big")), conf, prices=Prices(tmp_path / "prices.json"),
                         caps=BudgetCaps(daily_usd=0.05))
    reasons = " ".join(client.post("/v1/route", json=body("a" * 200_000)).json()["reasons"])
    assert f"${usd:.4f}" in reasons or f"${usd:.3f}" in reasons, reasons


def test_a_text_document_counts_as_text_and_sound_by_its_length():
    text = {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": "a" * 3000}}
    assert 1500 <= held_prompt_tokens(asked(text)) <= 1600
    # 60 seconds at 8 kbit/s, the thinnest sound in use: 32 tokens a second at Google
    sound = {"type": "input_audio", "input_audio": {"data": base64.b64encode(bytes(60_000)).decode(), "format": "mp3"}}
    assert 60 * 32 <= held_prompt_tokens(asked(sound)) <= 3000


def test_the_words_base64_or_data_in_a_text_do_not_make_it_cheaper():
    assert held_prompt_tokens(body("data:image/png;base64," + "a" * 30_000)) >= 15_000
    assert held_prompt_tokens(body("hi", response_format={"type": "image", "data": "a" * 30_000})) >= 15_000


SEES = [{"type": "file", "file": {"file_id": "f-1"}}, *[picture()] * 100]


def test_a_call_with_a_hundred_pictures_is_held(tmp_path):
    (tmp_path / "prices.json").write_text(json.dumps({"big": {"input": 5, "output": 25}}), encoding="utf-8")
    conf = cfg(models={"big": {"provider": "cloud", "id": "claude-x", "context_tokens": 200_000, "capabilities": ["vision"]}},
               routes={"c": {"models": ["big"]}}, default_route="c")
    client = make_client(not_ollama(lambda r: ok("big")), conf, prices=Prices(tmp_path / "prices.json"),
                         caps=BudgetCaps(daily_usd=1))
    dry = client.post("/v1/route", json=asked(*SEES)).json()["reasons"]
    assert any("daily cap would be crossed" in r for r in dry), dry
    assert client.post("/v1/chat/completions", json=asked(*SEES)).status_code == 429


def test_a_stream_the_client_closes_records_what_was_sent(leaving):  # noqa: F811
    class Slow(httpx.AsyncByteStream):  # three seconds long, so the client leaves in the middle of it
        async def __aiter__(self):
            for _ in range(300):
                await asyncio.sleep(0.01)
                yield b'data: {"choices": [{"index": 0, "delta": {"content": "word "}}]}\n\n'

    answer = httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Slow())
    ask_and_leave(leaving, {"first": answer}, stream=True,
                  response_format={"type": "json_schema", "json_schema": {"description": "a" * 200_000}})
    assert leaving.asked == ["first"] and 0.1 <= leaving.spent() < 0.11


def test_a_lost_claude_code_answer_counts_its_pictures(home):  # noqa: F811
    shown = {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": BYTES}}
    sent = {"model": "claude-haiku-5-5", "max_tokens": 10, "messages": [{"role": "user", "content": [shown] * 5}]}
    assert 5 * 4784 <= _broken_row(home, [b'{"id": "msg_01inv'], sent)[1] <= 5 * 4784 + 50


# No `context_tokens`: the default 8,192 says nothing about the model's window, so what has no published most can't count it.
OPEN = [{"messages": [{"role": "user", "content": [{"type": "file", "file": {"file_data": "https://example.com/a.pdf"}}]}]},
        {"messages": [{"role": "user", "content": [{"type": "file", "file": {"file_id": "f-1"}}]}]},
        {"messages": [{"role": "user", "content": "What is new?"}], "web_search_options": {}}]


def unset(**big):
    config = raw()
    del config["models"]["big"]["context_tokens"]
    config["models"]["big"] |= big
    return config


@pytest.mark.parametrize("sent", OPEN, ids=["by link", "file_id", "web search"])
def test_an_unset_window_counts_a_million_tokens_for_what_has_no_published_most(run, sent):  # noqa: F811
    # A million tokens are $4 here, 200,000 are $0.80 and the default's 45,000 were $0.18. The cap lies at $1.
    caps = BudgetCaps(daily_usd=1, monthly_usd=100)
    dry, _, _ = run(sent, config=unset(), caps=caps, path="/v1/route")
    assert any(r.startswith("skip big: the spending caps hold it") for r in dry.json()["reasons"])
    _, to, _ = run(sent, config=unset(), caps=caps)
    assert not [url for url, _ in to if "openrouter" in url]
    _, to, _ = run(sent, config=unset(context_tokens=200_000), caps=caps)
    assert "openrouter" in to[0][0]


def test_an_unset_window_changes_nothing_about_an_ordinary_request(run):  # noqa: F811
    sent = {"messages": [{"role": "user", "content": "hi"}]}
    assert run(sent, config=unset())[2] == run(sent)[2]


def test_check_names_the_cloud_models_without_context_tokens(tmp_path, monkeypatch, capsys):
    from trioditis import __main__ as cli
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("CLOUD_KEY", "sk-test-cloud")
    # this key name at this address is not a built-in pair: without the word the provider is off, and not named
    monkeypatch.setenv("TRIODITIS_TRUST", "CLOUD_KEY@https://openrouter.ai/api/v1")
    path = tmp_path / "config.yaml"
    for config, named in ((unset(), True), (raw(), False)):
        del config["models"]["near"]["context_tokens"]  # a local model is never named: the caps don't hold it
        path.write_text(json.dumps(config))
        with contextlib.suppress(SystemExit):
            cli.main(["--config", str(path), "check"])
        out = " ".join(capsys.readouterr().out.split())
        assert ("note: no context_tokens for big in config.yaml" in out) is named
        assert "no context_tokens for near" not in out and "for big, near" not in out


@pytest.mark.parametrize("seen", [0, 1, 40])
def test_a_pdf_with_packed_objects_counts_at_least_the_unseen_guess(seen):
    # PDF 1.5 can pack page objects into compressed object streams: what can be counted is not all of them.
    part = pdf(b"%PDF-1.7\n" + b"<< /Type /Page >>\n" * seen + b"<< /Type /ObjStm /N 100 >>\nstream\n...\nendstream")
    least = max(seen, 10) * 4568
    sent = [{"role": "user", "content": [part]}]
    assert least <= sent_weight(sent).tokens("claude") <= least + 100  # a lost Claude Code answer: no window
