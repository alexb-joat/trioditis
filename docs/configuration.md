# Configuration reference

Every key `config.yaml` can hold, with its default and its label. The labels (**stable**, **experimental**, **internal**) mean what [compatibility.md](compatibility.md) says. `trioditis init` writes a starting config from [config.example.yaml](../config.example.yaml); `trioditis check` validates one.

The file is read with a safe YAML loader. Keys are case-sensitive. `<name>` stands for a name you choose: letters, digits and `._:/-`, starting with a letter or digit, up to 128 characters. A key the loader doesn't know is ignored, and `trioditis check` and the server's start print a warning that names it and the nearest known key; inside `route_picker`, `reinforce`, `plan` and `effort` an unknown key is an error. Three typos are read as the key they are closest to instead of ignored, because ignoring them would let prompts meant to stay local go to cloud models: in a route, a key closest to `local_only` (such as `local-only: true`); under `privacy`, a key closest to `keywords` or `patterns` (such as `keyword:`), whose entries are added to the real key's. The warning names the key it was read as. `tests/test_contract.py` checks this page against the loader, so every key below is one Trioditis really reads.

## Top level

| Item | Label | Default | What it does |
|---|---|---|---|
| `providers` | stable | required | the servers Trioditis may call; at least one |
| `models` | stable | required | the models clients can reach; at least one |
| `routes` | stable | required | kinds of request and the models that serve each |
| `default_route` | stable | required | the route used when no route's signals match; must name a route |
| `embeddings` | stable | off | a local embeddings model that compares prompts with each route's `examples` |
| `route_picker` | stable | off | a local model that picks the route for a conversation's first turn |
| `privacy` | stable | on | the check that keeps a prompt its detectors flag on local models |
| `limits` | stable | see below | request size, timeouts and fallbacks |
| `logging` | stable | see below | the decision log |
| `facts` | experimental | none | the path of a `provider-facts.v1` file; `check` and `refit` report model status, retirement dates and price changes from it. It also tells `effort` which levels a model takes |
| `reinforce` | experimental | off | turns on the reinforcement loop ([staying-current.md](staying-current.md)) |
| `plan` | experimental | see below | what `trioditis plan import` reads when run with no arguments |
| `effort` | experimental | off | effort routing for Claude Code: a pick for every typed turn, logged, and optionally applied (new in 1.1.0) |

## providers

