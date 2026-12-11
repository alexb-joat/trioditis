# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""Property tests: the router's safety rules hold for any config and request Hypothesis can build, not only the
hand-picked ones in test_trioditis.py. Each test states one rule; Hypothesis searches for a counterexample and
shrinks it to the smallest config and request that break the rule."""
import asyncio
import json
import os
import re
from unittest import mock

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st
from starlette.datastructures import Headers

from trioditis.config import Privacy, parse_config
from trioditis.gate import ROUTER_KEY_HEADER, key_ok
from trioditis.router import RoutingError, decide, estimate_tokens
from trioditis.security import _BUILTIN, check_bearer, detect_sensitive

KEY_ENV = "TRIODITIS_PROPTEST_CLOUD_KEY"  # set only while an example runs (mock.patch.dict), never left behind
PROVIDERS = {
    "local": {"base_url": "http://localhost:11434/v1", "local": True},
    "cloud": {"base_url": "https://api.example.com/v1", "api_key_env": KEY_ENV},
    "cloud_nokey": {"base_url": "https://api.example.org/v1", "api_key_env": "TRIODITIS_PROPTEST_NEVER_SET"},
}
MODEL_NAMES = [f"m{i}" for i in range(6)]
WORDS = ["python", "bug", "draft", "summary", "hello", "```"]
SENSITIVE = [  # one sample per built-in detector it names; test_sensitive_samples_fire keeps them honest
    "mail me at someone@example.com",
    "card 4111 1111 1111 1111",
    "SSN 123-45-6789",
    "password = hunter2",
    "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEAq3Vb7Tn",  # a header alone with prose after it names no key
]
PAD = "x" * 8000  # about 2,000 estimated tokens: too big for the 2,000-token models, fine for 8,192
SOMETIMES = st.sampled_from([False, False, True])  # weights keep most requests servable, so rules get exercised


@st.composite
def configs(draw):
    names = draw(st.lists(st.sampled_from(MODEL_NAMES), min_size=1, max_size=6, unique=True))
    models = {
        n: {
            "provider": draw(st.sampled_from(["local", "cloud", "cloud", "cloud_nokey"])),
            "id": f"upstream-{n}",
            "capabilities": draw(st.sampled_from([[], ["tools"], ["vision"], ["vision", "tools"], ["vision", "tools"]])),
            "context_tokens": draw(st.sampled_from([500, 2000, 8192, 200000, 200000])),
        }
        for n in names
    }
    routes = {
        f"r{i}": {
            "models": draw(st.lists(st.sampled_from(names), min_size=1, max_size=len(names), unique=True)),
            "keywords": draw(st.lists(st.sampled_from(WORDS[:4]), unique=True, max_size=2)),
            "local_only": draw(SOMETIMES),
        }
        for i in range(draw(st.integers(1, 3)))
    }
    return {
        "providers": PROVIDERS,
        "models": models,  # a model no route lists is "by name only": fallback must never reach it
        "routes": routes,
        "default_route": draw(st.sampled_from(sorted(routes))),
        "limits": {"max_fallbacks": draw(st.integers(0, 3))},
        "logging": {"path": None},
    }


@st.composite
def requests(draw, raw_cfg):
    text = " ".join(draw(st.lists(st.sampled_from(WORDS), max_size=4)))
    secret = draw(st.sampled_from([None] * 7 + SENSITIVE))
    if secret:
        text += " " + secret
    if draw(SOMETIMES):
        text += " " + PAD
    images = draw(SOMETIMES)
    content = [{"type": "text", "text": text}]
    if images:
        content.append({"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}})
    body = {"messages": [{"role": "user", "content": content}]}
    tools = draw(SOMETIMES)
    if tools:
        body["tools"] = [{"type": "function", "function": {"name": "edit_file", "parameters": {}}}]
    model_names = sorted(raw_cfg["models"])
    body["model"] = draw(st.sampled_from(
        ["auto", "nope"]
        + [f"route/{r}" for r in sorted(raw_cfg["routes"])]
        + model_names
        + [raw_cfg["models"][n]["id"] for n in model_names]
    ))
    return {"body": body, "secret": secret, "images": images, "tools": tools}


def cloud_key():
    """The "cloud" provider's key, present for the whole example (checks call available() too)."""
    return mock.patch.dict(os.environ, {KEY_ENV: "test-key"})


