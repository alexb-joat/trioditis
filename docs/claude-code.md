# Claude Code through Trioditis

Trioditis can sit between Claude Code and Anthropic on your own machine. Requests go through unchanged (unless you turn on [effort routing's `apply` mode](#effort-routing-experimental), which is off by default and not in 1.0.3), with your own claude.ai login, and Trioditis counts each call's tokens. It doesn't route these calls: Claude Code picks the model, as it does without Trioditis.

What you get: the input, output and cache tokens of each call Anthropic answers, including the calls Claude Code makes that its transcripts don't record. With your claude.ai login they are in `trioditis usage --plan`, with an API key in `trioditis usage`. A later `trioditis plan import --claude-code` merges into the same rows instead of counting them twice.

## Your own login, on your own machine

The passthrough is built for one case: you run Trioditis on your own computer and point your own Claude Code at it. Your login travels from Claude Code to Anthropic exactly as Claude Code sent it. Trioditis never asks you to sign in, never stores or logs the credential, and sends it nowhere but `https://api.anthropic.com` (unless you set `TRIODITIS_GATE_UPSTREAM` in the router's environment).

Don't use it for anything else. Anthropic's page on [authentication and credential use](https://code.claude.com/docs/en/legal-and-compliance#authentication-and-credential-use) (read 30 December 2026) says:

> Anthropic does not permit third-party developers to offer Claude.ai login into their own applications, or to route requests through Free, Pro, Max, or Ultra plan credentials on behalf of their users. Moreover, developers may not collect, store, or intermediate Claude.ai credentials or session tokens …

So don't run a router that other people's Claude Code logins pass through, and don't build a product or service on this path. This page describes what Trioditis does. It doesn't say what your plan allows: that is between you and Anthropic, and if your case is anything other than your own login on your own machine, ask them.

## Attach

For one terminal session, from a clone of the repository:

```sh
scripts/claude-t            # same arguments as claude
```

On Windows, from PowerShell (5.1 or 7) or cmd:

```powershell
scripts\claude-t.ps1        # PowerShell; if scripts are blocked: powershell -ExecutionPolicy Bypass -File scripts\claude-t.ps1
scripts\claude-t.cmd        # cmd; runs claude-t.ps1 with Windows PowerShell for this one run
```

`claude-t.ps1` also runs in PowerShell 7 on macOS and Linux. All three do the same checks.

`claude-t` checks that the router at `http://127.0.0.1:8787` has the passthrough (`/health` says `"anthropic_gate": true`). If it does, it sets `ANTHROPIC_BASE_URL` for that one process, and `ENABLE_TOOL_SEARCH=true` unless you set it yourself (see Limits). If it doesn't, it starts Claude Code direct, without metering, and prints a line saying so: an `ANTHROPIC_BASE_URL` pointing at that router (inherited from a `claude-t` session, say) is dropped, one pointing elsewhere is kept and the line says so, and the router key is taken out of `ANTHROPIC_CUSTOM_HEADERS` either way, so it never goes to another host. With the router up and `TRIODITIS_API_KEY` set, a key line already in `ANTHROPIC_CUSTOM_HEADERS` is replaced, not doubled; without `TRIODITIS_API_KEY`, a key line you inherited stays as it is. Plain `claude` is never affected.

Without the script, set the variable yourself:

```sh
ANTHROPIC_BASE_URL=http://127.0.0.1:8787 claude
```

PowerShell: `$env:ANTHROPIC_BASE_URL = "http://127.0.0.1:8787"; claude`. cmd: `set ANTHROPIC_BASE_URL=http://127.0.0.1:8787` and then `claude`. Both last until that window closes.

For the VS Code extension and every terminal, put the same variable in the `env` block of `~/.claude/settings.json`:

```json
{ "env": { "ANTHROPIC_BASE_URL": "http://127.0.0.1:8787" } }
```

To detach, remove that line (or `unset ANTHROPIC_BASE_URL`) and restart Claude Code; it goes direct to Anthropic again. Do this if the router is down: a Claude Code pointed at a stopped router can't answer.

## What passes through

- **Up:** the request body as bytes, every `anthropic-*` and `x-claude-code-*` header, and `Authorization` or `x-api-key`, unchanged (with `effort.claude_code: apply`, one field of the body changes: `output_config.effort`, below). Trioditis sends only to `https://api.anthropic.com` (only the router's own environment can point it elsewhere, with `TRIODITIS_GATE_UPSTREAM`, https only) and drops only its own `X-Trioditis-*` headers and the connection headers that belong to one hop. It asks for the answer uncompressed (`Accept-Encoding: identity`), so that it can read the token counts.
- **Down:** the status, the headers Claude Code reads (`retry-after`, `x-should-retry`, `anthropic-ratelimit-unified-*`) and the body, unchanged. A stream is passed on event by event, `ping` events included; if Anthropic's connection drops halfway, the stream ends with an `error` event (`api_error`) in place of the half event it was cut in. Error bodies aren't wrapped: Claude Code recovers from some errors by their exact wording.
- **Paths:** `POST /v1/messages` and `POST /v1/messages/count_tokens`. Claude Code's `HEAD /api/hello` warm-up gets a 404, or a 401 when the router has a key; the gateway guide says a gateway can reject it without breaking anything.

These are the requirements in Anthropic's [gateway compatibility guide](https://code.claude.com/docs/en/llm-gateway-protocol), read 18 November 2026.

## What is kept

Counts only, never text: model, message id (hashed with your machine's salt), session id (hashed with the same salt), whether a subagent sent it, the time, the calling tool's name, and the input, output, cache-read and cache-write tokens. With an API key also the cost, status, latency and number of web searches. Your credential is passed on and never stored or logged. Trioditis checks two things about it: that it isn't the router key (below), and whether an `x-api-key` header is present:

- **No `x-api-key`** (as with your claude.ai login): the call is taken for plan use and goes to plan usage, next to `plan import`. It never counts toward the spending caps. That holds for anything sent as `Authorization: Bearer`: Trioditis doesn't check how it is billed.
- **`x-api-key` present** (an Anthropic API key): the call is billed per token, so it goes with the API calls (`trioditis usage`, route `passthrough`), priced from `prices.json`, by Anthropic's model id or by your name for it in `config.yaml` ([how](spending-and-limits.md#spending-caps-and-call-history)), and counts toward the caps. Tokens read from Anthropic's cache or written to it count at the `input` price unless the entry has [cache prices](spending-and-limits.md#spending-caps-and-call-history); add them, or a long session counts many times what it costs. A stream that ends before Anthropic reports its final usage counts [the part that was streamed](spending-and-limits.md#spending-caps-and-call-history). Trioditis never blocks it, even past a cap; Claude Code would only stall. The caps then stop the router's other cloud calls, not this one.

## Shadow counts (opt-in)

Claude Code's requests are never routed: Anthropic's model answers whatever Trioditis would have picked. To see which route the router and the route picker *would* name for your real prompts, add `shadow_claude_code: true` to the `route_picker:` block and restart the router. Off unless set.

- **What runs:** for the first main request of each Claude Code session, the same classification a routed `auto` request gets (router and picker side by side, with the picker's `max_chars` and `timeout_ms`), in the background. The request goes to Anthropic unchanged and is not held while this runs.
- **Late answers:** when the picker misses `timeout_ms` (outcome `cold` or `timeout`, usually a model still loading), the shadow line also waits for that call to end, up to its 120 s cap, and records what it named under `route_picker.late` (`outcome`, `route`, `ms` from the call's start). The outcome stays what a served request would have had. `eval-routes --log` reports late answers in their own section, so the picker's choices can be compared before you spend memory or a smaller model on making it faster. Served requests never wait for a late answer.
- **What it calls:** the picker's local model and, if configured, the local embeddings provider. Both must be `local: true`. Nothing leaves the machine.
- **What it writes:** one line per session to `logs/shadow.jsonl`, beside the decision log, owner-only: the router's route, what the picker did, the prompt's length, the length of the whole message, how many system-reminder blocks were left out, how many messages the request carried, the number of tools, the model name, a hashed session id, the picker's limits in force (`route_picker.limits`: `timeout_ms`, `max_chars`, `keep_alive_minutes`, `long_prompts`), `route_picker.cut` (`from` and `to` characters) when `long_prompts: cut` gave the picker only the start of a longer prompt, and `prompt_fp`, a hash of the whole prompt as classified, before any such cut (16 hex characters, the same salted formula as the decision log's `prompt_fp`). The hash gives no text back, and without your machine's salt (`plan-salt` in the data folder) it can't confirm a guess either; a local script that holds a prompt and reads the salt gets the same value, which is how it can join a shadow line to that prompt. The prompt text itself is never written.
- **What reads it:** `trioditis eval-routes --log` counts these lines with the decision log's, and splits the picker's outcomes by the limits in force for lines that log them. They have no labels either, so they show disagreement, not which side was right. They carry no cost, because nothing was served.
- **Which request counts:** the first in a session with `x-claude-code-session-id`, no `x-claude-code-agent-id` (subagents are skipped) and a non-empty `tools` list (side calls such as titles send none), and no assistant message yet. That last rule matters after a restart: the router forgets which sessions it has counted, and an open chat's next turn would otherwise count as a first turn. Text blocks that are one whole `<system-reminder>` are left out of the prompt, and so are Claude Code's own wrappers wherever they sit: the notice and command lines after `/clear` or another local command (`<local-command-caveat>`, `<command-name>`, `<local-command-stdout>` and the like), IDE selections and open files, and task notifications. Lines written before 23 November 2026 have no `messages` field and were read without these two rules: after `/clear` their prompt length includes about 400 characters of notice, and a restart could add a line for a chat that was mid-task. Tools are left out of the classification, because Claude Code's own tool names would match route `code` on every turn. These rules come from reading what Claude Code sends and are not yet checked against many real sessions.
- **What it costs others:** the picker answers one call at a time, so a routed `auto` request that arrives while a shadow call runs gets the router's route (outcome `busy`), as it would behind any other request.
- **Keeping the picker loaded (optional):** most misses are `cold`: Ollama unloads a model 5 minutes after its last request unless told otherwise, and the next first turn then waits for a load that takes longer than `timeout_ms`. With `keep_alive_minutes: N` in the `route_picker:` block, every picker call that got an answer (shadow or routed) is followed by an empty `POST /api/generate` with `{"model": ..., "keep_alive": "Nm"}` and no prompt. Ollama's FAQ documents `keep_alive` for `/api/generate` and `/api/chat` and that an empty request only loads the model; its page on the OpenAI-compatible API lists no `keep_alive` field for `/v1/chat/completions`, which the picker uses (both read on 25 November 2026). N is 1 to 1440, so the request never asks Ollama to unload a model. The cost: the model stays in memory N minutes after every call, about 5.9 GB for `qwen2.5-coder:7b` on one laptop, which another program or model then cannot use. Absent, nothing is sent and the server's own keep-alive applies. Only Ollama answers `/api/generate`; on another server the request fails quietly and changes nothing. `docs/route-accuracy/picker-speed.txt` estimates what it would have changed on one machine; it is not measured.

## Effort routing (experimental)

**New in 1.1.0.** On 1.0.3 and older, `trioditis check` warns that each `effort` key is unknown, and the router ignores it.

Which effort would Trioditis ask for, turn by turn? Give each route an `effort` (`low`, `medium`, `high`, `xhigh` or `max`) and add `effort: {claude_code: shadow}` next to `route_picker: {shadow_claude_code: true}`. Off unless set. With `shadow`, nothing in any request changes: the effort stays with Claude Code, and Trioditis only writes down what it would have picked. With `apply`, it also sets that effort (below).

- **What runs:** the shadow counts above, for every *typed* turn instead of the first only. A typed turn is a main request (tools present, no `x-claude-code-agent-id`) whose last message is the person's and holds text once reminders and Claude Code's wrappers are removed. Tool-result continuations and side calls are skipped, and Claude Code's retries of one request count once (same session, prompt hash and message count).
- **What each line adds** (numbers and names only, still no prompt text): `turn` (`first` or `later`), `effort_sent` (the request's `output_config.effort`; `null` means none was sent, so the model's default applies), `thinking_type`, `body_bytes`, `tool_calls` and `tool_errors` in the history since the previous typed turn, `effort_pick` (the effort the router's route maps to, the picker's, and the `final` one: the picker's route if it answered in time, else the router's (always the router's while an adoption by [`trioditis reinforce`](staying-current.md#the-reinforcement-loop-opt-in) has the router serve), each under `effort.ceiling`) and `effort_steps`, the same decision as an ordered trace.
- **What reads it:** `trioditis eval-routes --log` prints the turns by effort sent against effort picked, with n. Its route counts stay on first turns only, so the published accuracy figures do not move.
- **What it cannot show:** whether a pick was good enough. The route behind it was wrong for 27% (picker) to 35% (router) of the 315 held-out prompts ([route-accuracy.md](route-accuracy.md)); the table shows how often the pick would differ from your own setting.
- **What one run of the overseer found** (7 Dec 2026, the maintainer's own sessions, 93 typed turns, one judge: Claude Sonnet): the pick matched the judge's effort on 32 turns (34%, 95% interval 26 to 45%), was below it on 38 and above it on 23. The effort Claude Code sent matched on 21 (23%, 15 to 32%) and was above the judge's on 69. `high` on every turn would have matched on 43. This is one person's sessions and one model's reading, not a measure of answer quality; it is why `apply` is off by default and labelled experimental.
- **`apply` (opt-in, changes requests):** with `effort: {claude_code: apply}`, the first pick a session gets *pins* that session's effort. From the next request on, every main request of the session gets `output_config.effort` set to the pinned value (parsed in a thread, edited, written back as compact JSON, so the bytes differ in spacing but not in content); the request that triggered the pick goes as sent, so no wait is added to it. The shadow line of that turn carries `effort_pin` (`from` the client's value, `to` the pin, the `route`). One pin per session, never changed again, because changing the top-level effort in the middle of a conversation invalidates Anthropic's prompt cache for the messages. A session already open when `apply` starts pins at its next typed turn and pays one cache miss there. The rules:
  - A short continuation never sets the pin: a typed turn of at most six words that are all words like "go", "proceed", "yes, do it" or "давай дальше" (English, Russian, Serbian). Its pick reads those words, not the task, and after `/clear` such a turn is often a session's first. The session keeps the effort Claude Code sends until a typed turn that names the work; the skipped turn's shadow line carries `effort_pin_skipped: "short_continuation"`, and every effort line carries `short_continuation` (true or false).
  - Claude Code's own requests that look like typed turns (the prompt suggestion after each turn, the recap after time away, WebSearch's own request) never set a pin and are never rewritten; their lower effort doesn't end the pin either.
  - It replaces an effort only where the client sent one. It never adds one, and never touches a subagent's request or a side call (no tools).
  - It never goes above `effort.ceiling`, and never above `high` on a request with `thinking: {type: "between_tools"}` (Anthropic rejects `xhigh` and `max` there): that request keeps the client's value.
  - With a `facts` file set, it never sends a level the request's model doesn't list there. A pin is per session and outlives `/model`, so a session pinned at `xhigh` that moves to a model whose entry stops at `high` gets `high`: the nearest listed level below the pin. When no listed level lies on the pin's side of what Claude Code sent, the request goes as sent. A model the file doesn't list, or no `facts` file, gets the pin as it is. Whether Anthropic refuses an unlisted level on those models was not tried.
  - If you change the effort yourself mid-session (`/effort`), the request no longer carries the value the pin saw: the pin ends for that session, and your value goes through.
  - Any error (a body that is not JSON, anything unexpected) forwards the original bytes.
  - Pins are kept in memory only, at most 10,000, and expire `limits.session_ttl_s` after the session's last request; a router restart forgets them. `/health` shows `effort_apply` (`pins`, `rewrites`) while `apply` is on.
  - Turning it off is one line and a restart: set `effort.claude_code: shadow` or `off`.
  - The cost of one rewrite, measured on a Ryzen 7 7735HS laptop with Python 3.14.4 (medians of 9 runs, a synthetic Claude Code-shaped body): 14 ms for a 1 MB body and 74 ms for a 5 MB one, including the thread hop; the event loop was held for up to 9 ms and 37 ms of that, because the JSON work holds Python's lock. A request is only rewritten when its session is pinned and its body names an effort.
- **What it costs:** one more request body parse per main request, in a thread after the upstream call has started, and one picker call per typed turn (the picker answers one call at a time, so a turn that arrives while another is classified is logged with outcome `busy`).

### The overseer (`trioditis oversee`, experimental)

`trioditis oversee` reviews the logged effort decisions: for each typed turn it finds the turn in Claude Code's own transcript, builds a case, and asks a judge which effort the turn needed. It runs only when you run it.

- **The case:** the prompt cut to 2,000 characters; what followed until the next typed message (tool calls, tool errors, output tokens, minutes); the first 300 characters of that next message, which shows whether you corrected the answer; the effort sent; Trioditis's pick and its steps.
- **The join:** a transcript's file name is the session id, and `fingerprint(session id)` is the line's `session_fp`. Inside it, the turn is the typed message whose `prompt_fp` matches, else the latest typed message up to 10 minutes before the line. The summary says how many lines joined each way and how many did not. A turn is judged once its outcome is known: the next typed message has arrived, or the session has been quiet for 10 minutes.
- **The judge:** by default `claude -p --model sonnet --setting-sources "" --tools ""` on your subscription (never `--bare`, which bills per token), up to 10 cases per call and `--max-calls` calls (6) per run. This is the only network call, and the prompt text it carries goes to Anthropic, where the session already sent it. `--judge ollama:<model>` asks a local model through a `local: true` provider and sends nothing off the machine. `--dry-run` prints how many cases it would send and one of them with each text replaced by its length, and calls and writes nothing.
- **What it writes:** `oversight.jsonl` beside the decision log, owner-only: session and prompt hashes, the effort sent, the pick, the judge's effort, whether each agrees, the numbers that followed, and the judge's reason of at most 20 words. The judge is told never to quote the prompt, and a reason with 5 words in a row from the prompt or the next message is dropped. A cursor file (`oversight.cursor.json`) keeps a case from being judged twice.
- **What it is not:** ground truth. It is one model's reading of each turn, a second opinion to set beside the pick.

## With a router key

If the router has `TRIODITIS_API_KEY`, `Authorization` still belongs to Anthropic, so the router key goes in its own header. `claude-t` sends it when `TRIODITIS_API_KEY` is set in the shell that runs it (it does not read Trioditis's `.env`); by hand:

```sh
ANTHROPIC_CUSTOM_HEADERS="X-Trioditis-Key: <your router key>" ANTHROPIC_BASE_URL=http://127.0.0.1:8787 claude
```

A request that carries the router key in `Authorization` or `x-api-key` is refused before anything is sent, whether it is the whole value or follows a word such as `Bearer`. The key inside a longer string, or encoded, is not recognised.

Without the header, with a wrong key, or with the key in a credential header, the router answers 407 (Proxy Authentication Required) and says which it was. Not 401: Claude Code reads a 401, and also a 403, as its own claude.ai login failing. It refreshes the login and tries again, and the VS Code chat then opens its sign-in picker. Before this change, a router key change sent every open chat into that picker until VS Code was closed. A 407 is shown once, as written, with no retry and no sign-in (checked with Claude Code 2.1.330 on 24 November 2026). The one exception is `CLAUDE_CODE_ENABLE_PROXY_AUTH_HELPER`: if you set it, Claude Code hands the 407 to your proxy helper. After you change `TRIODITIS_API_KEY`, chats that are already open keep sending the old key and get `wrong router key` until you restart them. A refusal for a missing or wrong key is logged in `logs/security.jsonl`.

## Limits

- Trioditis can't send Claude Code to a local or non-Claude model. Anthropic doesn't support routing Claude Code to non-Claude models through any gateway, and the base URL changes where requests go, not which model answers ([source](https://code.claude.com/docs/en/llm-gateway), read 18 November 2026).
- It's for your own machine and your own login ([above](#your-own-login-on-your-own-machine)). The router binds `127.0.0.1`; don't share one router between people's logins.
- Fast mode's availability check and WebFetch's domain check call `api.anthropic.com` directly, so they don't pass through Trioditis and aren't counted.
- Claude Code turns Remote Control off while `ANTHROPIC_BASE_URL` points at a host other than `api.anthropic.com`, so also at Trioditis ([environment variables](https://code.claude.com/docs/en/env-vars), read 25 December 2026).
- The privacy detectors don't run on this path: what Claude Code sends goes to Anthropic as it is.
- `claude-t` trusts whatever answers `/health` at `TRIODITIS_URL`. On a machine other people log in to, another local process could take the port while the router is down and would receive your login token. It refuses a URL that is plain `http` to another machine, or that has an `@` in it.
- With your claude.ai login, a stream you interrupt is recorded with the token counts that had arrived by then, so its output count is too low. With an API key, the part that was streamed is estimated and counted.
- Claude Code 2.1.296 turns tool search off for any base URL that isn't Anthropic's, and then sends every tool's full definition on every turn: with many MCP tools that was 289 tools and about 1.4 MB a request, and autocompact kept refilling (tested 21–22 November 2026). Versions 2.1.322, 2.1.325 and 2.1.330 keep tool search on. Before 2.1.304 it was off behind a gateway ([Anthropic's MCP page](https://code.claude.com/docs/en/mcp), read 30 December 2026), so set `ENABLE_TOOL_SEARCH=true` there (`claude-t` does); the gate passes tool search's blocks through unchanged.
- Request bodies over `limits.max_body_bytes` (20 MiB by default) are refused with a 413. Raise it in `config.yaml` if long sessions with images hit it.