| Item | Label | Default | What it does |
|---|---|---|---|
| `providers.<name>.base_url` | stable | required | the OpenAI-style API root, such as `http://localhost:11434/v1`. `https` is required except for `localhost`, `127.0.0.1`, `::1` and `host.docker.internal` (`trioditis check` warns if that name resolves to a public address, as it can outside a container); a user or password in the URL is refused |
| `providers.<name>.api_key_env` | stable | none | the name of the environment variable that holds the key. A `.env` file sets it only if the name ends in `_KEY` or `_TOKEN` ([what `.env` may set](compatibility.md)). A provider that names one whose variable is empty is skipped. `trioditis check` and `serve` name a variable whose key holds a character that can't be sent, such as a curly quote. A literal `api_key` key is refused: keys never go in this file |
| `providers.<name>.local` | stable | `false` | `true` means prompts sent here stay on your machine or network: sensitive prompts may go here, and no proxy is used. `trioditis check` warns when the host is a public address (private ranges such as `10.0.0.0/8`, `192.168.0.0/16` and Tailscale's `100.64.0.0/10` count as your network). Refused at a vendor's address (`openai.com`, `anthropic.com`, `openrouter.ai`, `generativelanguage.googleapis.com` and the names under them): a local provider has no spending cap. Anywhere else but on this computer it is off until you allow it as local (`trioditis trust NAME`) |
| `providers.<name>.stream_usage` | stable | `true` | asks for the token usage at the end of a stream (`stream_options`); set `false` for a provider that rejects it (Trioditis also retries once without it when a 400 or 422 names it) |
| `providers.<name>.cache_claude` | experimental | `true` | for a provider at `openrouter.ai`: asks it to cache the prompt of a Claude model (`anthropic/claude…`) from a chat's second turn on, unless the client sends cache marks of its own. `false` never asks. No effect at any other address ([what it costs](spending-and-limits.md#prompt-caching-for-claude-at-openrouter)) |
| `providers.<name>.admin_key_env` | experimental | none | an environment variable with an admin key, used only to read this provider's account spend for `/v1/accounts`; never sent with requests. A literal `admin_key` is refused |

### Local servers other than Ollama

Any local server with an OpenAI-style API works as a `local: true` provider: answers, streaming, routing, embeddings, `trioditis check`, `hardware` and `results` (tool calls were tried on LM Studio only). Tried on llama.cpp's `llama-server` b13547 and LM Studio's headless `llmster` 0.1.6, on Linux, CPU only (December 2026). Nothing in the config names the server type.

**llama.cpp.** A `llama-server` started with `-m` serves that one model, under the name `--alias` gives it (its router mode, started without a model, was not tried with Trioditis); that name is the `id` in `models`. Embeddings need a second process started with `--embeddings`. Give `-c` and the same number as `context_tokens`: without it llama-server sizes the context to the model's training length (131,072 tokens for llama3.2) and ran out of memory under a 13.7 GiB limit, where `-c 4096` loaded fine.

```bash
llama-server -m llama3.2-3b.gguf --alias llama3.2-3b -c 4096 --port 8080
llama-server -m nomic-embed-text.gguf --alias nomic-embed-text --embeddings --port 8081
```

```yaml
providers:
  llamacpp:
    base_url: http://127.0.0.1:8080/v1
    local: true
  llamacpp-embed:
    base_url: http://127.0.0.1:8081/v1
    local: true
models:
  local-general:
    provider: llamacpp
    id: llama3.2-3b
    context_tokens: 4096
routes:
  general:
    models: [local-general]
default_route: general
embeddings:
  provider: llamacpp-embed
  model: nomic-embed-text
```

**LM Studio.** One server on port 1234 serves every model LM Studio has and loads a model on its first request (the first answer waits for that). `lms import` moves the file into LM Studio's folder unless you add `-l`, which links it instead; give the file's full path, since with a relative one the link pointed at itself. The `id` is the name `lms ls` shows.

```bash
lms import -l /full/path/to/llama-3.2-3b-instruct-Q4_K_M.gguf
lms import -l /full/path/to/nomic-embed-text-v1.5-F16.gguf
lms server start --port 1234
lms load llama-3.2-3b && lms load text-embedding-nomic-embed-text
```

Load both models by hand, as the last line does, before the first request. Left to load them on demand, LM Studio kept one loaded at a time (`llmster` 0.1.6, default settings): a routed request asks the embeddings model and then the chat model, each call unloaded the other, and a one-word answer through `trioditis serve` took 10 to 20 seconds instead of half a second. `lms load` on a model already loaded on demand starts a second copy; `lms ps` lists what is loaded and `lms unload --all` clears it.

LM Studio also comes with `text-embedding-nomic-embed-text-v1.5`, a smaller build (84 MB against the F16 file's 274 MB) that needs no import; `embeddings.threshold`'s 0.45 was measured on the F16 build, not on this one.

```yaml
providers:
  lmstudio:
    base_url: http://127.0.0.1:1234/v1
    local: true
models:
  local-general:
    provider: lmstudio
    id: llama-3.2-3b
routes:
  general:
    models: [local-general]
default_route: general
embeddings:
  provider: lmstudio
  model: text-embedding-nomic-embed-text
```

**A wrong `id` is not an error there.** A `llama-server` started with one model answers with it whatever `id` a request names, and LM Studio answers with the model it has loaded. `trioditis check` says "server answers; model not checked" for an `id` the server's list doesn't have.

**What stays Ollama-only.** These ask Ollama's own API and do nothing on another server; nothing fails:

- the picker's warm check (`GET /api/ps`), which tells a fallback while the model was still loading (`cold` in the decision log) from a slow answer (`timeout`): elsewhere both are logged as `timeout`;
- `route_picker.keep_alive_minutes`: leave it out; the server keeps or unloads models by its own settings;
- reading a model's effort levels (`POST /api/show`): list them with `models.<name>.efforts` instead ([effort on routed calls](#effort-on-routed-calls));
- model digests in `trioditis results`: it records llama.cpp's build, and `server: null` for LM Studio, which gives no version over HTTP.

## models

| Item | Label | Default | What it does |
|---|---|---|---|
| `models.<name>.provider` | stable | required | the provider that serves it. The names `auto` and `route/…` are reserved |
| `models.<name>.id` | stable | the model's name | the model id sent to the provider |
| `models.<name>.capabilities` | stable | none | a list; `vision` is needed for requests with images and `tools` for requests with tools |
| `models.<name>.context_tokens` | stable | `8192` | the context window the model is served with; a longer request skips this model. For Ollama that is `OLLAMA_CONTEXT_LENGTH` or Ollama's own default, not the model's maximum; `ollama ps` shows it, and `trioditis check` warns when it is smaller than this. Set it for cloud models too: without it the spending caps count a PDF, a film or a web search as 1,000,000 tokens |
| `models.<name>.efforts` | experimental | none | a list such as `[low, medium, high]`: the `reasoning_effort` levels this model accepts where you run it, read from its provider's docs. With `effort.routed: apply`, a routed call sends the route's effort to this model (the nearest listed level at or below it). For providers the router has no facts for. [Details](#effort-on-routed-calls) |

## routes

| Item | Label | Default | What it does |
|---|---|---|---|
| `routes.<name>.models` | stable | required | model names in preference order; later ones are fallbacks |
| `routes.<name>.description` | stable | empty | what the route is for; required for every route when `route_picker` is on |
| `routes.<name>.keywords` | stable | none | words that point a prompt to this route (case-insensitive) |
| `routes.<name>.patterns` | stable | none | regular expressions that point a prompt here (case-insensitive, each under 500 characters) |
| `routes.<name>.examples` | stable | none | example prompts, compared with the request when `embeddings` is on |
| `routes.<name>.tool_keywords` | stable | none | words matched inside the request's tool names (a coding agent's tools say "code") |
| `routes.<name>.local_only` | stable | `false` | `true` keeps every request on this route on local models; a later prompt that matches it also replaces a pin to another route (the route picker is not asked for that) |
| `routes.<name>.prefer` | stable | `configured` | `configured` (list order), `cheapest` (local first, then the estimated cost; a model Ollama runs on its own servers counts as cloud) or `fastest` (past latency) |
| `routes.<name>.effort` | experimental | none | `low`, `medium`, `high`, `xhigh` or `max`: the effort this route asks for. Used only by the `effort` section below (Claude Code picks, and routed calls with `effort.routed: apply`); a route without one gives no pick; not in 1.0.3 |

## embeddings

| Item | Label | Default | What it does |
|---|---|---|---|
| `embeddings.provider` | stable | required | must be a `local: true` provider |
| `embeddings.model` | stable | required | the embeddings model on it, such as `nomic-embed-text` |
| `embeddings.threshold` | stable | `0.45` | the similarity a prompt needs to count toward a route. 0.45 won the held-out test with `nomic-embed-text` ([route-accuracy.md](route-accuracy.md)); other models score on other scales, so measure with `trioditis eval-routes` |

## route_picker

| Item | Label | Default | What it does |
|---|---|---|---|
| `route_picker.provider` | stable | required | must be a `local: true` provider: the picker reads every first prompt |
| `route_picker.model` | stable | required | the model id on that provider, such as `qwen2.5-coder:7b` |
| `route_picker.timeout_ms` | stable | `2500` | 100 to 60000; with no answer in time, the router's own route is used |
| `route_picker.max_chars` | stable | `200` | 1 to 4000; longer prompts skip the picker (or are cut, with `long_prompts: cut`) |
| `route_picker.long_prompts` | stable | `skip` | `skip` or `cut`: with `cut` the picker reads the first `max_chars` characters (how often that picks the right route is not measured) |
| `route_picker.keep_alive_minutes` | stable | none | 1 to 1440: after each picker call, asks Ollama to keep the model loaded this long. Needs a `base_url` ending in `/v1`. None: the server's own keep-alive applies |
| `route_picker.shadow_claude_code` | experimental | `false` | also names a route for each Claude Code session's first turn, written to `shadow.jsonl` only; nothing is served from it |

## privacy

| Item | Label | Default | What it does |
|---|---|---|---|
| `privacy.enabled` | stable | `true` | `false` turns the whole check off |
| `privacy.builtin_detectors` | stable | `true` | email addresses, card numbers (Luhn-checked, in the layouts cards are written in, also wrapped after a dash or with a space between digits; with wide gaps or tabs between groups when the row is not part of a table), IBANs (with valid check digits, any case, groups split by spaces, dots or dashes), US social security numbers (with dashes, or with spaces beside a label such as `SSN`), API keys (OpenAI, Anthropic, AWS, GitHub, GitLab, Slack, Google, Stripe, Hugging Face, Telegram, DigitalOcean, Vault, Mailgun, SendGrid, Notion and about twenty more formats, JWTs, and any long token labelled as a key, token or secret: `MAILGUN_KEY=…`, `"apiToken": "…"`, `Authorization: Bearer …`), private keys (PEM, PGP, PuTTY), password assignments (`password=`, `DB_PASSWORD=`, `PGPASSWORD=`, `"password": "…"`, `define('DB_PASSWORD', '…')`, a tool parameter's default, also `passwd`, `passphrase`, `pwd`) and passwords in plain words ("the wifi password is …", in about 25 languages), on a command line (`mysql -p…`, `sshpass -p`), in a URL (`postgres://user:…@host`), in an `Authorization: Basic …` header or in a CSV export with a password column. A value that holds no secret is left alone: `getpass()`, `$VAR`, `${VAR}`, `password: str`, `<your key>`, `AKIAXXXXXXXXXXXXXXXX` |
| `privacy.keywords` | stable | none | your own words that mark a prompt sensitive (case-insensitive) |
| `privacy.patterns` | stable | none | your own regular expressions (case-insensitive, each under 500 characters) |

## limits

| Item | Label | Default | What it does |
|---|---|---|---|
| `limits.max_body_bytes` | stable | `20971520` (20 MiB) | larger request bodies are refused with 413. Answers have a fixed limit of 64 MiB, counted unpacked: a larger one that is not a live stream is dropped, its estimated cost counts toward the caps, and the next model is tried |
| `limits.upstream_timeout_s` | stable | `120` | seconds to wait for a provider before trying the next model |
| `limits.max_fallbacks` | stable | `3` | how many more models to try after the first fails |
| `limits.total_timeout_s` | stable | `240`, or `upstream_timeout_s` when that is higher | seconds one request may wait for an answer to start, fallbacks included: a model still silent when it runs out is given up, the remaining models are not tried, and the 502 lists them as `total_timeout`. What routing asks a local server first (embeddings, the route picker, which models run elsewhere) is inside the same wait. Each model also keeps its own `upstream_timeout_s`; if you set this lower than that, `check` and the server's start warn. A stream that has started is not cut. Applies to `/v1/chat/completions`; the Claude Code passthrough (`/v1/messages`) keeps its own timeouts |
| `limits.session_ttl_s` | stable | `1800` | how long a conversation stays on the route its first turn got |

## logging

| Item | Label | Default | What it does |
|---|---|---|---|
| `logging.path` | stable | `logs/decisions.jsonl` | the decision log, relative to the folder `serve` runs in, or under your home folder with `~/`; `null` turns it off, and with it `security.jsonl`, the record of refused requests. `security.jsonl` and `shadow.jsonl` go next to it. The path must end in `.jsonl`, also after following a link (`/dev/stdout`, `/dev/stderr` and `/dev/null` are allowed), must not be a name Trioditis keeps its own data under in the data folder, and must be a regular file. Nothing is added to a file that doesn't begin with `{"ts":`; `trioditis check` says so. With `/dev/stdout` or `/dev/stderr`, the security and shadow lines go there too. A full log moves to `NAME.1`, unless something else than a Trioditis log is there |
| `logging.log_prompts` | stable | `false` | `true` also writes the conversation text to the log |
| `logging.show_work_in_reply` | experimental | `false` | `true` adds a line to the end of each text answer: `— Trioditis: code → local-coder (ollama · local)`, plus the detectors that kept it local. It changes what the client receives, so it stays off for tools that read answers; answers that call a tool never get it |

## reinforce

| Item | Label | Default | What it does |
|---|---|---|---|
| `reinforce.labels` | experimental | required | the labelled gate set: a CSV with `prompt` and `expected_route`, read on this machine only |

## plan

| Item | Label | Default | What it does |
|---|---|---|---|
| `plan.claude_code` | experimental | `false` | imports token counts from Claude Code's transcripts |
| `plan.meter_file` | experimental | none | a file of plan meter readings |
| `plan.person` | experimental | none | a label put on imported events, such as a first name |

## effort

**New in 1.1.0.** On 1.0.3 and older, `trioditis check` warns that each `effort` key is unknown, and the router ignores it.

Effort routing (experimental). For Claude Code: which `output_config.effort` each typed turn would get, from the route the picker (else the router) names and that route's `effort`. Needs `route_picker.shadow_claude_code: true`; `trioditis check` warns when it is missing. An unknown key here is an error. Write `off` in quotes if your editor turns it into `false` (the loader reads `false` as `off`). Details and what is logged: [claude-code.md](claude-code.md#effort-routing-experimental).

| Item | Label | Default | What it does |
|---|---|---|---|
| `effort.claude_code` | experimental | `off` | `off`; `shadow`: every typed turn of a Claude Code session is classified and its effort pick is written to `shadow.jsonl`, nothing is changed; `apply`: also pins each session's first pick and sets `output_config.effort` to it on the session's later main requests, only where Claude Code already sent one (it rewrites requests; see claude-code.md) |
| `effort.ceiling` | experimental | `xhigh` | `low`, `medium`, `high`, `xhigh` or `max`: no pick goes above it, on Claude Code or on routed calls |
| `effort.routed` | experimental | `off` | `off`; `apply`: a routed OpenAI-format call (`auto` or `route/<name>`, never a model asked for by name) sends the route's `effort` in the provider's own field, where the provider's parameter is checked (OpenAI: `reasoning_effort`, only to `api.openai.com`; Google Gemini: `reasoning_effort`, only to `generativelanguage.googleapis.com`) and the model's entry in the `facts` file lists the levels it accepts (a route level it doesn't list steps down to the nearest listed one), or a local Ollama server says the model thinks, or the model has its own `efforts` list, or OpenRouter's model list names its levels (`effort.openrouter_levels`); nothing is sent otherwise. OpenAI and Gemini models need `facts`; `trioditis check` warns when it is missing. [Details](#effort-on-routed-calls) |
| `effort.openrouter_levels` | experimental | `false` | `true`: with `effort.routed: apply`, read which effort levels each OpenRouter model takes from OpenRouter's public model list (`GET /models` on that provider's `base_url`, no key sent, at most once in six hours), so routed OpenRouter calls get the route's effort without a list per model. [Details](#effort-on-routed-calls) |

### Effort on routed calls

With `effort.routed: apply`, each model a routed call is sent to, fallbacks included, is decided on its own:

- **OpenAI** (`api.openai.com`): `reasoning_effort` is set to the route's effort, capped by `effort.ceiling`, and replaces the client's own value. Only a level the model's facts entry lists is sent, because OpenAI answers some unsupported levels with HTTP 400 ([reasoning guide](https://developers.openai.com/docs/guides/reasoning), checked 2026-12-05). For `gpt-6.3-astra` the same guide says to try `xhigh` when Chat Completions refuses `max` (read 2026-12-25).
- **Google Gemini** (its OpenAI-compatible endpoint, a provider with `base_url: https://generativelanguage.googleapis.com/v1beta/openai`): `reasoning_effort` is set the same way, in lower case (the facts file writes Gemini's levels as `LOW`, `MEDIUM`, `HIGH`). A request that carries Gemini's own `extra_body.google.thinking_config` gets none, because the two "can't be used at the same time" ([OpenAI compatibility](https://aistudio.google.com/docs/openai), checked 2026-12-07). Written from that page and tested against a stand-in server; not tried against Google's API, because no Gemini key was at hand. Gemini models served through Vertex AI get nothing.
- **Ollama** (a `local: true` provider): no facts entry is needed, the server is asked. Once per model, and again after ten minutes (30 seconds if the server didn't answer), the router sends `POST /api/show` beside the provider's `/v1` base URL, and only when there is something to decide (the route has an effort, or the client sent `reasoning_effort`). A model whose `capabilities` include `thinking` gets `reasoning_effort`: the nearest of its named levels (`thinking.values`) at or below the route's, or the route's level as it is when the model is on/off only or names none. A model that doesn't think gets none, and a client's own `reasoning_effort` is removed for it in any mode, because Ollama answers it with HTTP 400 `"<model>" does not support thinking`, which ended the request before any fallback. A request that carries the nested `reasoning` object gets nothing from here. Read from [Ollama's OpenAI compatibility page](https://docs.ollama.com/api/openai-compatibility) and tried on Ollama 0.40.0 on 2026-12-07 with one thinking model (`deepseek-r1:8b`) and two that don't think; that the level changes how long a model thinks was not measured. A local server that doesn't answer `/api/show` like Ollama (llama.cpp, LM Studio, vLLM) gets nothing.
- **OpenRouter** (`openrouter.ai`), only with `effort.openrouter_levels: true`: the levels come from OpenRouter's own model list, where a model's `reasoning.supported_efforts` names them. The list is fetched when the first routed OpenRouter call has a route effort to send (about a megabyte; it took one second here), kept for six hours, and a failed refresh keeps the last list. Calls that arrive while it is being fetched don't wait and don't fetch it again: they go without an effort. The effort goes in the top-level `reasoning_effort`, whose values stop at `xhigh`, so a route's `max` is sent as the nearest listed level below it. A model the list gives no levels for gets nothing, and so does a request that carries OpenRouter's nested `reasoning` object. A client's own level is never removed: OpenRouter says it translates the level to one the model supports (read 2026-12-25). Model ids are matched exactly, so an id with a suffix the list doesn't carry gets nothing. Read from OpenRouter's [reasoning tokens](https://openrouter.ai/docs/guides/best-practices/reasoning-tokens) and [parameters](https://openrouter.ai/docs/api_reference/parameters) pages on 2026-12-07; reading the list was tried against OpenRouter (253 of 465 models had levels), sending the field was not, because no OpenRouter key was at hand.
- **Any other provider** (OpenRouter without that setting, xAI, DeepSeek, Mistral, Groq, Together, Fireworks, Cerebras, a llama.cpp or vLLM server, …): nothing, unless you list the model's levels yourself in `models.<name>.efforts`. With a list, `reasoning_effort` is set to the route's effort and sent to whatever host the model is on. The list is your statement and is not checked: a provider that doesn't know the field or the level may answer with an error, and that error is then the model's answer or the reason the next model is tried, as for any other request. The list comes before the facts entry, Ollama's own answer and OpenRouter's list, and it never removes a client's level. The levels differ per model, so read them on the provider's page. These pages named `reasoning_effort` on chat completions when read on 2026-12-07: [xAI](https://docs.grok.com/developers/model-capabilities/text/reasoning.md), [DeepSeek](https://api-docs.deepseek.com/guides/thinking_mode), [Mistral](https://docs.mistral.ai/capabilities/reasoning/), [Groq](https://console.groq.com/docs/reasoning), [Together](https://docs.together.ai/docs/inference/chat/reasoning.md), [Fireworks](https://docs.fireworks.ai/guides/reasoning), [Cerebras](https://inference-docs.cerebras.ai/capabilities/reasoning). None of them was tried from here.
- **A route that asks for more than the model lists**: the nearest listed level below it is sent, never one above it. A route with `effort: max` sends `high` to a model that lists `low`, `medium` and `high`. A route never steps down to a model's `none` or `minimal`; when no listed level is at or below the route's, nothing is sent.
- **Claude models through Anthropic's OpenAI-compatible endpoint**: nothing, with or without a list (`trioditis check` warns about a list there). That endpoint lists `reasoning_effort` as ignored and documents no other effort field ([OpenAI SDK compatibility](https://platform.claude.com/docs/en/cli-sdks-libraries/libraries/openai-sdk), checked 2026-12-05).

In any mode, when a `facts` file is set: if the client sent `reasoning_effort` and the OpenAI model the router picked doesn't list that level, the field is removed for that model. Before, the model's 400 ended the request and no fallback was tried. A client's level goes to Gemini as sent. Google's page says that `minimal` works on `gemini-helium` and gets a 400 on the other Gemini 4 models (read 2026-12-25), and that 400 ends the request. A model asked for by name always gets the client's body as sent.

Each decision is logged per model in the request's line in `decisions.jsonl`, under `effort`: `{"field", "set", "client"}` (with `"route"` when the level sent is a step below the route's), `{"field", "dropped", "why"}`, or `{"field", "route", "skipped", "client"}`.