def route(raw_cfg, req):
    """(config, decision or None, RoutingError or None)."""
    cfg = parse_config(raw_cfg)
    try:
        decision = asyncio.run(decide(cfg, req["body"]))
    except RoutingError as err:
        event(f"refused {err.status}")
        return cfg, None, err
    clouds = [n for n in decision.candidates if not cfg.providers[cfg.models[n].provider].local]
    event(("sensitive, " if decision.sensitive else "") + ("cloud candidate" if clouds else "local only"))
    return cfg, decision, None


def test_sensitive_samples_fire():
    for sample in SENSITIVE:
        assert detect_sensitive(sample, Privacy()), sample


@settings(deadline=None, max_examples=200)
@given(data=st.data())
def test_sensitive_content_reaches_only_local_models(data):
    with cloud_key():
        raw_cfg = data.draw(configs())
        req = data.draw(requests(raw_cfg))
        cfg, decision, err = route(raw_cfg, req)
        if err:
            assert err.status in (404, 422, 503)
            if req["secret"]:
                assert err.status != 503, "sensitive content with no local model must be refused with 422"
            return
        if req["secret"]:
            assert decision.sensitive and decision.local_only
        if decision.sensitive:
            for name in decision.candidates:
                assert cfg.providers[cfg.models[name].provider].local, f"sensitive request offered to cloud model {name}"


@settings(deadline=None, max_examples=200)
@given(data=st.data())
def test_candidates_fit_the_request_and_nothing_comes_by_surprise(data):
    with cloud_key():
        raw_cfg = data.draw(configs())
        req = data.draw(requests(raw_cfg))
        cfg, decision, err = route(raw_cfg, req)
        if err:
            return  # refusals are the first test's business
        cands = decision.candidates
        assert cands and len(cands) == len(set(cands)) and len(cands) <= 1 + cfg.limits.max_fallbacks
        tokens = estimate_tokens(req["body"])
        in_routes = {m for r in cfg.routes.values() for m in r.models}
        for name in cands:
            model = cfg.models[name]
            provider = cfg.providers[model.provider]
            assert provider.available(), f"{name}: provider has no key"
            assert not req["images"] or "vision" in model.capabilities, f"{name}: image sent to a model without vision"
            assert not req["tools"] or "tools" in model.capabilities, f"{name}: tools sent to a model without tools"
            assert tokens <= model.context_tokens, f"{name}: {tokens} tokens exceed {model.context_tokens}"
            if decision.route != "explicit":
                assert name in in_routes or provider.local, f"{name}: by-name-only model reached without being asked"
        if decision.route == "explicit":
            asked = req["body"]["model"]
            assert cands == [asked if asked in cfg.models else next(n for n, m in cfg.models.items()
                                                                    if m.upstream_id == asked)]


# Header values arrive as latin-1 text (Starlette decodes the raw bytes that way).
header_text = st.text(st.characters(max_codepoint=255, exclude_categories=["Cs"]), max_size=40)


@given(expected=header_text.filter(bool), extra=header_text.filter(bool), other=header_text, data=st.data())
def test_router_key_passes_only_on_exact_match(expected, extra, other, data):
    cut = data.draw(st.integers(0, len(expected)))
    # Every example tries each near miss: random text alone almost never hits a prefix or a case change.
    for sent in (expected, expected[:-1], expected[:cut], expected + extra, expected.swapcase(), f" {expected}", other):
        if not all(ord(c) < 256 for c in sent):  # "ÿ".swapcase() is "Ÿ": no header can carry it
            continue
        assert key_ok(Headers(headers={ROUTER_KEY_HEADER: sent}), expected) == (sent == expected), repr(sent)
        assert check_bearer(f"Bearer {sent}", expected) == (sent == expected), repr(sent)
    assert key_ok(Headers(headers={"authorization": f"Bearer {expected}"}), expected) is False
    assert check_bearer(None, expected) is False


# --- A secret anywhere a model would read it -------------------------------------------------
# The whole body is forwarded, so the detectors read the whole body (router.scan_text): every
# message, whatever its role, tool calls, tool definitions, prediction and fields a client adds.
# Hiding the secret in any of those places, among harmless messages, must keep the request local.

