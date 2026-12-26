# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""A call that must stay local takes pictures and files as data: content only: a local model server downloads
a link it is given, which tells an outside address that the chat exists and can carry words of it in the link."""
from __future__ import annotations

import json
import re
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from fastapi.testclient import TestClient

from trioditis.app import create_app
from trioditis.config import parse_config

SECRET = "my password: hunter2-invented"
PIXEL = "data:image/png;base64,iVBORw0KGgo="


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_port}"


@pytest.fixture
def world(tmp_path, monkeypatch):
    """An invented web server that logs what it is asked, and an invented model server that downloads every
    link in a request, as some local model servers do."""
    fetched, asked = [], []
    monkeypatch.setattr("trioditis.localcheck._client",  # not Ollama: the server has no /api/tags to read
                        lambda **kw: httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(404))))

    class Web(BaseHTTPRequestHandler):
        def do_GET(self):
            fetched.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    class Model(BaseHTTPRequestHandler):
        def do_GET(self):  # not Ollama: there is no /api/tags to read
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_POST(self):
            raw = self.rfile.read(int(self.headers["Content-Length"])).decode()
            asked.append(self.path)
            for link in re.findall(re.escape(web_url) + r"[^\"\\ ]*", raw):
                urllib.request.urlopen(link, timeout=5).close()
            body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "ok"}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *a):
            pass

    web, web_url = _serve(Web)
    model, model_url = _serve(Model)
    cfg = parse_config({
        "providers": {"here": {"base_url": model_url + "/v1", "local": True}},
        "models": {"small": {"provider": "here", "model": "invented", "input": 0, "output": 0, "capabilities": ["vision"]}},
        "routes": {"default": {"models": ["small"]}},
        "default_route": "default",
        "logging": {"path": str(tmp_path / "log.jsonl")},
    })
    with TestClient(create_app(cfg), base_url="http://127.0.0.1") as client:
        yield client, web_url, fetched, asked
    web.shutdown()
    model.shutdown()


def _ask(client, message):
    return client.post("/v1/chat/completions",
                       json={"model": "auto", "messages": [{"role": "user", "content": SECRET}, message]})


SHAPES = {
    "image_url object": lambda u: {"content": [{"type": "image_url", "image_url": {"url": u}}]},
    "image_url string": lambda u: {"content": [{"type": "image_url", "image_url": u}]},
    "input_image": lambda u: {"content": [{"type": "input_image", "image_url": u}]},
    "file url": lambda u: {"content": [{"type": "file", "file": {"file_url": u}}]},
    "file_data": lambda u: {"content": [{"type": "file", "file": {"file_data": u}}]},
    "file_id": lambda u: {"content": [{"type": "file", "file": {"file_id": u}}]},
    "audio data": lambda u: {"content": [{"type": "input_audio", "input_audio": {"data": u, "format": "wav"}}]},
    "audio_url": lambda u: {"content": [{"type": "audio_url", "audio_url": {"url": u}}]},
    "video_url": lambda u: {"content": [{"type": "video_url", "video_url": {"url": u}}]},
    "source url": lambda u: {"content": [{"type": "image", "source": {"type": "url", "url": u}}]},
    "ollama images": lambda u: {"content": "look", "images": [u]},
    "no type": lambda u: {"content": [{"image_url": {"url": u}}]},
    "nested tool result": lambda u: {"content": [{"type": "tool_result", "content": [
        {"type": "image", "source": {"type": "url", "url": u}}]}]},
    "input_video": lambda u: {"content": [{"type": "input_video", "input_video": u}]},
    "document_url": lambda u: {"content": [{"type": "document_url", "document_url": u}]},
}

# What a client sends back from an earlier answer: no model server fetches these.
ECHOES = {
    "citations": {"content": [{"type": "text", "text": "see", "citations": [{"url": "https://example.invalid/a"}]}]},
    "reasoning_details": {"content": "done", "reasoning_details": [
        {"type": "reasoning.encrypted", "data": "opaque-value.invented"}]},
}


@pytest.mark.parametrize("echo", ECHOES)
def test_an_earlier_answer_sent_back_is_not_refused(world, echo):
    client, _, _, asked = world
    r = _ask(client, {"role": "assistant", **ECHOES[echo]})
    assert r.status_code == 200, r.text
    assert len(asked) == 1


@pytest.mark.parametrize("shape", SHAPES)
def test_a_link_in_a_local_only_call_is_refused(world, shape):
    client, web_url, fetched, asked = world
    r = _ask(client, {"role": "user", **SHAPES[shape](web_url + "/seen?q=hunter2")})
    assert (r.status_code, fetched, asked) == (400, [], [])
    assert "data:" in r.json()["error"]["message"]
    assert "hunter2" not in r.text


def test_inline_content_and_tool_arguments_still_pass(world):
    client, web_url, fetched, asked = world
    message = {"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": PIXEL, "detail": "low"}},
        {"type": "input_audio", "input_audio": {"data": "UklGRg==", "format": "wav"}},
        {"type": "file", "file": {"filename": "a.pdf", "file_data": "JVBERi0="}},
        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": "iVBORw0KGgo="}},
        {"type": "tool_use", "id": "1", "name": "open", "input": {"url": "https://example.invalid/"}},
    ]}
    r = _ask(client, message)
    assert r.status_code == 200, r.text
    assert len(asked) == 1
