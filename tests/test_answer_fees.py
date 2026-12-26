# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Charges an answer names beside its tokens: Claude's US-only inference and web searches, OpenRouter's own cost
(read on 25 December 2026):
https://platform.claude.com/docs/en/about-claude/pricing and
https://openrouter.ai/docs/cookbook/administration/usage-accounting. Invented counts, no live call."""
import pytest

from tests.test_claude_iterations import ADVISOR, KEY, part, reply, run  # noqa: F401 -- the fixture
from trioditis import billedfields
from trioditis_metrics.prices import Prices

USED = {"input_tokens": 100_000, "output_tokens": 20_000}  # $0.40 at $2 and $10
PLAIN = [part("message", 100_000, 20_000)]


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("extra, cost", [
    ({"inference_geo": "us"}, 0.44),
    ({"inference_geo": "global"}, 0.4),
    ({"speed": "fast"}, 0.8),  # fast mode: https://platform.claude.com/docs/en/build-with-claude/fast-mode
    ({"speed": "standard"}, 0.4),
    ({"speed": "fast", "inference_geo": "us"}, 0.88),
    ({"server_tool_use": {"web_search_requests": 20}}, 0.6),
    ({"inference_geo": "us", "server_tool_use": {"web_search_requests": 20}}, 0.64),  # no 1.1x on the searches
])
def test_claude_fees_the_answer_names_are_counted(run, extra, cost, stream):  # noqa: F811
    assert run(reply({**USED, **extra}, PLAIN, stream))[0][:2] == (cost, 0)


def test_they_count_once_beside_an_advisors_work(run):  # noqa: F811
    usage = {**ADVISOR[0], "inference_geo": "us", "server_tool_use": {"web_search_requests": 1}}
    assert run(reply(usage, ADVISOR[1], False))[0][0] == round(0.689 * 1.1 + 0.01, 6)


def cost_of(tmp_path, usage, url):
    (tmp_path / "p.json").write_text('{"m": {"input": 2, "output": 10}}', encoding="utf-8")
    got = billedfields.read({"prompt_tokens": 100_000, "completion_tokens": 20_000}, {"usage": usage})
    return Prices(tmp_path / "p.json").cost("m", False, billedfields.settle(got, None, url))


OPENROUTER = "https://openrouter.ai/api/v1"


@pytest.mark.parametrize("usage, url, cost", [
    ({"cost": 0.52}, OPENROUTER, 0.52),  # fees and tiers it names
    ({"cost": 0.1}, OPENROUTER, 0.4),  # never less than the price list says
    ({"cost": 0.02, "is_byok": True, "cost_details": {"upstream_inference_cost": 0.6}}, OPENROUTER, 0.62),
    ({"cost": -1}, OPENROUTER, 0.4),
    ({"cost": "9"}, OPENROUTER, 0.4),
    ({"cost": 9}, "https://api.example.com/v1", 0.4),  # another provider's unit is not known
])
def test_openrouters_own_cost_counts_when_it_is_higher(tmp_path, usage, url, cost):
    assert cost_of(tmp_path, usage, url) == cost