SECRET_CFG = {
    "providers": PROVIDERS,
    "models": {
        "here": {"provider": "local", "id": "local-1", "capabilities": ["vision", "tools"], "context_tokens": 200000},
        "there": {"provider": "cloud", "id": "cloud-1", "capabilities": ["vision", "tools"], "context_tokens": 200000},
    },
    "routes": {"r": {"models": ["there", "here"]}},
    "default_route": "r",
    "limits": {"max_fallbacks": 1},
    "logging": {"path": None},
}
ROLES = ["system", "developer", "user", "assistant", "tool"]


def _call(arguments):
    return {"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": arguments}}


PLACES = {  # where the secret goes: each takes the text that carries it and returns one message
    "string content": lambda role, t: {"role": role, "content": t},
    "text part": lambda role, t: {"role": role, "content": [{"type": "text", "text": t}]},
    "input_text part": lambda role, t: {"role": role, "content": [{"type": "input_text", "text": t}]},
    "after an image": lambda role, t: {"role": role, "content": [
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}, {"type": "text", "text": t}]},
    "tool call arguments": lambda role, t: {"role": "assistant", "content": None, "tool_calls": [_call(t)]},
    "function_call arguments": lambda role, t: {"role": "assistant", "content": None,
                                                "function_call": {"name": "lookup", "arguments": t}},
    "tool call arguments as an object": lambda role, t: {"role": "assistant", "content": None,
                                                         "tool_calls": [_call({"query": t})]},
    "refusal": lambda role, t: {"role": "assistant", "content": None, "refusal": t},
    "reasoning_content": lambda role, t: {"role": "assistant", "content": "ok", "reasoning_content": t},
}
BODY_PLACES = {  # outside the messages: each takes the text and returns fields added to the body
    "prediction": lambda t: {"prediction": {"type": "content", "content": t}},
    "tool description": lambda t: {"tools": [{"type": "function", "function": {
        "name": "lookup", "description": t, "parameters": {"type": "object"}}}]},
    "tool parameter default": lambda t: {"tools": [{"type": "function", "function": {
        "name": "lookup", "parameters": {"type": "object", "properties": {"q": {"default": t}}}}}]},
    "a field of the client's own": lambda t: {"metadata": {"note": t}},
}


@st.composite
def harmless_message(draw):
    text = " ".join(draw(st.lists(st.sampled_from(WORDS), min_size=1, max_size=4)))
    return draw(st.sampled_from(list(PLACES.values())[:3]))(draw(st.sampled_from(ROLES)), text)


@settings(deadline=None, max_examples=300)
@given(before=st.lists(harmless_message(), max_size=4), after=st.lists(harmless_message(), max_size=4),
       place=st.sampled_from(sorted(PLACES) + sorted(BODY_PLACES)), role=st.sampled_from(ROLES), secret=st.sampled_from(SENSITIVE),
       left=st.sampled_from(["", "note: ", "{\"q\": \"", "line one\n"]),
       right=st.sampled_from(["", " thanks", "\"}", "\nline three"]),
       model=st.sampled_from(["auto", "route/r", "there", "cloud-1"]))
def test_a_secret_anywhere_a_model_reads_keeps_the_request_local(before, after, place, role, secret, left, right, model):
    event(place)
    carrier = left + secret + right
    if place in PLACES:
        body = {"model": model, "messages": [*before, PLACES[place](role, carrier), *after]}
    else:
        body = {"model": model, "messages": [*before, {"role": "user", "content": "hello"}, *after],
                **BODY_PLACES[place](carrier)}
    with cloud_key():
        cfg = parse_config(SECRET_CFG)
        try:
            decision = asyncio.run(decide(cfg, body))
        except RoutingError as err:  # asking for the cloud model by name: refused, never sent
            assert err.status == 422, (err.status, err.message)
            return
    assert decision.sensitive, f"secret in {place} was not seen"
    assert decision.candidates == ["here"], decision.candidates


# --- Any body gets a clean answer -------------------------------------------------------------
# Whatever a client posts, the chat endpoint answers with JSON: a 4xx naming the problem, a 503
# when nothing can serve, or the upstream's answer. Never a 500 or a traceback.

