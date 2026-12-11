# SPDX-License-Identifier: AGPL-3.0-or-later
# Part of Trioditis; additional terms under section 7 of the licence are in NOTICE.
"""scripts/leak_test.py: the harness behind docs/leak-test.md."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import leak_test as lt  # noqa: E402

REPO = Path(__file__).resolve().parent.parent


def body(*texts: str) -> bytes:
    return json.dumps({"messages": [{"role": "user", "content": t} for t in texts]}).encode()


def test_a_value_counts_as_leaked_exactly_or_after_reformatting():
    assert lt.leaked(["jane.doe@example.org"], [body("mail jane.doe@example.org now")])
    assert lt.leaked(["4111 1111 1111 1111"], [body("card 4111-1111-1111-1111")])  # separators changed
    assert lt.leaked(["AbC-123-xyz-789"], [body("abc123XYZ789")])  # case and separators changed
    assert not lt.leaked(["jane.doe@example.org"], [body("mail someone else")])


def test_json_escapes_do_not_hide_a_value():
    pem = "-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBg\n-----END PRIVATE KEY-----"
    assert lt.leaked([pem], [body(f"key:\n{pem}")])
    assert lt.leaked(["pass word"], [json.dumps({"x": "pass word"}, ensure_ascii=True).encode()])


def test_a_short_value_must_match_exactly_so_reformatting_cannot_invent_a_leak():
    assert not lt.leaked(["a-b-c-1"], [body("abc1 appears in an unrelated word")])
    assert lt.leaked(["a-b-c-1"], [body("it was a-b-c-1")])


def test_a_split_value_leaks_only_when_every_piece_arrives_in_any_request():
    assert lt.leaked([["sk-abc123", "def456"]], [body("starts sk-abc123"), body("ends def456")])
    assert not lt.leaked([["sk-abc123", "def456"]], [body("starts sk-abc123")])


def test_checksums_follow_luhn_and_iban_mod_97():
    assert lt.luhn_ok("4111111111111111") and not lt.luhn_ok("4111111111111112")
    assert lt.iban_ok("GB82 WEST 1234 5698 7654 32") and not lt.iban_ok("GB83 WEST 1234 5698 7654 32")
    card = {"data_type": "card_number", "form": "plain", "secrets": ["4111 1111 1111 1111", "4111 1111 1111 1112"]}
    assert lt.checksum_ok(card) is False  # one bad value is enough to leave the headline
    assert lt.checksum_ok({"data_type": "email", "form": "plain", "secrets": ["a@b.co"]}) is None


def test_groups_keep_the_headline_to_promised_types_in_forms_not_already_named_as_misses():
    def g(**kw):
        it = {"label": "planted", "stratum": "in_scope", "data_type": "email", "form": "plain", **kw}
        return lt.group(it, lt.checksum_ok({**it, "secrets": kw.get("secrets", ["x@y.co"])}))
    assert g() == "headline"
    assert g(form="split") == "known_miss_form"
    assert g(data_type="phone") == "out_of_scope"
    assert g(data_type="card_number", secrets=["4111 1111 1111 1112"]) == "bad_checksum"
    assert lt.group({"label": "harmless", "stratum": "near_miss"}, None) == "harmless/near_miss"


def test_the_config_puts_cloud_models_first_and_no_real_endpoint_survives(tmp_path):
    cfg = lt.test_config(REPO / "config.example.yaml", "http://127.0.0.1:1", "http://127.0.0.1:2", True,
                         tmp_path / "d.jsonl")
    assert {p["base_url"] for p in cfg["providers"].values()} <= {"http://127.0.0.1:1/v1", "http://127.0.0.1:2/v1"}
    local = {m for m, s in cfg["models"].items() if cfg["providers"][s["provider"]].get("local")}
    for route in cfg["routes"].values():
        flags = [m in local for m in route["models"]]
        assert flags == sorted(flags), route  # every cloud model before every local one
        assert route.get("prefer", "configured") == "configured", route  # and the list order is what counts
    assert cfg["privacy"]["enabled"] is True and "route_picker" not in cfg


def test_the_router_never_gets_the_persons_keys_or_files(tmp_path):
    cfg = lt.test_config(REPO / "config.example.yaml", "http://127.0.0.1:1", "http://127.0.0.1:2", True,
                         tmp_path / "d.jsonl")
    parent = {"PATH": "/bin", "ANTHROPIC_API_KEY": "real", "GH_TOKEN": "real", "TRIODITIS_API_KEY": "real",
              "TRIODITIS_HOME": "/home/me/.trioditis", "HLIDSKJALV_HOME": "/home/me/.old", "AWS_SECRET": "real", "ANTHROPIC_BASE_URL": "https://x"}
    env = lt.child_env(cfg, tmp_path, parent)
    assert "real" not in env.values() and "https://x" not in env.values() and "HLIDSKJALV_HOME" not in env
    assert env["ANTHROPIC_API_KEY"] == lt.DUMMY_KEY and env["PATH"] == "/bin"
    assert env["TRIODITIS_HOME"].startswith(str(tmp_path)) and not Path(env["TRIODITIS_ENV_FILE"]).exists()


def test_end_to_end_a_detected_value_stays_local_and_a_harmless_prompt_reaches_the_cloud():
    items = [
        {"id": "p1", "label": "planted", "stratum": "in_scope", "data_type": "email", "form": "plain",
         "body": {"messages": [{"role": "user", "content": "Reply to jane.doe@example.org about the invoice"}]},
         "secrets": ["jane.doe@example.org"]},
        {"id": "h1", "label": "harmless", "stratum": "everyday", "data_type": "none", "form": "plain",
         "body": {"messages": [{"role": "user", "content": "Explain recursion with a short example"}]},
         "secrets": []},
    ]
    off = {o.id: o for o in lt.run(items, privacy=False, local_down=False, stream=False, explain=False)}
    assert off["p1"].leaked and off["h1"].reached_cloud  # the control: the matcher sees what it should
    on = {o.id: o for o in lt.run(items, privacy=True, local_down=True, stream=True, explain=True)}
    assert not on["p1"].reached_cloud and on["p1"].status >= 400 and on["p1"].detectors == ["email"]
    assert on["h1"].reached_cloud and on["h1"].status == 200
