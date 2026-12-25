# Trioditis and other LLM routers

Many projects sit between your tools and your models. Most are gateways for teams (LiteLLM, Portkey, Bifrost), routers that choose a model by what the prompt asks (vLLM Semantic Router, Plano, RouteLLM, semantic-router), or privacy layers that keep personal data away from cloud models (PasteGuard). Trioditis does the last two at once, on one person's machine. Its nearest neighbour is RouteLabs Router. What Trioditis adds is a published measure of how often it picks the right route and how often a planted secret still reached a cloud model.

Facts about other projects come from their READMEs, docs and GitHub pages, read on 13 December 2026. Trioditis's come from this repository. Projects change quickly, so check the linked pages before relying on a row. LiteLLM has its own page: [Trioditis and LiteLLM](litellm-comparison.md).

## At a glance

| Project | What it is | Picks a model by reading the prompt | Personal data and secrets | Published figures | Local models | Claude Code |
|---|---|---|---|---|---|---|
| **Trioditis** | Router for one machine | Yes: keywords, tool names, local embeddings | Built-in detectors; kept local or refused | Route accuracy, leak rate | Ollama, llama.cpp, LM Studio | Passed through, not checked |
| [RouteLabs Router](https://github.com/routelabsai/router) | Router for one machine | Local first, escalates when needed | Built-in detectors; kept local, optional scrubbing | A test suite you run | Ollama | Routed |
| [PasteGuard](https://github.com/sgasser/pasteguard) | Privacy proxy | No | Masked by default, or kept local | None found | Ollama, vLLM, llama.cpp | Supported |
| [LiteLLM](https://github.com/BerriAI/litellm) | Gateway for teams | Auto Routing (beta): four tiers | You write the detector; rerouted or masked | Its own benchmark | Ollama | Passed through |
| [vLLM Semantic Router](https://github.com/vllm-project/semantic-router) | Routing layer | Yes: signals and classifiers | Can block or redirect | RouterArena | Not mentioned | A blog post |
| [claude-code-router](https://github.com/musistudio/claude-code-router) | Gateway for coding agents | Rules you set | None | None | Any compatible endpoint | Built for it |
| [Plano](https://github.com/katanemo/plano) | Proxy for agent apps | Yes: a routing model, hosted by default | Jailbreak and moderation filters | Authors' paper | Not mentioned | Not mentioned |
| [RouteLLM](https://github.com/lm-sys/RouteLLM) | Research framework | Yes: strong or weak model | None | Authors' benchmark, RouterArena | Partly | No |
| [semantic-router](https://github.com/aurelio-labs/semantic-router) | Python library | Yes: similarity to examples | None | None | Fully local | No |

## Each project in brief

- **Trioditis** (Apache-2.0, Python). Picks a route by keywords, tool names, then similarity to example prompts with a local embedding model; optionally a local model picks. Its detectors find emails, cards, IBANs, API keys, private keys and passwords; a flagged prompt stays on local models or is refused. On 315 held-out prompts it picked the labelled route for 65.1% ([method](route-accuracy.md)); in the [leak test](leak-test.md) of version 1.1.0's detectors, 1 of 105 planted values reached a cloud model. Claude Code's requests go to Anthropic as sent.
- **RouteLabs Router** (MIT, Python). A "privacy-first inference control plane for coding agents" that aims to "keep easy and sensitive work local, escalate only when needed". It has "automatic local preference for obvious sensitive or code-like content"; its test cases cover emails, phone numbers, identifiers, card patterns and secret-like tokens. A `private` flag means "keep this request local; never fall back to cloud". Its [privacy suite](https://github.com/routelabsai/router/blob/main/docs/privacy-benchmark.md) runs on your machine; the README gives no figures. It routes Claude Code's requests through `/v1/messages`.
- **PasteGuard** (Apache-2.0, TypeScript). Masks names, locations, emails, phone numbers, cards, IBANs, API keys, private keys, passwords and more, then restores them in the answer. [Route Mode](https://pasteguard.com/docs/concepts/route-mode) sends a prompt with personal data to a local model and the rest to OpenAI or Anthropic. Its README names Claude Code.
- **LiteLLM** (MIT; `enterprise/` has its own licence). Auto Routing, in beta, sorts each prompt into one of four tiers. You write the detector yourself; a guardrail can send a flagged prompt to an on-prem model, or Presidio can mask it. Its own benchmark gives 95.00% for one classifier on 80 cases it wrote, and says the labels were "not independently reviewed". Details: [Trioditis and LiteLLM](litellm-comparison.md).
- **vLLM Semantic Router** (Apache-2.0, Go). Signals, including learned classifiers, feed decision rules. Its [PII signal](https://vllm-sr.ai/docs/v0.4/tutorials/signal/learned/pii/) lets rules "block, downgrade, or isolate risky traffic", and its docs call it "not a substitute for redaction". On RouterArena: 77.18% accuracy at $0.42 per 1,000 queries. A blog post (10 November 2026) covers running it inside Claude Code.
- **claude-code-router** (MIT, TypeScript). One local endpoint for Claude Code and other coding agents, with routing rules, fallbacks and logs. Speaks OpenAI, Anthropic and Gemini formats, among others. Nothing on personal data in its README.
- **Plano** (Apache-2.0). Routes by model name, alias or "automatically via preferences" you describe in words. [Preference routing](https://docs.planoai.dev/guides/llm_router.html) "uses the Plano-Orchestrator model", on a hosted endpoint unless you run the model yourself; the self-hosting steps serve [Arch-Router-1.5B](https://huggingface.co/katanemo/Arch-Router-1.5B), which has its own research licence. Arch-Router's authors report state-of-the-art results in their [paper](https://arxiv.org/abs/2506.16655). Offers jailbreak and moderation filters.
- **RouteLLM** (Apache-2.0, Python; last commit August 2024). A trained router chooses between one strong and one weak model. Its authors report "up to 85%" lower cost at "95% GPT-4 performance" on MT Bench; RouterArena gives it 47.04%. It has a guide for Ollama, but two of its routers need an OpenAI key for embeddings.
- **semantic-router** (MIT, Python). A library that matches a prompt to example prompts by embedding similarity, the same idea as Trioditis's third step. Runs fully local with FastEmbed.

## Closest to Trioditis

- **RouteLabs Router** has the same shape: one local endpoint, sensitive work kept local, a `/v1/route` endpoint that shows a decision without running it, a cloud budget, and five direct dependencies, four of them the same as Trioditis's. The differences: it keeps work local and escalates to the cloud when needed, while Trioditis sorts each prompt into a route before any model runs. It can scrub personal data and still call the cloud; Trioditis never rewrites a prompt. It routes Claude Code's requests; Trioditis only passes them through. Its privacy suite is a test you run on its own synthetic cases; Trioditis publishes figures from prompts its detectors were never tuned on, with 95% intervals.
- **PasteGuard** catches much the same things as Trioditis's detectors, and more personal data such as names and locations. Its default is to mask and still use the cloud model. Its Route Mode is a switch between one local model and one cloud provider, with no choice by task.
- **vLLM Semantic Router** is the most capable router here that reads the prompt and can act on personal data. It is a larger system, with its own classifier models.

## Where others are ahead

- **Masking.** PasteGuard, and LiteLLM with Presidio, can remove a value and still use the cloud model. Trioditis can only keep the prompt local or refuse it.
- **Trained routing models.** Plano's Arch-Router, RouteLLM and vLLM Semantic Router's classifiers were trained for routing. Trioditis's optional route picker is a general local model with no extra training.
- **Routing Claude Code.** claude-code-router and RouteLabs Router can send Claude Code's requests to other models. Trioditis passes them to Anthropic unchanged.
- **Teams and breadth.** LiteLLM, [Portkey](https://github.com/Portkey-AI/gateway) and [Bifrost](https://github.com/maximhq/bifrost) cover many more providers, with keys, budgets and dashboards for teams. Portkey's conditional routing matches metadata, request parameters and the URL path, not the prompt ([docs](https://portkey.ai/docs/product/ai-gateway/conditional-routing)), and Bifrost lists guardrails among its enterprise features.

## About the numbers

The figures above measure different things and can't be compared with each other. [RouterArena](https://github.com/RouteWorks/RouterArena) scores whether the routed model answered correctly, and at what cost, on a shared question set. Anyone can submit a router's choices and answers by pull request; RouterArena's workflow scores them. Trioditis's 65.1% is whether the router picked the labelled route on its own held-out prompts ([method](route-accuracy.md)). None of the other projects here publishes how often personal data still reached a cloud model, as far as their pages show; Trioditis's [leak test](leak-test.md) does.

## Also seen

- **Smaller projects with the same idea**, each started in 2026 with a few GitHub stars or none when read: [Privacy-Router](https://github.com/Lusifer23444/Privacy-Router), [privacy-llm-gateway](https://github.com/dkruyt/privacy-llm-gateway), [local-llm-router](https://github.com/sarmakska/local-llm-router), [privacy-router](https://github.com/devcomfort/privacy-router) and [ogentic-router](https://github.com/OgenticAI/ogentic-router). Each keeps sensitive prompts on a local model; not reviewed further.
- **Hosted routers**, such as OpenRouter's Auto Router, Not Diamond and Azure's model router, choose a model on their own servers. On RouterArena, Azure's model router scores 72.94% and Not Diamond 60.83%.
- **Left out:** TensorZero (archived on GitHub). Not reviewed in depth: Kong AI Gateway, Envoy AI Gateway (now Agent Router), Cloudflare AI Gateway, Helicone AI Gateway and NVIDIA NeMo Switchyard.