json_values = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=20),
    lambda kids: st.lists(kids, max_size=4) | st.dictionaries(st.text(max_size=12), kids, max_size=4),
    max_leaves=20,
)
FIELDS = ["model", "messages", "stream", "tools", "max_tokens", "max_completion_tokens", "user", "stream_options",
          "tool_choice", "temperature"]


@st.composite
def messy_bodies(draw):
    """Mostly near-valid requests with a field or a message bent out of shape, sometimes anything at all."""
    if draw(st.integers(0, 4)) == 0:
        return draw(json_values)
    first = {"role": "user", "content": "hello"}
    messages = [first]
    body = {"model": draw(st.sampled_from(["auto", "here", "route/r", "nope"]) | json_values), "messages": messages}
    for _ in range(draw(st.integers(1, 3))):
        field = draw(st.sampled_from(FIELDS + ["message", "content", "part"]))
        if field == "message":
            messages.append(draw(json_values))  # if "messages" was replaced, the old list grows unseen
        elif field == "content":
            first["content"] = draw(json_values)
        elif field == "part":
            first["content"] = [draw(json_values), {"type": "text", "text": "hi"}]
        else:
            body[field] = draw(json_values)
    return body


def _upstream(request):
    import httpx

    if json.loads(request.content).get("stream"):
        sse = (b'data: {"choices":[{"delta":{"content":"hi"},"finish_reason":"stop"}]}\n\n'
               b'data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":1}}\n\ndata: [DONE]\n\n')
        return httpx.Response(200, content=sse, headers={"content-type": "text/event-stream"})
    return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "hi"},
                                                  "finish_reason": "stop"}],
                                     "usage": {"prompt_tokens": 3, "completion_tokens": 1}})


@pytest.fixture(scope="module")
def chat_client(tmp_path_factory):
    import httpx
    from fastapi.testclient import TestClient

    from trioditis.app import create_app
    from trioditis_metrics import BudgetCaps, BudgetGuard, MetricsDB, Prices

    tmp = tmp_path_factory.mktemp("messy")
    env = {k: v for k, v in os.environ.items() if k != "TRIODITIS_API_KEY"}
    with mock.patch.dict(os.environ, {**env, KEY_ENV: "test-key"}, clear=True):
        metrics = MetricsDB(tmp / "metrics.db")
        app = create_app(parse_config(SECRET_CFG), transport=httpx.MockTransport(_upstream), metrics=metrics,
                         budget=BudgetGuard(metrics, BudgetCaps()), prices=Prices(tmp / "prices.json"),
                         hardware_file=tmp / "hardware.json", accounts_file=tmp / "accounts.json")
        with TestClient(app, base_url="http://127.0.0.1:8787", raise_server_exceptions=False,
                        client=("127.0.0.1", 50000)) as client:  # module scope: built before the conftest patch
            yield client


def _clean(r):
    assert r.status_code != 500 and r.status_code < 600, (r.status_code, r.text[:300])
    if r.status_code >= 400:
        assert "error" in r.json(), r.text[:300]


@settings(deadline=None, max_examples=300)
@given(body=messy_bodies())
def test_any_json_body_gets_a_clean_answer(chat_client, body):
    r = chat_client.post("/v1/chat/completions", content=json.dumps(body),
                         headers={"content-type": "application/json"})
    event(str(r.status_code))
    _clean(r)


@settings(deadline=None, max_examples=100)
@given(raw=st.binary(max_size=200) | st.text(max_size=200).map(str.encode))
def test_any_bytes_get_a_clean_answer(chat_client, raw):
    _clean(chat_client.post("/v1/chat/completions", content=raw, headers={"content-type": "application/json"}))


# --- The email detector: linear, and the same matches as the plain pattern ----------------------
PLAIN_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")  # the old pattern: right answers, quadratic time


@settings(max_examples=2000)
@given(st.text(st.sampled_from("ab1_é.@-+ \n"), max_size=24))
def test_the_email_detector_matches_what_the_plain_pattern_matches(text):
    assert bool(_BUILTIN["email"].search(text)) == bool(PLAIN_EMAIL.search(text))
