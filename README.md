<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/alexb-joat/trioditis/main/docs/img/banner-dark.svg">
  <img alt="Trioditis: one endpoint, a route for every prompt" src="https://raw.githubusercontent.com/alexb-joat/trioditis/main/docs/img/banner-light.svg" width="720">
</picture>

**A security-first router for LLMs.** One OpenAI-compatible endpoint that picks a route and a model for each prompt, whether local (Ollama, llama.cpp, LM Studio), cloud (Claude, GPT, OpenRouter) or legacy, and keeps a prompt in which its detectors find an email, card number, key or password away from cloud models.

For developers who run models locally (Ollama, llama.cpp's `llama-server` or LM Studio), with or without cloud keys, and want their editor, chat app and scripts to share one local address.

[![ci](https://github.com/alexb-joat/trioditis/actions/workflows/ci.yml/badge.svg)](https://github.com/alexb-joat/trioditis/actions/workflows/ci.yml)
[![codeql](https://github.com/alexb-joat/trioditis/actions/workflows/codeql.yml/badge.svg)](https://github.com/alexb-joat/trioditis/actions/workflows/codeql.yml)
![python](https://img.shields.io/badge/python-3.11%2B-3776AB)
![platforms](https://img.shields.io/badge/platform-linux%20%7C%20macOS%20%7C%20windows-555)
[![license](https://img.shields.io/badge/license-Apache--2.0-blue)](https://github.com/alexb-joat/trioditis/blob/main/LICENSE)

[Quick start](#quick-start) &nbsp;·&nbsp; [Help measure](#help-measure) &nbsp;·&nbsp; [How it routes](#how-a-request-is-routed) &nbsp;·&nbsp; [Connect your tools](#connect-your-tools) &nbsp;·&nbsp; [Security](#security-at-a-glance) &nbsp;·&nbsp; [Docs](#documentation)

<sub><i>Trioditis: Hecate of the three ways, who stands where the road splits and decides who goes where.<br>Every prompt reaches the same crossroads here: a local model, a cloud model, or no further.</i></sub>

</div>

## See it decide

<img alt="A recording of four requests through Trioditis, each lighting one way at a crossroads: a coding question goes to a local model, a prompt with a card number is kept on a local model, a request for a cloud model with a card number in it is refused, and Claude Code passes through to Anthropic." src="https://raw.githubusercontent.com/alexb-joat/trioditis/main/docs/img/demo.gif" width="880">

Four real requests through a running Trioditis with no cloud key set, replayed faster than they ran. A coding question is answered by a local model. A prompt with a card number stays on a local model. The same kind of prompt, sent to `claude-sonnet` by name, is refused with a 422. Claude Code, pointed at the same address, goes through the passthrough: its request is sent to Anthropic as sent, with your own credential, and is neither routed nor checked by the detectors.

With an Anthropic key in `.env`, `trioditis explain` shows where a prompt would go and why, without calling any model. Here the coding question goes to Claude Sonnet, with a local model as fallback, and the prompt with a card number stays on a local model. Real output from the example config, with some fields left out (`…`):

```text
$ trioditis explain "Why does my python function raise KeyError?"
{
  "route": "code",
  "model": "claude-sonnet",
  "fallbacks": [
    "local-coder"
  ],
  "reasons": [
    "keywords matched route code (score 2)"
  …
}
$ trioditis explain "My card is 4111 1111 1111 1111, why was it declined?"
{
  "route": "quick",
  "model": "local-general",
  …
  "reasons": [
    "sensitive content (card_number) -> local models only",
    "no strong signal -> default route quick",
    "skip claude-haiku: cloud model blocked (local-only)"
  ],
  …
}
```

**You can measure it too.** After the [quick start](#quick-start), one command runs the route picker and the router on the labelled test prompts that ship with Trioditis, against your local model server, and writes the numbers to a file. It asks before sharing anything, and the default is No ([what it runs and what the file holds](#help-measure)):

```bash
trioditis results
```

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/alexb-joat/trioditis/main/docs/img/routing-dark.svg">
  <img alt="Clients send requests to Trioditis on 127.0.0.1:8787. It checks privacy, picks a route, filters models and calls with fallback to local, cloud or legacy models." src="https://raw.githubusercontent.com/alexb-joat/trioditis/main/docs/img/routing-light.svg" width="880">
</picture>

## Why Trioditis

- **Private by default.** A prompt in which the detectors find an email, card number, key or password goes to a local model or is rejected. Detectors are patterns and miss some: in the [leak test](https://github.com/alexb-joat/trioditis/blob/main/docs/leak-test.md) of 7 December 2026, run on the detectors of version 1.1.0 (changed since, not measured again), on 300 new prompts from a writer that never saw them, 1 of 105 planted values reached a cloud model (1.0%, 95% interval 0.2–5.2%; the round before, on other prompts, 2 of 96), and no prompt they flagged ever did. The Claude Code passthrough runs no detector: its requests go to Anthropic as sent.
- **Cost-aware.** Daily and monthly caps on routed cloud calls, counted from the prices you give, with automatic local fallback, plus per-provider limits and live spend.
- **Small and auditable.** About 20,000 lines of Python. Five direct dependencies, 18 packages in the lockfile, each pinned by hash. No LiteLLM, no LangChain, no telemetry (the lockfile's `opentelemetry-api` comes with FastAPI; nothing in Trioditis sets up an exporter).
- **Shows its work.** `serve` prints one line per request: the route, the model, where it ran (local, or which cloud provider) and which detector kept a prompt local. `trioditis watch` shows the same lines from another terminal, and `logging.show_work_in_reply: true` adds one to the end of each text answer. Routed answers also name their route and model in response headers. A log records the reasons, with no prompt text unless you set `logging.log_prompts: true`. Claude Code's requests through the passthrough get no line and no headers.

## How it compares

Team gateways such as LiteLLM, Portkey and Bifrost cover many providers, and LiteLLM and Bifrost can also pick a model by how complex the prompt is. PasteGuard masks personal data before it reaches the cloud. vLLM Semantic Router and Plano choose a model by reading the prompt, and LocalAI does that and masks too. Trioditis chooses by the prompt and keeps flagged prompts local, on one machine, as a few smaller projects do; of those reviewed in depth, the closest is RouteLabs Router. Trioditis publishes how often it picks the labelled route and how often a planted secret still reached a cloud model, with method, data and 95% intervals. [Full comparison](https://github.com/alexb-joat/trioditis/blob/main/docs/comparison.md) · [LiteLLM in detail](https://github.com/alexb-joat/trioditis/blob/main/docs/litellm-comparison.md)

## Quick start

**1.** Install [Ollama](https://ollama.com/download) and pull a couple of local models (run it natively, not in Docker). It's a big download, about 7 GB:

```bash
ollama pull llama3.2:3b && ollama pull qwen2.5-coder:7b && ollama pull nomic-embed-text
```

Other models will do: `init` (step 2) writes the ones you have. Already running llama.cpp's `llama-server` or LM Studio? Skip this step; `init` asks them too when Ollama lists no chat model.

No local models, or not yet? Skip this step, and after step 2 put your `ANTHROPIC_API_KEY` in `.env`: every route in the example has a Claude model, so that's enough to start. Those calls cost money (step 4 says how to make the spending caps count them), and a prompt with a card number or a key in it is refused rather than sent.

**2.** Install Trioditis with [pipx](https://pipx.pypa.io/stable/how-to/install-pipx.html) and give it a folder:

```bash
pipx install trioditis
trioditis init --dir ~/trioditis     # writes config.yaml and .env there (owner-only); never overwrites
cd ~/trioditis                       # config.yaml, .env and logs/ are read from the current folder
```

No pipx yet? `sudo apt install pipx` on Ubuntu or Debian, `brew install pipx` on macOS, `py -m pip install --user pipx` on Windows. Then run `pipx ensurepath` (on Windows, `py -m pipx ensurepath`) and open a new terminal.

`init` asks Ollama on this computer which models it has (when it lists no chat model, LM Studio on port 1234 and `llama-server` on port 8080), writes only those into a new `config.yaml`, and prints which model gets which route and why. It sends no prompt. A model it knows no skill of answers general questions only; give it more routes in `config.yaml` if you know it can do more. Models that Ollama names as running elsewhere are left out. Any program can listen on those ports, so `init` marks a server `local: true` only when its list of models looks like that program's own: Ollama gives a size and a fingerprint (hash) for each model, LM Studio (0.3.6 or later) has a second list of its own, and `llama-server` signs its list with its name. Otherwise `init` says so and leaves it out. This check cannot prove who answers. A program that copies the list, or passes your prompts on to another computer, gets through, and your private text then leaves this machine and may cost money. LM Studio's [LM Link](https://lmstudio.ai/docs/developer/core/lmlink) does this on purpose: it can run a model on another of your computers at the same address. An empty Ollama list passes too, because a new Ollama has no models yet, and when nothing listens on Ollama's port the example config still calls it local, ready for when you start it. With no server to write, you get the example config (with `local: false` for Ollama if what answers on its port can't be told to be Ollama); `--no-detect` writes it without asking. Servers on other ports are set up [by hand](https://github.com/alexb-joat/trioditis/blob/main/docs/configuration.md#local-servers-other-than-ollama).

It will see your prompts and hold your keys, so you can first [check that the package on PyPI was built from this repository](https://github.com/alexb-joat/trioditis/blob/main/docs/security-model.md#check-the-copy-you-installed): one command, nothing to install.

Trioditis is under the [Apache License 2.0](#license) from 1.1.1 on. Releases 0.7.0 to 1.1.0 came out under the GNU AGPL-3.0-or-later and releases up to 0.6.0 under MIT; each keeps its licence.

<details>
<summary>Or from a clone, with every package checked against the lockfile's hashes</summary>

`pipx` installs the newest release of every dependency on the day you run it. The clone installs the exact versions in `requirements.txt` and refuses any file whose hash differs. From a clone, write `python -m trioditis` wherever these pages say `trioditis`, and run it in the clone, with `--config PATH` for a config elsewhere: Python runs files such as `yaml.py` from the folder you are in, whoever wrote them.

```bash
git clone https://github.com/alexb-joat/trioditis.git && cd trioditis
python3 -m venv .venv && source .venv/bin/activate    # Debian/Ubuntu: sudo apt install python3-venv
pip install --require-hashes --no-deps -r requirements.txt
python -m trioditis init
```

Windows (PowerShell):

```powershell
git clone https://github.com/alexb-joat/trioditis.git; cd trioditis
py -3 -m venv .venv; .\.venv\Scripts\Activate.ps1
pip install --require-hashes --no-deps -r requirements.txt
python -m trioditis init
```

</details>

**3.** Check and run, the same on every system:

```bash
trioditis check     # which local models answer, which cloud keys are set
trioditis serve     # http://127.0.0.1:8787/v1, localhost only
```

While it runs, `serve` prints a line for each request it routes (`--quiet` turns them off; `trioditis watch` shows them in another terminal). From the example config, with stand-in servers in place of Anthropic and Ollama:

```text
16:48:04  code       → claude-sonnet    anthropic · cloud    7 ms  10→5 tok  from python-httpx
16:48:04  reasoning  → local-reasoner   ollama · local       7 ms  10→5 tok  card_number found, kept local  from python-httpx
```

With the models from step 1 pulled and no cloud keys yet, `check` prints:

```text
config OK: 5 models, 4 routes
  local-general            local  ready
  local-coder              local  ready
  claude-sonnet            cloud  missing $ANTHROPIC_API_KEY
  claude-haiku             cloud  missing $ANTHROPIC_API_KEY
  claude-opus              cloud  missing $ANTHROPIC_API_KEY
2 of 5 models confirmed ready; cloud providers are never contacted
embeddings: nomic-embed-text:latest on ollama: ready
spending caps for cloud: $1 a day, $15 a month (defaults; no /home/you/.trioditis/budget.json)
```

`check` may also add notes about the context window of your local models. Follow them: Ollama cuts a prompt longer than its window and answers without an error.

These two chat models cover the `code`, `writing` and `quick` routes. The `reasoning` route has no local model: when no cloud model can answer it, another local model you have does, here `local-general`, a small model that is weaker at maths. To give it one, `ollama pull deepseek-r1:8b` and add the model to `config.yaml` (`init` never changes a file that exists; `check` names the models your server has and the config doesn't). The `X-Trioditis-Model` header and the line `serve` prints name the model that answered.

**4.** Leave `serve` running. Open a second terminal, go to the same folder (`cd ~/trioditis`; from a clone, activate `.venv` there too) and try it:

```bash
trioditis explain "Why does my python function raise KeyError?"     # shows the decision, calls no model
curl -sSi http://127.0.0.1:8787/v1/chat/completions -H 'Content-Type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"Write a regex for UK postcodes"}]}'
trioditis usage --by provider     # where your prompts were answered (ollama is local); refused ones are only in `trioditis watch`
```

In `curl`'s answer, the headers `x-trioditis-route` and `x-trioditis-model` name the route and the model that answered. `Failed to connect` means `serve` isn't running, or runs on another port (`trioditis serve --port`).

Cloud models are optional: add `ANTHROPIC_API_KEY` to `.env`, restart `serve`, and its models join the routes. Add their prices to `~/.trioditis/prices.json` as well ([format](https://github.com/alexb-joat/trioditis/blob/main/docs/spending-and-limits.md#spending-caps-and-call-history)): Trioditis ships no prices, and a call to a model without one counts $0 toward the [spending caps](#spending-and-limits), so they can't stop it. The example config also defines `openai` and `openrouter` providers with no models: to use `OPENAI_API_KEY` or `OPENROUTER_API_KEY`, add a model under `models:` with `provider: openai` (or `openrouter`) and an id from that provider's current model list. A cloud provider without a key is simply skipped.

<details>
<summary>Upgrade or uninstall</summary>

**Upgrade.** Read the [CHANGELOG](https://github.com/alexb-joat/trioditis/blob/main/CHANGELOG.md) first, then run `pipx upgrade trioditis`. From a clone, run `git pull` and the same `pip install --require-hashes` line as above. With Docker, run `docker compose up -d --build`. Restart Trioditis after its files change, also the background service if you run one: a running server keeps part of the old version, while its scan of long prompts may already use the new files. If your `.env` named a database, or a data folder that holds your calls, caps or prices (read up to 1.4.0), cloud calls are held until [you say which data to use](https://github.com/alexb-joat/trioditis/blob/main/docs/spending-and-limits.md#upgrading-from-a-env-that-named-your-data). Upgrading from 0.9.0 or earlier moves the data folder: see [the upgrade notes](https://github.com/alexb-joat/trioditis/blob/main/docs/deployment.md#upgrading-from-090-or-earlier).

**Uninstall.** Apart from paths you name with a flag (such as `--out` or `--prices`) and the `trioditis-results.json` that `trioditis results` writes in the folder you run it from, Trioditis writes only to these four places (and to your Postgres database, if you set `TRIODITIS_DATABASE_URL`):

1. The background service, if you installed one: run its script with `--remove` (`-Remove` on Windows), see [docs/deployment.md](https://github.com/alexb-joat/trioditis/blob/main/docs/deployment.md#run-in-the-background).
2. The program: `pipx uninstall trioditis`, or delete the clone. With Docker: `docker compose down`, then delete the image.
3. Your folder from `trioditis init` (`config.yaml`, `.env` with your keys, `logs/`), or `logs/` next to `docker-compose.yml`.
4. The data folder `~/.trioditis` (or `$TRIODITIS_HOME`): spending, prices, metrics. If you upgraded from 0.9.0 or earlier on Linux or macOS, `~/.hlidskjalv` holds links to these files next to Lunete's own files. `find ~/.hlidskjalv/ -maxdepth 1 -lname '*.trioditis/*'` lists only the links; add `-delete` to remove them. On Windows nothing has moved yet, so the files are still in `%USERPROFILE%\.hlidskjalv`, next to Lunete's.

</details>

## Help measure

Trioditis ships 315 labelled prompts, the public held-out set. One command runs its route picker and its router on them on your machine and writes the numbers to a file you may share:

```bash
trioditis results
```

It needs a local [Ollama](https://ollama.com/download) with two models pulled, as in step 1 of the quick start: the picker, `qwen2.5-coder:7b` unless you choose another with `--model`, and the embeddings model `nomic-embed-text`. Another local OpenAI-style server works too, such as llama.cpp's `llama-server` or LM Studio: give its address with `--base-url` and the picker's id there with `--model`. A `llama-server` started with one model serves only that one, so start a second one with `--embeddings` for `nomic-embed-text` and pass its address with `--embeddings-url`. The fixed prompts and fixed settings are explained in [the held-out test](https://github.com/alexb-joat/trioditis/blob/main/docs/route-accuracy.md).

- **Where the prompts go:** only to the local server at `--base-url` (default `http://localhost:11434/v1`), and to the one at `--embeddings-url` if you give a second one. A server that is not on this machine is refused, proxy variables are ignored, and your `config.yaml` is not read: the settings come from the example config shipped in the package, so results from different machines measure the same thing.
- **What the file holds:** numbers, model names and digests, versions, a hardware summary and the date. It never holds prompt text, file paths, user or host names, or times finer than the date. The whole file is printed, and written to `trioditis-results.json` (choose another name with `--out`; an earlier file there is replaced). With `--own-labels FILE` it also scores your own labelled prompts, as counts only. With `--answers FILE` it writes a second file, kept apart: the route the picker named for each of the 315 public prompts, by row number, so two models can be compared prompt by prompt. It holds no prompt text and never your own labelled prompts, and the share form does not take it.
- **Sharing:** the last question is whether to share the numbers publicly on GitHub, and the default is No. Yes opens GitHub's form in your browser with the numbers filled in; you read them and press Submit, and nothing is sent before that. The program itself sends nothing anywhere except to your local server. Shared numbers are public and released under CC0. `--no-share` skips the question, and it is never asked when the command is not run in a terminal.

## How a request is routed

1. **Privacy check.** Built-in detectors (emails, card numbers, IBANs, API keys, private keys, passwords) plus your own keywords and regexes. A hit restricts the request to local models; if none can serve it, it is rejected rather than leaked.
2. **Pick a route** (`code`, `reasoning`, `writing`, `quick`, or your own): keyword and pattern signals, the names of the tools a coding agent offers (`tool_keywords`), then similarity to each route's example prompts using a *local* embedding model, else the default route. An agent's later turns stay on the route its task started on.
   Optionally, a *local* model picks the route instead (`route_picker:`, off unless configured): on the held-out prompts it chose the labelled route for 231 of 315 against the router's 205, but sends more quick questions to pricier routes. Each conversation's first turn waits for it (every turn, for a client that sends no session id and no tools): on a laptop CPU the median was about 1 s at 100 characters and about 2 s at 200, once the model is loaded. The router still runs and is used when the picker passes `timeout_ms` (2.5 s), fails or names no route. The first turn after the model was unloaded waits those 2.5 s; the model then loads in the background (15 to 21 s on that laptop; Ollama unloads an idle model after 5 minutes by default) and other requests skip the picker until that background call ends: one picker call runs at a time. Requests whose tools match a route's `tool_keywords`, or whose prompt is over `max_chars` (default 200), never reach it, unless `long_prompts: cut` has the picker read the first `max_chars` characters of a longer prompt (how often that names the right route is not measured). The decision log names both routes, and `trioditis eval-routes --log` counts from it how often the two disagreed on your own requests and what that cost ([study](https://github.com/alexb-joat/trioditis/blob/main/docs/route-accuracy.md#a-local-model-picks-the-route-19-november-2026)).
3. **Filter and order models** by what the request needs: vision, tool calling, context length, and whether the provider's key is present. A route can keep its listed order or `prefer: cheapest` (local first, then by this request's estimated cost) or `fastest` (median latency of recent calls); a provider that just answered "too many requests" is tried last until its wait is over.
4. **Call the first model and fall back** on outage, rate limit, missing model, spending cap, or a cloud key the provider refuses (401, 403) or an account out of credit (402). If no model of the route fits, only another route's model or any local one is used; a cloud model that no route lists, such as `claude-opus`, is never reached that way. If a route's local model isn't pulled and the rest of the route can't answer, one other model from the same Ollama's list stands in, never a cloud one; the decision log names both.
5. **Pin the session.** Requests with the same `X-Session-Id` (or `user`) stay on one route (those with tools and those without are kept apart), so agents do not switch models mid-task. One exception: a later prompt that matches a `local_only` route (keyword, pattern, tool name or embeddings example; the route picker is not asked) moves the session to that route. Naming a model, a local one too, pins nothing: a later `auto` request in that session can send its earlier turns to a cloud model, so use `route/<a local_only route>` to keep a session local. A session with no `X-Session-Id`, no `user` and no tools has no pin, so there only the last prompt is matched and earlier turns go wherever it goes; for what must never leave, use a privacy detector.

Responses carry `X-Trioditis-Route` and `X-Trioditis-Model`. `POST /v1/route` or `trioditis explain "…"` shows the decision and reasons without calling an answering model. Both leave out a model that would not answer right now (a cloud model your spending caps hold, a local model that isn't pulled), and say so, but don't notice a server that is down; neither reserves or records anything. `/v1/route` also counts calls still running and asks a configured embeddings model and route picker; `explain` does none of that (it reads the call record and may ask your local servers for their model list), so a prompt with no keyword can go elsewhere under `serve`. Clients can bypass routing with `model: "route/code"` (force a route), `model: "legacy-mistral"` (call a model directly) or the provider's own id, such as `model: "claude-haiku-5-5"`, which pins an exact version; `X-Trioditis-Upstream-Model` names the id the provider was sent.

## Connect your tools

| Client | Settings |
|---|---|
| **Cline** (VS Code) | Provider *OpenAI Compatible*, base URL `http://127.0.0.1:8787/v1`, model `route/code`. Full recipe, including local-model context: [docs/vscode-cline.md](https://github.com/alexb-joat/trioditis/blob/main/docs/vscode-cline.md) |
| **OpenCode** (terminal) | A `trioditis` provider in `opencode.jsonc` with base URL `http://127.0.0.1:8787/v1`, model `trioditis/auto` or `trioditis/route/code`. Full recipe: [docs/opencode.md](https://github.com/alexb-joat/trioditis/blob/main/docs/opencode.md) |
| **Open WebUI, Odysseus, chat UIs** | Add the endpoint `http://127.0.0.1:8787/v1` and pick model `auto`. In a Docker container, `127.0.0.1` is the container itself and the router listens on this machine only, so on Linux `host.docker.internal` can't reach it either: start the container with `--network host` (tested with Open WebUI 0.13.5). Open WebUI's page is then at `http://localhost:8080`, not port 3000, and the endpoint goes under Settings > Connections (admin). Docker Desktop on macOS and Windows is not tested |
| **OpenAI SDKs** | `OpenAI(base_url="http://127.0.0.1:8787/v1", api_key="<your TRIODITIS_API_KEY>")`, or any text as the key while `TRIODITIS_API_KEY` in `.env` is empty, as `init` leaves it |
| **Claude Code** | `ANTHROPIC_BASE_URL=http://127.0.0.1:8787 claude`, or `scripts/claude-t` from a clone, which goes direct if the router is down. Recipe: [docs/claude-code.md](https://github.com/alexb-joat/trioditis/blob/main/docs/claude-code.md) |

Trioditis speaks the OpenAI chat-completions format, which most tools support, and routes those requests. Claude Code speaks Anthropic's Messages format: Trioditis passes those requests to Anthropic unchanged with your own login and counts their tokens (the experimental `effort.claude_code: apply`, off by default and new in 1.1.0, changes one field, the effort, on a session's later requests). It doesn't route them, and Claude Code picks the model. This is for your own login on your own machine: Trioditis is not a hosted service and must not sit in front of other people's subscriptions ([whose login](https://github.com/alexb-joat/trioditis/blob/main/docs/claude-code.md#your-own-login-on-your-own-machine)).

## Spending and limits

Every cloud call Trioditis routes is checked against your daily and monthly caps first (defaults: $1 a day, $15 a month). Trioditis ships no prices: the caps add up the ones you give in `prices.json`. A cloud model without a price counts $0, so the caps can't stop it, unless you set `assume_unpriced_usd` in `budget.json`; `trioditis check` names each one whose key is set. Over a cap, the route's local model answers instead, if it has one; if not, you get a 429, not a bill. Claude Code's passthrough (`/v1/messages`) has no cap and is never blocked: its calls count toward the caps only when they carry an API key in the `x-api-key` header (anything sent as `Authorization: Bearer` is taken for a plan), so set a limit at Anthropic too. `trioditis usage --since 7d --by client` shows what each tool spent. Per-provider caps, provider rate-limit and balance readouts, and call history are in [docs/spending-and-limits.md](https://github.com/alexb-joat/trioditis/blob/main/docs/spending-and-limits.md). `trioditis hardware` suggests which local models fit your computer ([docs/hardware.md](https://github.com/alexb-joat/trioditis/blob/main/docs/hardware.md)).

## Staying current

Each call records why its answer ended, retries and cache use, so `trioditis usage --outcomes` shows each model's error, cut-off and retry rates with 95% intervals. A daily `trioditis refit` (experimental) adds latency and drift charts, and, given a model facts file, names configured models that are deprecated or about to retire and lists new ones worth testing. It changes nothing on its own: [docs/staying-current.md](https://github.com/alexb-joat/trioditis/blob/main/docs/staying-current.md). On a subscription, `trioditis plan import --claude-code` and `usage --plan` (experimental) show tokens per model and effort next to how far the plan's meters rose, from counts only, never text ([Plan usage](https://github.com/alexb-joat/trioditis/blob/main/docs/spending-and-limits.md#plan-usage)).

## Security at a glance

| Risk | Control |
|---|---|
| Hijacked dependency | Five direct dependencies, 18 packages in the lockfile, each hash-pinned (`--require-hashes`, from a clone; `pipx` takes the newest releases), `pip-audit` in CI, Dependabot with a 7-day hold on version updates |
| Router exposed to the network | Binds `127.0.0.1`; refuses any other bind without a 32+ character API key |
| A web page in your browser reaching the router | Without a router key, a foreign `Host` (DNS rebinding), foreign `Origin` or a cross-site `<img>`/`<script>` request gets 403 and a log line; with one, every request except `GET /health` needs the key; POST bodies must be JSON |
| Sensitive data sent to the cloud | Detectors force local-only routing or reject (not for Claude Code through the passthrough, which runs no detector and sends its requests to Anthropic as sent) |
| Key and prompt leakage | Keys only in environment variables; the client's router key is never forwarded; logs hold metadata and a hash, not prompt text (unless you set `logging.log_prompts: true`). The Claude Code passthrough forwards your own Anthropic credential to `https://api.anthropic.com` only (unless you set `TRIODITIS_GATE_UPSTREAM` in its environment; `.env` can't, except through Docker Compose or a Kubernetes Secret, which put the whole file into that environment), and never stores or logs it |
| Open proxy and SSRF | Upstream URLs come only from `config.yaml`; no redirects followed |
| A stranger's `config.yaml` sending your key elsewhere | A key goes to its vendor's address or to this computer; any other pair is off until you run `trioditis trust NAME`. A config still chooses the models and the names their prices go by, and can switch the privacy checks off, so [don't start in a folder you don't trust](https://github.com/alexb-joat/trioditis/blob/main/docs/security-model.md#scope-and-limits) |
| Supply chain | Actions pinned to commit SHAs, workflows read-only except the release jobs (PyPI publishing through OIDC, release files and the container image, on a version tag) and CodeQL's upload of its findings, CodeQL and dependency review on every pull request |

### Every network call

Trioditis has no telemetry, no update check and no remote config. While `trioditis serve` runs, it connects to:

- **The providers in your `config.yaml`**, for the requests you send. Cloud calls use your proxy variables if you set any.
- **`https://api.anthropic.com`**, for Claude Code's requests through the passthrough (or the address in `TRIODITIS_GATE_UPSTREAM`, if you set it in the router's environment).
- **Your local model servers** (`local: true`), never through a proxy: the answers themselves, the embeddings and route-picker calls if you configure them, Ollama's model list (`GET /api/tags`, every 10 minutes, and before a local-only prompt, any chat call to a local model (routed or asked for by name) and each embeddings or picker call, to see which models it runs elsewhere), `POST /api/show` when a routed call has a reasoning effort to decide, after a slow picker call `GET /api/ps`, and with `route_picker.keep_alive_minutes` one prompt-free `POST /api/generate` after each picker answer, to keep the model loaded.
- **Each cloud provider's own account API**, every 5 minutes, only for a provider whose key is set: OpenRouter's key usage with your normal key; Anthropic's and OpenAI's cost reports only if you set an admin key (`admin_key_env`). Read-only `GET` requests that fill the spend readout.
- **Your own Postgres database**, only if you set `TRIODITIS_DATABASE_URL`: the call record goes there instead of `metrics.db`. `usage`, `refit`, `plan import`, `explain` and `check` then connect to it too.

`check`, `explain`, `hardware`, `eval-routes`, `reinforce run` and `results` ask local servers (and your own Postgres where named above; `migrate --to-postgres` copies to it). `init`, when it writes a new `config.yaml`, asks the servers on this computer's usual ports for their models. `oversee`, which runs only when you run it, sends text from your logged Claude Code turns to Anthropic through `claude -p`, unless you give it `--judge ollama:<model>`. `results` can also open GitHub's form in your browser, filled in, if you say yes. The full list is in the [security model](https://github.com/alexb-joat/trioditis/blob/main/docs/security-model.md#which-outbound-calls-exist).

Report a vulnerability privately via [SECURITY.md](https://github.com/alexb-joat/trioditis/blob/main/SECURITY.md). The full design and its limits are in [docs/security-model.md](https://github.com/alexb-joat/trioditis/blob/main/docs/security-model.md).

## Known limits

- The privacy detectors read every text and number in the request, since the whole request is forwarded: messages, tool calls, tool definitions and any other field. They cannot read images, files or audio, so a screenshot or PDF with a card number in it is not caught. They match patterns, so they also miss many values that are split or encoded (17 of 21 got through in the last round of the [leak test](https://github.com/alexb-joat/trioditis/blob/main/docs/leak-test.md), on the 1.1.0 detectors). Since 1.5.0 they find most API keys with a known prefix when the key is encoded once, in Base64 or URL encoding, or cut in two where one message ends and the next begins; a Hugging Face key made only of letters is missed when it is cut or glued to a word before it. Cut in three, with words between the halves, or encoded twice or as hex, such a key can still get through, and so can a card number or an email address split across messages or in Base64. They miss a password of words and a number after "it's", when the password word is in the sentence before (`I keep reusing one password everywhere. Right now it's …`). On harmless prompts that look like secrets they blocked 1 of 75 in the last round, a key file's BEGIN and END lines around a placeholder; a 16-digit id that passes the same checksum as card numbers and starts like one is blocked as a card. Treat them as a safety net ([security model](https://github.com/alexb-joat/trioditis/blob/main/docs/security-model.md)).
- Fallback happens before an answer starts. If a streamed answer breaks halfway (the connection drops, or the stream ends with neither a `finish_reason` nor `[DONE]`), Trioditis does not retry it on another model: it ends the stream with an error event and logs the call as failed.
- Every routed chat request goes to the provider's OpenAI-style `/chat/completions` address. There are no native Anthropic or Gemini adapters for routing; the Claude Code passthrough only forwards to Anthropic.
- Prompt caching for Claude models works only through OpenRouter. There, Trioditis asks for it from a chat's second turn on (`cache_claude`, [how and what it costs](https://github.com/alexb-joat/trioditis/blob/main/docs/spending-and-limits.md#prompt-caching-for-claude-at-openrouter)). It is built from OpenRouter's documentation and tested against a fake upstream; no live call was made. At Anthropic's own address there is none: Trioditis calls the OpenAI-compatible endpoint, and Anthropic's page for it says "Prompt caching is not supported" ([source](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk), read 13 November 2026). For every other provider, Trioditis adds no caching settings of its own and records cached tokens only when the provider reports them.
- On Windows, Trioditis does not warn about a `.env` that other users can read, and it does not set the mode of the metrics database. Keep the folder in your user profile ([security model](https://github.com/alexb-joat/trioditis/blob/main/docs/security-model.md)).
- Not tried live on this release: calls to a real cloud provider (the tests use fake upstreams; the last real cloud calls, to Anthropic, were in October 2026 on an older version), Cline inside VS Code (a replay of its requests passes, with a smaller prompt than real Cline sends), a full disk, and a data-folder move across disks or cut off by a crash.
- Tried live on 1.0.0: Claude Code through the passthrough, on one Linux machine. On 1 December 2026, in about 16 minutes after a restart, 160 requests were answered and 2 got a 429 back.
- `config.yaml` and `.env` are read when `serve` starts. Restart it after changing them.
- Only the Linux installer sets up the daily `refit` and `plan import`. On macOS and Windows, run them by hand.
- CI runs the tests and the smoke test on Python 3.11 to 3.15 on Linux and two Windows images, and on 3.11 and 3.15 on macOS; Trioditis requires Python 3.11 or newer.
- CI builds the Docker image and runs it on Linux only ([`scripts/docker_smoke.py`](https://github.com/alexb-joat/trioditis/blob/main/scripts/docker_smoke.py)). Docker Desktop on macOS and Windows is not tested.
- Each request takes a little longer through Trioditis. On one laptop (Ryzen 7 7735HS, Linux, Python 3.14), a fake upstream streamed 150–250 tokens at 30 tokens a second to 8 clients at once for an hour (4,146 requests, 0 errors). Compared with the same client calling the upstream directly, Trioditis added a median 4.9 ms per request (95% interval 4.7–5.0), 3.9 ms to the first streamed token (95% interval 3.7–4.0), and 20.6 ms at the 95th percentile (95% interval 18.7–29.1). Most of that slow 5% falls in 8 of the 60 minutes, when another program ran local models on the same processor: in the two 5-minute stretches around them the slowest 5% of requests took about 45 ms longer than the upstream alone, and in the other ten stretches 10–13 ms, which includes the client's and the test upstream's own few milliseconds. Local embeddings and the route picker were off, so their calls are not in these numbers. Measured 29 November 2026 on the code released as 0.9.3.
- The router picks the right route about two times in three. On 315 held-out prompts it chose the labelled route for 205 (65.1%, 95% interval 59.7–70.1%) on the example config with local embeddings on, and for 116 (36.8%) with keywords alone. Most misses (65 of 110) go to `quick`, the default route, and a miss still gets an answer. The prompts are synthetic and in English; measured 13 November 2026 ([method, data and limits](https://github.com/alexb-joat/trioditis/blob/main/docs/route-accuracy.md)). Your own routes give a different number: `trioditis eval-routes` measures it.
- The route picker was measured on one machine, one set of labels and one model at temperature 0, on prompts of at most 206 characters with no tool lists, so longer prompts skip it unless you raise `max_chars` or set `long_prompts: cut`. With `cut` the picker reads only their first `max_chars` characters, and its accuracy on prompts cut that way is not measured. Its calls also slow down with length: on that laptop, in ordinary use, 2 of 20 calls passed `timeout_ms` at 200 characters, 7 of 20 at 250 and 12 of 20 at 300. To measure your machine, run [`scripts/picker_timing.py`](https://github.com/alexb-joat/trioditis/blob/main/scripts/picker_timing.py) from a clone of the repository. `eval-routes --labels` grades only the router, not the picker; `eval-routes --log` reports from your own decision log how often the picker timed out, how long it took and how often it overruled the router.

## Platforms

| Linux (systemd) | macOS (launchd) | Windows (Scheduled Task) |
|---|---|---|
| Python 3.11+, CI | Python 3.11+, CI | Python 3.11+, CI on Windows Server 2022 and 2025; desktop Windows 10/11 not tested in CI |

CI runs the unit tests and a real-server smoke test on all three, on Python 3.11 to 3.15 (on macOS, 3.11 and 3.15 only), builds and runs the Docker image on Linux, and rolls the Kubernetes manifests out on a test cluster. To run in the background, in a hardened container or on Kubernetes, see [docs/deployment.md](https://github.com/alexb-joat/trioditis/blob/main/docs/deployment.md).

## Documentation

- [VS Code with Cline](https://github.com/alexb-joat/trioditis/blob/main/docs/vscode-cline.md) · [OpenCode](https://github.com/alexb-joat/trioditis/blob/main/docs/opencode.md) · [Spending caps and provider limits](https://github.com/alexb-joat/trioditis/blob/main/docs/spending-and-limits.md) · [Hardware suggestions](https://github.com/alexb-joat/trioditis/blob/main/docs/hardware.md)
- [Background service, Docker and Kubernetes](https://github.com/alexb-joat/trioditis/blob/main/docs/deployment.md) ([upgrading from 0.9.0 or earlier](https://github.com/alexb-joat/trioditis/blob/main/docs/deployment.md#upgrading-from-090-or-earlier)) · [Security model](https://github.com/alexb-joat/trioditis/blob/main/docs/security-model.md) · [`config.example.yaml`](https://github.com/alexb-joat/trioditis/blob/main/config.example.yaml) (providers, models, routes, privacy, limits, logging)
- [Configuration reference](https://github.com/alexb-joat/trioditis/blob/main/docs/configuration.md) (every key, its default and label) · [Compatibility](https://github.com/alexb-joat/trioditis/blob/main/docs/compatibility.md) (commands, environment variables, HTTP API and files: what stays stable)
- [Compared with other routers](https://github.com/alexb-joat/trioditis/blob/main/docs/comparison.md) (LiteLLM, RouteLabs Router, PasteGuard, vLLM Semantic Router and others) · [Trioditis and LiteLLM](https://github.com/alexb-joat/trioditis/blob/main/docs/litellm-comparison.md)

**See every decision live:** [Lunete](https://github.com/alexb-joat/lunete) reads the decision log (route, model, tokens, never prompts) and shows it next to your files, commands and Git history.

<details>
<summary>Roadmap</summary>

- [x] Daily and monthly spending caps with local fallback
- [x] Hardware detection and local-model suggestions
- [x] Routes can prefer the cheapest or fastest model
- [x] Outcome rates per model, a plan-usage ledger and a daily refit (the last two experimental)
- [x] An optional local model that picks the route (`route_picker:`)
- [x] Effort routing: each route's effort for Claude Code sessions and routed calls (experimental, off by default)
- [ ] Learn from feedback: per-route model scores from thumbs up and down
- [ ] Cost and latency budgets per route
- [ ] Native Anthropic and Gemini adapters (today: their OpenAI-compatible endpoints)
- [ ] Per-user keys and rate limits for team use

</details>

## Contributing

Pull requests are welcome; see [CONTRIBUTING.md](https://github.com/alexb-joat/trioditis/blob/main/CONTRIBUTING.md). Run the checks with `pip install --require-hashes --no-deps -r requirements-dev.txt && python -m pytest -q`. Code and documentation contributions need the [contributor agreement](https://github.com/alexb-joat/trioditis/blob/main/CLA.md).

## License

[Apache License 2.0](https://github.com/alexb-joat/trioditis/blob/main/LICENSE). Copyright 2026 Alex Bubnov.

Releases 0.7.0 to 1.1.0 came out under the GNU AGPL-3.0-or-later and releases up to 0.6.0 under MIT; each keeps the licence it was released under.

**Name:** the licence grants no rights to the name "Trioditis" (section 6). If you distribute a modified version, or run one for other people, give it a name of its own and don't present it as the original or as endorsed by this project; you may still say it is based on Trioditis. [NOTICE](https://github.com/alexb-joat/trioditis/blob/main/NOTICE) says the same.

Not affiliated with Anthropic, OpenAI, Ollama, OpenRouter or any model provider; their names refer only to their public APIs.
