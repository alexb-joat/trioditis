# Trioditis and LiteLLM

If you need one gateway for a team, with many providers, per-user keys and an admin UI, use LiteLLM. Use Trioditis if you want a small router for your own machine that keeps the sensitive prompts its detectors find on local models out of the box and shows how often it gets that right.

LiteLLM's facts below come from its own docs, benchmarks, repository and issue tracker, read on 13 December 2026 (LiteLLM 1.115.0 on `main`). Trioditis's facts come from this repository's [README](../README.md). LiteLLM changes fast, so check the linked pages before relying on a row.

## At a glance

| | Trioditis | LiteLLM |
|---|---|---|
| What it is | A router for one person's machine, built around Ollama, with an OpenAI-compatible endpoint | An SDK plus a self-hosted proxy ("AI gateway") for "100+ LLMs", aimed at "platform teams managing LLM access across an organization" ([docs](https://docs.litellm.ai/docs/)) |
| Choosing a model by what the prompt asks | Always on: keywords, tool names, then similarity to example prompts using a local embedding model; an optional local model can pick the route | Auto Routing, marked **[Beta]** "since v1.94.0": a heuristic scorer, an LLM, or a plugin sorts each prompt into one of four tiers (SIMPLE, MEDIUM, COMPLEX, REASONING), with keyword rules checked first ([docs](https://docs.litellm.ai/docs/proxy/auto_routing)) |
| Published accuracy of that choice | 65.1% on 315 held-out prompts (95% interval 59.7–70.1%). A model wrote them from the route descriptions alone, a second model labelled them blind, and the test ran once ([route-accuracy.md](route-accuracy.md)) | LiteLLM's own benchmark page: one classifier it tested, TypeSafe's `jev-1.13.0`, matched the expected tier in 95.00% of 240 runs (80 synthetic cases it wrote, three repeats each), against 73.75% for Claude Haiku 4.5. The page adds: "The expected labels were not independently reviewed", and the results "do not establish general classification accuracy" ([benchmarks](https://docs.litellm.ai/docs/auto_router/benchmarks)). Four tiers and Trioditis's routes are different tasks, so the two figures can't be compared |
| Load-balancing strategies | Per route: listed order, `prefer: cheapest` or `fastest` | `simple-shuffle` (default), `least-busy`, `latency-based-routing`, `usage-based-routing-v2`, `cost-based-routing` and custom strategies, with retries, cooldowns and fallbacks ([docs](https://docs.litellm.ai/docs/routing)) |
| Keeping sensitive prompts off cloud models | Built-in detectors for emails, card numbers, IBANs, API keys, private keys and passwords, plus your own keywords and regexes. A hit limits the request to local models; if none can serve it, the request is rejected. This works without a session id | The Sensitive Data Routing guardrail (`on_sensitive_data: route`) can send a request to an on-prem model instead of blocking it. You write the detector yourself by subclassing `CustomGuardrail`; the only example given is a regex for US SSNs. "If no session ID", it "falls back to blocking the request" ([docs](https://docs.litellm.ai/docs/proxy/guardrails/sensitive_data_routing)) |
| Masking personal data | None. Trioditis routes or rejects; it never rewrites a prompt | A Presidio guardrail can `MASK` or `BLOCK` each entity type. It needs Microsoft's Presidio Analyzer and Anonymizer containers running alongside ([docs](https://docs.litellm.ai/docs/proxy/guardrails/pii_masking_v2)) |
| Measured leak rate | Leak test on the detectors of version 1.1.0: 1 of 105 planted values reached a cloud model (1.0%, 95% interval 0.2–5.2%); no prompt the detectors flagged ever did ([leak-test.md](leak-test.md)) | None found in the pages read |
| Claude Code | Passthrough to `api.anthropic.com` with your own login, no detectors on it | Anthropic passthrough at `<proxy>/anthropic`, using a key held by the proxy or a LiteLLM virtual key ([docs](https://docs.litellm.ai/docs/pass_through/anthropic_completion)). Guardrails are "disabled on pass-through endpoints unless explicitly enabled" ([docs](https://docs.litellm.ai/docs/proxy/pass_through_guardrails)) |
| Spending | Daily and monthly caps (default $1 a day, $15 a month) on routed cloud calls, counted from the prices you give. Over a cap, the route's local model answers, if it has one. Claude Code's passthrough is never blocked | "Virtual keys with per-key/team/user budgets" and spend tracking per key, team and user ([docs](https://docs.litellm.ai/docs/)) |
| Team features | None yet (per-user keys are on the roadmap) | Virtual keys, teams, rate limits, an admin UI, central logging and caching |
| Prompt caching for Claude | Through OpenRouter only: Trioditis adds `cache_control` from a chat's second turn on ([how](spending-and-limits.md#prompt-caching-for-claude-at-openrouter); not tried live). None at Anthropic's own address: Trioditis calls its OpenAI-compatible endpoint, where "Prompt caching is not supported" ([Known limits](../README.md#known-limits)) | Passes `"cache_control": {"type": "ephemeral"}` to Anthropic and reports `cache_creation_input_tokens` ([docs](https://docs.litellm.ai/docs/completion/prompt_caching)). On `/v1/messages`, deployments with built-in Anthropic Messages support "keep forwarding `cache_control` as sent"; when a request is translated for another provider, "`cache_control` blocks are dropped" ([docs](https://docs.litellm.ai/docs/anthropic_unified/native_passthrough)) |
| Ollama | Built around it: answers, embeddings and the route picker can all run on it | Two providers, `ollama/` and `ollama_chat/`; the docs "recommend using ollama_chat for better responses", say "not all ollama models support function calling" and fall back to JSON-mode tool calls ([docs](https://docs.litellm.ai/docs/providers/ollama)). Open on 13 December 2026: streamed tool-call ids replaced with random UUIDs ([#46543](https://github.com/BerriAI/litellm/issues/46543)) and embeddings that ignore `encoding_format` ([#42426](https://github.com/BerriAI/litellm/issues/42426)) |
| Added latency | Median 4.9 ms, 95th percentile 20.6 ms: one laptop, 8 clients at once for an hour ([Known limits](../README.md#known-limits)) | 99th percentile 47 ms at 100 requests a second, 91 ms at 150, 651 ms at 200: LiteLLM 1.110.0 on an 8-vCPU AWS node, read from LiteLLM's own overhead header ([benchmarks](https://docs.litellm.ai/docs/benchmarks)). Different load, hardware and percentiles, so these don't compare directly |
| Native provider formats | OpenAI-style `/chat/completions` only; Anthropic only through the Claude Code passthrough | Many provider-specific routes and pass-through endpoints |
| Explaining a decision | `trioditis explain` and `POST /v1/route` show the route, model and reasons without calling a model | Not covered in the pages read |
| Dependencies | 5 direct, 18 in the lockfile, each pinned by hash | 23 required packages for the SDK; the `proxy` extra adds 48 more ([pyproject.toml](https://github.com/BerriAI/litellm/blob/main/pyproject.toml), counted 13 December 2026) |
| Licence | Apache-2.0 | MIT, except `litellm/enterprise/`, which has its own licence ([LICENSE](https://github.com/BerriAI/litellm/blob/main/LICENSE)) |

## Where LiteLLM is ahead

- **Breadth.** It covers more than 100 providers, has native formats and offers more balancing strategies than Trioditis.
- **Teams.** Trioditis has no virtual keys, per-team budgets or admin UI.
- **Masking.** With Presidio running, LiteLLM can strip a name or number and still use the cloud model. Trioditis can only keep the prompt local or refuse it.
- **Prompt caching.** LiteLLM passes Anthropic's cache markers on, so long Claude conversations can cost less. Trioditis asks for caching only for Claude models at OpenRouter, not at Anthropic's own address.
- **Guardrails on passthrough.** LiteLLM can run guardrails on pass-through endpoints if you turn them on. Trioditis's Claude Code passthrough runs no detectors.

## Where Trioditis differs

- **Sensitive data stays local out of the box.** In LiteLLM you write the detector and need a session id to reroute. In Trioditis the detectors are built in and every request is checked, with no setup and no session needed.
- **It publishes its error rates, from held-out prompts.** Route accuracy and leak rate come with their methods, data and 95% intervals, so you can judge how much to trust it. LiteLLM's Auto Routing figures come from cases its own team wrote, with no interval. `trioditis eval-routes` measures accuracy on your own routes.
- **Small enough to audit.** About 15,800 lines of Python and 18 locked packages.
- **Local first.** Over a cap, a route with a local model falls back to it rather than to an error. It binds to `127.0.0.1`, has no telemetry and lists every network call it makes ([security model](security-model.md)).

## Two LiteLLM incidents worth knowing

These two incidents are the reason Trioditis keeps its dependency list short and pins every package by hash. They are not a reason to distrust LiteLLM today.

- **Compromised releases, 24 March 2026.** The PyPI releases 1.82.7 and 1.82.8 carried a credential stealer. They were live "for about 40 minutes before being quarantined by PyPI". LiteLLM traced the breach to "the Trivy dependency used in our CI/CD security scanning workflow". Since then it has rebuilt its release pipeline, signs its Docker images with cosign and publishes checksums for the releases it audited ([LiteLLM's advisory](https://docs.litellm.ai/blog/security-update-march-2026)).
- **Guardrails lost on fallback, fixed 18 September 2026.** In a dev tag, falling back to another model after a rate limit dropped the first model's guardrails, so an SSN and a phone number reached the provider unmasked. The fix was merged before the bug reached any rc or stable release ([PR #41783](https://github.com/BerriAI/litellm/pull/41783)). Trioditis applies its local-only limit before it builds the model list, so a fallback can only choose a local model.

## Not checked

- An independent measurement of LiteLLM's added latency. The only one found ran LiteLLM against Bifrost on Bifrost's own benchmark code, so it is left out.
- An independent evaluation of Auto Routing. None was found.
- How LiteLLM behaves with Ollama in practice. The rows above come from its docs and issue tracker, not from running it.
