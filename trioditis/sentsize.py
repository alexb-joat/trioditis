# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""The size the caps count for a request before its provider has: everything the body sends, on the high side, because a
hold that is too low lets calls past a cap. The figures and their sources: docs/spending-and-limits.md."""
from __future__ import annotations

import base64
import re
from dataclasses import dataclass

from .router import all_text, token_weight, tokens_of

PICTURES = ("image_url", "input_image", "image")
FILES = ("file", "input_file", "document")
SOUNDS = ("input_audio", "audio", "video_url", "input_video", "video")

PDF_PAGE = 3000 + 1568  # Anthropic: 1,500 to 3,000 tokens of text a page, usually, and at most 1,568 for its picture
UNSEEN_FILE = 10 * PDF_PAGE  # a guess, and only the least that a file counts: see SentSize.open
TOOLS = 804  # the most Anthropic adds to a prompt that has tools, beside their definitions
_PAGE = re.compile(rb"/Type\s*/Page(?![A-Za-z])")
_OLD_GEMINI = re.compile(r"gemini-[12]")


def picture_tokens(model: str, detail=None) -> int:
    """The most one picture can count by the provider's own documentation, read 25 December 2026. `model`: the id that
    the provider gets. OpenAI takes a picture without `detail` at full size on its newer models."""
    name = model.lower()
    if "claude" in name:
        return 4784
    if "gemini-" in name and not _OLD_GEMINI.search(name):
        return 2240
    if "gpt-4o-mini" in name:
        return 48_169
    if re.search(r"gpt-(4o|4\.1|5\.1)(?!-(mini|nano))", name):
        return 1445
    if re.search(r"gpt-(6-astra|5\.[56])", name) and detail in ("low", "high"):
        return {"low": 308, "high": 3000}[detail]
    if re.search(r"gpt-5\.[45]", name):
        return 12_000
    if "gpt-" in name:
        # Documented for gpt-6-astra and gpt-5.6. An ASSUMPTION for every other one: OpenAI publishes nothing for
        # gpt-6-sol, gpt-6-luna and gpt-6.1 to 6.3 (and no older one that this file doesn't name counts more).
        return 36_000
    return 48_169  # also an ASSUMPTION: no documentation read for this model, so the highest of any


def writes_cache(model: str) -> bool:
    """Whether the provider writes prompts to its cache without being asked and charges for it: OpenAI does from
    GPT-5.6 on, at 1.25 times the input price."""
    return bool(re.search(r"gpt-(5\.[6-9]|[6-9])", model.lower()))


@dataclass(frozen=True)
class SentSize:
    weight: int  # of everything but the pictures, as router.token_weight counts it
    pictures: tuple = ()  # the `detail` each one asks for
    open: bool = False  # something in it has no published most: a PDF's text, a film, what a web search brings

    def tokens(self, model: str, window: int = 0) -> int:
        """`window`: the model's context_tokens, which is what a request counts that has no published most."""
        known = tokens_of(self.weight) + sum(picture_tokens(model, d) for d in self.pictures)
        no_most = self.open or ":online" in model or (self.pictures and _OLD_GEMINI.search(model.lower()))
        return max(known, window) if no_most else known


def _file_tokens(packed: str) -> int:
    """The least a PDF or another file counts: its pages where they can be seen, else a guess."""
    try:
        raw = base64.b64decode(packed)
    except ValueError:
        raw = b""
    seen = len(_PAGE.findall(raw)) * PDF_PAGE
    if b"/ObjStm" in raw:  # pages can be packed into compressed object streams, where they can't be counted
        return max(seen, UNSEEN_FILE)
    return seen or UNSEEN_FILE


def _media(part: dict) -> tuple[int, tuple, bool]:
    """The weight, the pictures and the openness of a part that holds a file, a sound or a film."""
    stack, weight, pictures, seen, no_most = [part], 0, (), False, False
    while stack:
        for key, v in stack.pop().items():
            if isinstance(v, dict) and (v.get("type") == "text" or isinstance(v.get("content"), (str, list))):
                inner = sent_weight(v)  # a document sent as text or as parts
                weight, pictures, seen = weight + inner.weight, pictures + inner.pictures, True
                no_most = no_most or inner.open
            elif isinstance(v, dict):
                stack.append(v)
            elif isinstance(v, str) and (key in ("data", "file_data") or v.startswith("data:")):
                seen, packed = True, v.rpartition("base64,")[2]
                if part["type"] in FILES and v.startswith("data:text/"):
                    weight += 10 * len(packed)  # no text has more tokens than bytes
                elif part["type"] in FILES:
                    weight, no_most = weight + 10 * _file_tokens(packed), True
                else:  # 32 characters a token stays above Google's 32 tokens a second for sound at 8 kbit/s
                    weight += 10 * -(-len(packed) // 32)
                    no_most = no_most or "video" in part["type"]
            elif isinstance(v, str):
                weight += token_weight(v)
    return (weight, pictures, no_most) if seen else (weight + 10 * UNSEEN_FILE, pictures, True)


def sent_weight(tree) -> SentSize:
    """Every key and text of a JSON value, with the pictures and files in it by their kind."""
    stack, weight, pictures, no_most = [tree], 0, [], False
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            kind = x.get("type")
            if kind in PICTURES:
                inner = x.get("image_url")
                pictures.append((inner if isinstance(inner, dict) else x).get("detail"))
            elif kind in FILES or kind in SOUNDS:
                w, pics, unknown = _media(x)
                weight, no_most = weight + w, no_most or unknown
                pictures.extend(pics)
            else:
                weight += sum(map(token_weight, x))
                stack.extend(x.values())
        elif isinstance(x, list):
            stack.extend(x)
        elif isinstance(x, str):
            weight += token_weight(x)
    return SentSize(weight, tuple(pictures), no_most)


def _json_weight(tree) -> int:
    """The weight of a value written as JSON, its signs included. A loop, because a schema can be nested deeper than
    json.dumps goes."""
    stack, weight = [tree], 0
    while stack:
        x = stack.pop()
        if isinstance(x, dict):
            weight += 20 + sum(40 + token_weight(k) for k in x)  # two braces; two quotes, a colon and a comma each
            stack.extend(x.values())
        elif isinstance(x, list):
            weight += 20 + 10 * len(x)
            stack.extend(x)
        else:
            weight += 20 + token_weight(str(x))
    return weight


def sent_size(body: dict) -> SentSize:
    """The size of a chat request as the caps count it."""
    messages = body.get("messages") or []
    rest = []
    for m in messages:
        rest.append({k: v for k, v in m.items() if k not in ("role", "content")})
        if isinstance(m.get("content"), list):
            rest.extend(p for p in m["content"] if not isinstance(p, dict) or p.get("type") not in ("text", "input_text"))
    parts = sent_weight(rest)
    # The other fields: whatever could be part of the prompt (tools, response_format, prediction ...), as JSON.
    other = [v for k, v in body.items() if k not in ("messages", "model", "user") and v and isinstance(v, (dict, list, str))]
    tools = body.get("tools") if isinstance(body.get("tools"), list) else []
    searches = body.get("web_search_options") is not None or body.get("plugins") or any(
        isinstance(t, dict) and t.get("type", "function") not in ("function", "custom") for t in tools)
    weight = (token_weight(all_text(messages)) + parts.weight + (10 * TOOLS if tools else 0)
              + _json_weight(other))
    return SentSize(weight, parts.pictures, parts.open or bool(searches))


def held_prompt_tokens(body: dict, model: str = "", window: int = 0) -> int:
    return sent_size(body).tokens(model, window)
