# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Tokens with a prefix of their own, pasted bare. Every value is invented and put together at run time, so no
key-like string stands in this file."""

from __future__ import annotations

import base64
import random
import string
import time
import tracemalloc
import urllib.parse
from pathlib import Path

import pytest

from trioditis.config import Privacy
from trioditis.router import scan_text
from trioditis.security import _BUILTIN, detect_sensitive

PRIVACY = Privacy()
AN = string.ascii_letters + string.digits
LOW = string.ascii_lowercase + string.digits
UP = string.ascii_uppercase + string.digits
HEX = "0123456789abcdef"
URL = AN + "_-"
B64 = AN + "+/"
BECH = "QPZRY9X8GF2TVDW0S3JN54KHCE6MUA7L"
BASE32 = string.ascii_uppercase + "234567"
NUM = string.digits


def _j(*parts: str) -> str:
    return "".join(parts)


# kind -> (detector, maker). A maker takes a random.Random and returns one value.
def _v(*spec):
    """A maker from parts: a string is literal, a pair (alphabet, length) is that many random characters."""
    return lambda r: "".join(p if isinstance(p, str) else "".join(r.choices(p[0], k=p[1])) for p in spec)


KINDS = {
    "google_client_secret": ("api_key", _v(_j("GOC", "SPX-"), (URL, 28))),
    "google_access_token": ("api_key", _v(_j("ya", "29."), (URL, 120))),
    "google_refresh_token": ("api_key", _v(_j("1/", "/0"), (URL, 100))),
    "aws_temporary_id": ("api_key", _v(_j("AS", "IA"), (BASE32, 16))),
    "slack_app": ("api_key", _v(_j("xa", "pp-1-A"), (UP, 10), "-", (NUM, 13), "-", (HEX, 64))),
    "slack_app_rotating": ("api_key", _v(_j("xoxe.xa", "pp-1-"), (UP, 160))),
    "slack_client": ("api_key", _v(_j("xo", "xc-"), (NUM, 12), "-", (NUM, 12), "-", (NUM, 13), "-", (HEX, 64))),
    "slack_cookie": ("api_key", _v(_j("xo", "xd-"), (AN, 60), "%2F", (AN, 60), "%3D")),
    "slack_legacy_o": ("api_key", _v(_j("xo", "xo-"), (NUM, 11), "-", (NUM, 11), "-", (NUM, 11), "-", (HEX, 10))),
    "slack_workflow": ("api_key", _v(_j("xw", "fp-"), (NUM, 11), "-", (AN, 30))),
    "slack_workflow_hook": ("api_key", _v(_j("https://hooks.sla", "ck.com/workflows/"), (AN, 48))),
    "discord_webhook": ("api_key", _v(_j("https://disc", "ord.com/api/webhooks/"), (NUM, 19), "/", (URL, 68))),
    "cerebras": ("api_key", _v(_j("cs", "k-"), (LOW, 48))),
    "perplexity": ("api_key", _v(_j("pp", "lx-"), (AN, 48))),
    "tavily": ("api_key", _v(_j("tv", "ly-"), (AN, 32))),
    "tavily_dev": ("api_key", _v(_j("tv", "ly-dev-"), (AN, 32))),
    "firecrawl": ("api_key", _v(_j("f", "c-"), (HEX, 32))),
    "apify": ("api_key", _v(_j("apify_", "api_"), (AN, 36))),
    "nvidia": ("api_key", _v(_j("nv", "api-"), (URL, 64))),
    "docker_personal": ("api_key", _v(_j("dckr_", "pat_"), (URL, 27))),
    "docker_org": ("api_key", _v(_j("dckr_", "oat_"), (URL, 32))),
    "tailscale_auth": ("api_key", _v(_j("ts", "key-auth-k"), (AN, 8), "CNTRL-", (AN, 32))),
    "tailscale_api": ("api_key", _v(_j("ts", "key-api-k"), (AN, 8), "CNTRL-", (AN, 32))),
    "tailscale_client": ("api_key", _v(_j("ts", "key-client-k"), (AN, 8), "CNTRL-", (AN, 32))),
    "tailscale_scim": ("api_key", _v(_j("ts", "key-scim-"), (AN, 12), "-", (AN, 32))),
    "azure_identifiable": ("api_key", _v((B64, 76), _j("+A", "St"), (B64, 5), "Q==")),
    "azure_labelled": ("api_key", _v(_j("Account", "Key="), (B64, 86), "==;")),
    "age": ("private_key", _v(_j("AGE-SECRET-", "KEY-1"), (BECH, 58))),
    "age_pq": ("private_key", _v(_j("AGE-SECRET-", "KEY-PQ-1"), (BECH, 58))),
    "artifactory_key": ("api_key", _v(_j("AK", "Cp"), (AN, 69))),
    "artifactory_reference": ("api_key", _v(_j("cm", "Vmd"), (AN, 59))),
    "bedrock": ("api_key", _v(_j("AB", "SK"), (B64, 128))),
    "clickhouse": ("api_key", _v(_j("4b", "1d"), "Zq", (AN, 36))),
    "clojars": ("api_key", _v(_j("CLOJ", "ARS_"), (LOW, 60))),
    **{f"gitlab_{p}": ("api_key", _v(_j("gl", p, "-"), (URL, n)))
       for p, n in (("ffct", 20), ("ft", 20), ("imt", 25), ("agent", 50), ("oas", 64), ("rtr", 30), ("jsrt", 30),
                    ("wt", 30), ("hcat", 30))},
    "gitlab_registration": ("api_key", _v(_j("GR13", "48941"), (URL, 20))),
    "grafana_api": ("api_key", _v(_j("eyJr", "Ijoi"), (AN, 90))),
    "grafana_cloud": ("api_key", _v(_j("gl", "c_"), (B64, 60))),
    "infracost": ("api_key", _v(_j("ic", "o-"), (AN, 32))),
    "octopus": ("api_key", _v(_j("AP", "I-"), "7Q", (UP, 24))),
    "planetscale_oauth": ("api_key", _v(_j("pscale_", "oauth_"), (AN, 43))),
    "planetscale_token": ("api_key", _v(_j("pscale_", "tkn_"), (AN, 43))),
    "planetscale_password": ("api_key", _v(_j("pscale_", "pw_"), (AN, 43))),
    "prefect": ("api_key", _v(_j("pn", "u_"), (AN, 36))),
    "pulumi": ("api_key", _v(_j("pu", "l-"), (HEX, 40))),
    "readme": ("api_key", _v(_j("rd", "me_"), (LOW, 70))),
    "rubygems": ("api_key", _v(_j("ruby", "gems_"), (HEX, 48))),
    "scalingo": ("api_key", _v(_j("tk-", "us-"), (URL, 48))),
    "sentry_user": ("api_key", _v(_j("sntr", "yu_"), (HEX, 64))),
    **{f"settlemint_{k}": ("api_key", _v(_j("sm_", k, "_"), (AN, 16))) for k in ("aat", "pat", "sat")},
}


@pytest.mark.parametrize("kind", KINDS)
def test_forty_of_forty(kind):
    name, make = KINDS[kind]
    rng = random.Random(kind)
    missed = sum(name not in detect_sensitive(f"use {make(rng)} for the call", PRIVACY) for _ in range(40))
    assert missed == 0


@pytest.mark.parametrize("text", [
    "rfc-" + "3f9a" * 8,  # "fc-" inside a longer word
    "the pplx-api docs, tvly-YOUR_API_KEY and fc-YOUR-API-KEY",
    _j("nv", "api-") + "x" * 64,  # a masked sample
    _j("disc", "ord.com/api/webhooks/{webhook.id}/{webhook.token}"),
    "see path/1//" + "abcdefgh" * 6,
    "AccountKey=<your-account-key>;",
    _j("Account", "Key=") + "Eby8vdM02x" + "a1B2" * 19 + "==",  # Azurite's published development key starts so
    "sha512-" + "Ab3+" * 21 + "Zw==",
    "API-REFERENCEDOCUMENTATIONSECTION",
    "ASIAPACIFICOPERATIONS", "ASIASOUTHEASTREGIONS", "ASIAPACIFICREGIO2024",
    "my home is /home/sample/projects, the redis key is user:100234:17",
])
def test_harmless_neighbours(text):
    assert detect_sensitive(text, PRIVACY) == []


@pytest.mark.parametrize("unit", [
    "pplx-", "nvapi-", "tskey-auth-", "tskey-", "xapp-1-", "xapp-1-AAAAAA-111111-", "xoxd-", "1//", "ya29.",
    "discord.com/api/webhooks/", "discord.com/api/webhooks/1234567890123456789/", "hooks.slack.com/workflows/",
    "AccountKey=", "account_key ", "+ASt", "AGE-SECRET-KEY-", "API-", "4b1d", "eyJrIjoi", "tvly-ab-", "gldt-",
    "ABSK", "A", "a1",
])
def test_long_hostile_input_stays_fast(unit):
    text = unit * (100_000 // len(unit))
    start = time.perf_counter()
    detect_sensitive(text, PRIVACY)
    assert time.perf_counter() - start < 5


# The two forms of a base32 temporary AWS key id that the letter-after-a-digit rule passed.
@pytest.mark.parametrize("tail", ["QZRTWMPLKDXN2345", "QZRTWMPLKDXNVBHJ"], ids=["digits_last", "letters_only"])
def test_temporary_aws_id_without_a_letter_after_a_digit(tail):
    assert detect_sensitive(_j("use AS", "IA", tail, " now"), PRIVACY) == ["api_key"]


# A refresh token as JSON with escaped slashes writes it, and as a form body does.
@pytest.mark.parametrize("lead", [_j("1\\/", "\\/0"), _j("1%2F", "%2F0"), _j("1%2f", "%2f0")], ids=["json", "form", "form_lower"])
def test_google_refresh_token_with_escaped_slashes(lead):
    make, rng = _v(lead, (URL, 100)), random.Random(lead)
    missed = sum("api_key" not in detect_sensitive(f'{{"refresh_token_value": "{make(rng)}"}}', PRIVACY) for _ in range(40))
    assert missed == 0


# What the two Google patterns found in code: a property of a variable called ya29, and a comment after a floor division.
@pytest.mark.parametrize("text", [_j("ya", "29.getElementsByTagNameNS(uri, name)"),
                                  _j("x = n 1/", "/max_results_per_page_for_the_public_search_api")])
def test_google_shapes_leave_code_alone(text):
    assert detect_sensitive(text, PRIVACY) == []


def test_gitlab_session_cookie():
    value = _v(_j("_gitlab_", "session="), (HEX, 32))(random.Random("cookie"))
    assert detect_sensitive(f"Cookie: {value}; path=/", PRIVACY) == ["api_key"]


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


# The same token as a JSON log, a form body, a wrapped message or a Base64 field writes it.
FORMS = {
    "after_literal_newline": lambda v: "first line\\n" + v + "\\nlast",
    "after_%3D": lambda v: "q=x%3D" + urllib.parse.quote(v, safe="") + "&y=1",
    "url_encoded": lambda v: "x=" + urllib.parse.quote(v, safe="") + "&y=1",
    "json_escaped_slashes": lambda v: f'{{"value": "{v}"}}'.replace("/", "\\/"),
    "glued_to_cyrillic": lambda v: f"ключ{v}",
    "base64": lambda v: "data: " + _b64("SETTING=" + v + "\n"),
    "base64_urlsafe_alone": lambda v: "blob " + base64.urlsafe_b64encode(v.encode()).decode().rstrip("="),
    "two_lines": lambda v: v[:len(v) // 2] + "\n" + v[len(v) // 2:],
    "two_lines_backslash": lambda v: v[:len(v) // 2] + "\\\n" + v[len(v) // 2:],
    # as the `base64` command prints a settings file: lines of 76, the token across two of them
    "base64_wrapped": lambda v: base64.encodebytes(("# " + "x" * 40 + "\nSETTING=" + v + "\n").encode()).decode(),
}


@pytest.mark.parametrize("form", FORMS)
def test_a_token_in_another_form(form):
    missed = []
    for kind, (name, make) in KINDS.items():
        value = make(random.Random(kind))
        if name not in detect_sensitive(FORMS[form](value), PRIVACY):
            missed.append(kind)
    assert missed == []


@pytest.mark.parametrize("text", [
    "a line that ends in fc-\nand goes on",
    "data: " + base64.b64encode(bytes(range(256)) * 8).decode(),
    "C:\\new\\tools\\readme.txt and 100%25 of it",
    "see path%2F1%2F%2F" + "abcdefgh" * 6,
])
def test_the_other_forms_stay_quiet(text):
    assert detect_sensitive(text, PRIVACY) == []


@pytest.mark.parametrize("unit", ["\\", "\\n", "%", "%2", "%2F", "a\n", "a\\\n", "QUFB", "QUFBQUFBQUFBQUFBQUFBQUFB ", "1\\/\\/"])
def test_long_hostile_escapes_stay_fast(unit):
    text = unit * (100_000 // len(unit))
    start = time.perf_counter()
    detect_sensitive(text, PRIVACY)
    assert time.perf_counter() - start < 5


# Lengths the first patterns missed. Octopus: 26 characters in Gitleaks, also 30 and 31 in Betterleaks, 29 to 34 in
# TruffleHog. Grafana: an old API key is the Base64 of {"k":<32>,"n":<name>,"id":<n>}, 74 characters for a name of one.
@pytest.mark.parametrize("length", [26, 29, 30, 31, 34])
def test_octopus_key_lengths(length):
    value = _v(_j("AP", "I-"), "7Q", (UP, length - 2))(random.Random(length))
    assert detect_sensitive(f"use {value} now", PRIVACY) == ["api_key"]


def test_shortest_grafana_api_key():
    value = _b64(f'{{"k":"{"a1B2" * 8}","n":"x","id":1}}').rstrip("=")
    assert len(value) == 74 and detect_sensitive(f"use {value} now", PRIVACY) == ["api_key"]


# Gitleaks and Betterleaks (MIT) ask for their notice in copies; the wheel takes NOTICE by itself, the image needs a line.
def test_notice_of_the_borrowed_patterns_ships():
    root = Path(__file__).resolve().parents[1]
    notice = (root / "NOTICE").read_text(encoding="utf-8")
    assert "Zachary Rice" in notice and "Permission is hereby granted" in notice and "Nosey Parker" in notice
    assert "COPY LICENSE NOTICE ./" in (root / "Dockerfile").read_text(encoding="utf-8")
    assert "!NOTICE" in (root / ".dockerignore").read_text(encoding="utf-8").splitlines()


# The same forms when the key, or its Base64, is the whole message: `scan_text` puts "content" on the line above it,
# which a plain join of broken lines glued to the key.
MOVED = ("perplexity", "tavily", "apify", "nvidia", "docker_personal", "rubygems", "sentry_user", "planetscale_token")


def _cut(key: str, mark: str) -> str:
    return key[: len(key) // 2] + mark + key[len(key) // 2:]


def _wrapped(key: str, width: int, mark: str) -> str:
    text = base64.b64encode(f"use {key} for the call, then report back to the whole team today".encode()).decode()
    return mark.join(text[i:i + width] for i in range(0, len(text), width))


WHOLE_MESSAGE = {
    "broken_lf": lambda k: _cut(k, "\n"),
    "broken_crlf": lambda k: _cut(k, "\r\n"),
    "base64_64": lambda k: _wrapped(k, 64, "\n"),
    "base64_76_crlf": lambda k: _wrapped(k, 76, "\r\n"),
    "base64_written_newlines": lambda k: _wrapped(k, 64, "\\n"),
    "broken_written_newline": lambda k: _cut(k, "\\n"),
    "after_underscore": lambda k: f"backup_{k}",
    "colour_codes": lambda k: f"\x1b[32m{k}\x1b[0m",
    "written_colour_codes": lambda k: f"\\x1b[32m{k}\\x1b[0m",
    "written_quote": lambda k: f"\\u0022{k}\\u0022",
    "written_equals": lambda k: f"key\\u003d{k}",
    "written_ampersand": lambda k: f"a\\u0026{k}",
    "written_hex_equals": lambda k: f"key\\x3d{k}",
}


@pytest.mark.parametrize("form", WHOLE_MESSAGE)
@pytest.mark.parametrize("kind", MOVED)
def test_a_key_that_is_the_whole_message(kind, form):
    name, make = KINDS[kind]
    rng = random.Random(kind + form)
    missed = 0
    for _ in range(10):
        body = {"model": "auto", "messages": [{"role": "user", "content": WHOLE_MESSAGE[form](make(rng))}]}
        missed += name not in detect_sensitive(scan_text(body), PRIVACY)
    assert missed == 0


def _cpu_seconds(rule, text: str) -> float:
    spans = []
    for _ in range(3):
        start = time.process_time()
        rule.search(text)
        spans.append(time.process_time() - start)
    return min(spans)


@pytest.mark.parametrize("unit", ["-eyJ" + "a" * 6, "-eyJ", "-eyJ" + "a" * 20 + ".eyJ"])
def test_the_api_key_rule_grows_in_line_with_the_length(unit):
    """Four times the text may take about four times as long; read again from every "-eyJ" it took sixteen."""
    short, long = (_cpu_seconds(_BUILTIN["api_key"], unit * (n // len(unit))) for n in (50_000, 200_000))
    assert long < 8 * short + 0.05


def test_a_jwt_is_still_found_around_eyj_inside_it():
    part = "eyJ" + "a1B2" * 5
    for header in (part, part + "-eyJab", "eyJ" + "a1B2" + "-eyJ" + "c3D4" * 3, "x-" + part):
        assert detect_sensitive(f"use {header}.{part}.{'e5F6' * 5} now", PRIVACY) == ["api_key"], header


def test_a_run_of_backslashes_is_read_once():
    """Read again from every backslash, 50,000 of them held one request for almost half a minute."""
    text = "[" + "\\" * 50_000
    start = time.process_time()
    detect_sensitive(text, PRIVACY)
    assert time.process_time() - start < 1


def test_a_long_jwt_like_run_takes_little_memory():
    """Base64 of JSON starts with "eyJ"; a repeat that can step back kept about 60 bytes for each character."""
    text = "eyJ" + "a" * 500_000
    tracemalloc.start()
    try:
        _BUILTIN["api_key"].search(text)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 1_000_000


# Lists of names with a word such as ASIA or hf_xet first. With the lines joined, each looked like a key broken over lines.
@pytest.mark.parametrize("text", [
    "ASIA\nAFRICA\nANTARCTICA",
    "ASIA\nAFRICA\nANTARCTICA\nEUROPE\n",
    "ASIA\nEUROPE\nOCEANIA\nUSA\n",
    "hf_xet\ntransformers\nsentencepiece\nprotobuf\n",
    "pypi-attestations\npyproject-hooks\nrequests-toolbelt\nreadme-renderer\ntwine\n",
    "secret_key\nusername\ndisplayname\nemailverified\nlastloginat\ncreatedat\n",
    "sk-101\nsk-102\nsk-103\nsk-104\nsk-105\n",
], ids=["continents", "continents_4", "regions", "requirements_hf", "requirements_pypi", "columns", "ticket_ids"])
def test_a_list_of_names_is_no_key_broken_over_lines(text):
    asked = f"What does this list mean?\n\n{text}"
    for form in (text, asked):
        assert detect_sensitive(form, PRIVACY) == [], form
        assert detect_sensitive(scan_text({"messages": [{"role": "user", "content": form}]}), PRIVACY) == [], form


# Real keys broken over lines stay caught: a temporary AWS id with and without digits, broken after its prefix or
# inside it, and keys whose first line holds only lowercase letters.
@pytest.mark.parametrize("text", [
    _j("AS", "IA\nQZRTWMPLKDXNVBHJ"), _j("AS", "IAQZRT\nWMPLKDXNVBHJ"), _j("AS", "IA\nQZRTWM\nPLKDXNVBHJ"),
    _j("AS", "IA\nQZRTWMPL\nKDXN2345"), _j("AS", "IAQ7RT\nWM3LKDXNVBHJ"),
    _j("h", "f_qwe\nrtyuiopasdfghjklzxcvbnmQwErTyUiOp"), _j("h", "f_qwe\nrtyuiopasdfghjklzxcvbnmqwerty7uiop"),
    _j("s", "k-proj-abcd\nq7Rt\nWm3LkDxNvBhJ5pQz"),
    # three keys below each other, each broken in two
    "\n".join(_j("s", f"k-{a}Rt7\nWm3LkDxNvBhJ5pQz{a}") for a in ("Ab1", "Cd2", "Ef3")),
])
def test_a_real_key_broken_over_lines_is_still_caught(text):
    for form in (text, f"What does this do?\n\n{text}\n"):
        assert detect_sensitive(form, PRIVACY) == ["api_key"], form


# A Redis address with no user name whose password is filled in by the program.
REDIS = _j("redis", "://:")


@pytest.mark.parametrize("value", [
    "{password}", "{redis_password}", "{{redis_password}}", "{{.Values.redis.password}}", "${config.redis.password}",
    "${process.env.REDIS_PASSWORD}", "#{password}", "#{ENV['REDIS_PASSWORD']}", "{settings.REDIS_PASSWORD}", "{pw}",
    "{redis2_password}", "{quote_plus(password)}", "%(password)s", "{0}", "...", "[password]",
    '"+password+"', "'+config.password+'", '".$password."', "${REDIS_PASSWORD}", "$(REDIS_PASSWORD)", "<password>",
])
def test_a_redis_address_with_a_template_for_its_password_is_quiet(value):
    text = f"url = f\"{REDIS}{value}@localhost:6379/0\""
    assert detect_sensitive(text, PRIVACY) == []
    assert detect_sensitive(scan_text({"messages": [{"role": "user", "content": text}]}), PRIVACY) == []


@pytest.mark.parametrize("value", [
    "Vq7rTgPm2x", "{Vq7rTgPm2x}", "{Vq7rTgPm2x", "pa{ss}word9", "{password}Vq7r", "${Vq7rTgPm2x!", "{Vq7r!TgPm}", "[Vq7rTgPm2x]",
    "hunter22", "redis_password", "%(Vq7r", "....Vq7r",
])
def test_a_redis_address_with_a_real_password_is_caught(value):
    assert detect_sensitive(f"url = \"{REDIS}{value}@cache:6379/0\"", PRIVACY) == ["password_text"]
