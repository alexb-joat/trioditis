# Spending caps and provider limits

How Trioditis keeps cloud spend bounded, what it records, and what each provider reports about your account.

[← Back to the README](../README.md)

---

## Spending caps and call history

Every request for which a model was tried, or held back by a cap, is also stored in a small SQLite database, `metrics.db` in the data folder (owner-only, metadata only: route, model, tokens, cost, latency, the calling tool's name and a hash of the session id; never prompt text). `logs/decisions.jsonl` stays as it is. To share one record between several copies of Trioditis, keep it in Postgres instead: [Postgres, for more than one copy](deployment.md#postgres-for-more-than-one-copy).

The data folder is `~/.trioditis` on every system; set `TRIODITIS_HOME` in the shell or service that starts Trioditis to put it somewhere else (a `.env` file cannot). Up to 1.4.0 it could: if your `.env` still names a database, or a data folder with calls, caps or prices in it, that is not the one in use, cloud calls are held until you confirm ([Upgrading from a `.env` that named your data](#upgrading-from-a-env-that-named-your-data)). Versions up to 0.9.0 kept these files in `~/.hlidskjalv`, a folder shared with the dashboard now called [Lunete](https://github.com/alexb-joat/lunete): [Upgrading from 0.9.0 or earlier](deployment.md#upgrading-from-090-or-earlier) says how they move.

Before it routes a call to a cloud model, Trioditis checks today's and this month's spend against your caps in `budget.json` in the data folder (defaults if the file is missing: $1/day, $15/month):

```json
{"daily_usd": 1.0, "monthly_usd": 15.0}
```

**A mistake Trioditis can see in `budget.json` or `prices.json` holds cloud calls instead of loosening a cap.** They are held as over a cap, and the reason names the file and the mistake, when:

- the file can't be read or isn't one JSON object (a stray comma, a file this user can't open);
- a key is written twice, or is one Trioditis doesn't know (`"daily"` for `"daily_usd"`, `"in"` for `"input"`);
- a cap is written as text (`"0.1"`) or is a number too big to use, or a provider's cap has its name in other capitals than `config.yaml` (one exception below);
- a price entry has neither `input` nor `output`, has a price (a cache price too) that isn't a number of 0 or more, or has a `long_context` without a numeric `threshold`, or one that lacks an `input` or `output` price the entry has above 0.

A key that starts with `_` is a note and is never a mistake. Correct the file and cloud calls go out again, no restart needed. A mistake saved in `prices.json` while Trioditis runs does not lose the prices: until you correct it, calls that are never held (the Claude Code passthrough) or already under way count at the last good price of each model. A correct entry in a file with a mistake elsewhere applies at once, unless a key is written twice: then no entry of that file replaces a good one. An entry with a mistake that can still be priced counts beside the last good one, and the dearer of the two is used. A new entry with a mistake under the id Anthropic answers with never counts less than the price under the name in `config.yaml` or under the id without its date. A file that is wrong when Trioditis starts has no last good price, so a passthrough call to a model whose price can't be read then counts as one without a price. `trioditis check` shows the same reason before the first call. Three things hold nothing, because they can be meant, so read `check` for the first two: a cap for a provider `config.yaml` doesn't have (`check` warns; it applies to no call), a price under a name no model has, which leaves the model without a price (`check` names it), and an entry that gives only `input` or only `output`, which counts the other as $0. The exception: a cap under `anthropic`, the name the Claude Code passthrough's calls are recorded under, holds nothing when `config.yaml` writes its provider `Anthropic`; it doesn't cap that provider's calls, and `check` says so.

**Each routed cloud call is checked before it starts, including its own estimated cost.** Trioditis estimates the call from the prompt size ([counted on the high side](#how-the-caps-size-a-prompt)) and the request's `max_tokens` (or `assume_output_tokens` from `budget.json`, default 1024), plus a thinking budget sent without a limit, times the number of answers it asks for (`n`), and holds that amount against the caps until the real cost is recorded. The estimate is written to `metrics.db` before the request leaves, and the real cost replaces it on the same row. A burst of parallel requests therefore cannot all slip under a cap that only the first of them fits: a call whose estimate would cross a cap is refused the same way as one over it, with a reason such as `daily cap would be crossed ($0.9700 spent + $0.0200 pending + $0.0300 this call > $1.00)`. A hold that never reports back (a stream the client dropped before it began) expires after 15 minutes; a call that is still open keeps its hold, however long it takes.

**A call with an unknown outcome keeps its estimate.** A provider may bill a call whose answer never arrived, so Trioditis counts it: a request that was sent and then timed out (`upstream_timeout_s`, `total_timeout_s`) or lost its connection, and a call still running when Trioditis stops, restarts, crashes or is killed. A stream that you stop or that broke off counts what was streamed, as an estimate, also when that is more than `assume_output_tokens`, but never more than a `max_tokens` in the request (hidden or encrypted thinking, and text sent as a list of parts, count nothing there); a figure the provider sent before the break counts instead only if it is higher. An answer that reports 0 tokens counts its estimate. When another model then answers, both are counted. A call that surely did no work counts nothing: no connection (refused, DNS or TLS failure, no free connection), or an error status from the provider or a gateway in front of it, such as `401`, `429`, `504` or `524` (after a `504` or `524` the model behind the gateway may still have worked, so a provider that bills such calls would bill more than is counted here). A timeout can't always tell these apart (a proxy between you and the provider, or a `total_timeout_s` shorter than the time to connect), so such a call may be counted without having been billed. An estimate is at most as old as its day or month: it stops holding a cap when that window ends. To see them, `trioditis usage` says how much of the cost is an estimate (`--json`: `estimated_cost`), and each such row in `metrics.db` has `estimated` set to 1; a call that was cut off keeps status `102`. The estimate is not the bill: it can be higher or lower. A power cut can lose the last few writes.

**The Claude Code passthrough is metered, not capped.** Claude Code's requests to Anthropic are relayed unread; with an API key in the `x-api-key` header the estimate is written before each request leaves, the real cost replaces it after the answer, and it counts toward the caps for routed calls (a stream that you stop or Anthropic breaks off counts the input reported at its start plus the part that was streamed, [counted on the high side](#how-the-caps-size-a-prompt); an answer that lists several billed attempts in `usage.iterations`, after a fallback for example, counts every one at its own model's price; of the fees for the provider's server tools, only those under "Fees the answer names" below are counted), but the passthrough itself is never refused, because Claude Code would only stall. Calls without that header, such as those with a claude.ai login, go to plan usage and never count toward the caps. Anything sent as `Authorization: Bearer` is taken for a plan, however it is billed ([Claude Code](claude-code.md)). These calls name Anthropic's model ids, not yours. A price in `prices.json` under the id Anthropic answers with is used first. Without one, the price under the name in `config.yaml` whose `id` is that model counts (the dearest, if several names have it), and so does a price under the id without its date (`claude-haiku-4-5` for `claude-haiku-4-5-20251001`); such a call never counts less than `assume_unpriced_usd`. A model that none of these matches has no price.

Over a cap, cloud models are skipped and the route's local model answers instead, the same way it would if the cloud model were down. The skip is logged in `failed_attempts`, so [Lunete](https://github.com/alexb-joat/lunete) shows it. A route with no local model returns `429 budget_exceeded` instead of a bill. `trioditis explain` and `POST /v1/route` skip a held model too, with the reason, and count nothing toward the caps themselves. Edits to the file apply on the next request, no restart needed.

**A cloud model that answers 200 without an answer in it counts its estimate**, and the next model is still asked (not for a streamed request whose answer has no `Content-Length`: it goes to the client as it is and counts its estimate, a web page too). A 200 says that the provider did the work, so an empty body, an `error` object or an answer cut short may have been paid for. A stream that ended early, sent to a request without `stream`, counts the tokens it reported, or the estimate when it reported none; when its connection is lost instead, the estimate counts. `trioditis usage` shows such a try as a failed call of that model, and its entry in `failed_attempts` says `usage_missing`: the amount is an estimate, not a bill. If the estimate fills the cap, the next cloud model is held. Two things count nothing: a whole reply without an answer that reports 0 tokens, and a web page, which comes from a wrong `base_url` or a sign-in page and not from a model. A web page is recognised by two signs together, its type (`text/html`) and a body that starts as a page; with only one of them the estimate counts. An error status (429, 500, 503) counts nothing either: the provider says that it failed.

**If `metrics.db` can't be written** (a full disk, a data folder made read-only), calls can't be counted, and the caps are sums over that file, so they can't hold. Trioditis then holds every cloud call the same way as one over a cap: the route's local model answers, or a route with no local model gets `429 budget_exceeded` with a message that starts `cloud calls are held:` and names the folder; the error itself is in the server's log only. Local calls keep answering. The server prints one warning when writes start failing and one line when they work again; once a write succeeds (the next local call, or the record of a refused one), cloud calls go out again with no restart. A routed call whose estimate can't be written is not sent. The real cost of a call already under way when the failure starts is kept in memory and written when writes work again, before the same router lets the next cloud call out, and so are the calls of the Claude Code passthrough, which is never refused: up to 1,000 calls (the server prints a warning when it can keep no more). If Trioditis stops first, a routed call stays counted at its estimate, and so does a passthrough call whose estimate was written before the failure; the others are lost. When several routers share one Postgres database, a router stores the calls it kept only when it records its next call. Until then the other routers don't see that spend, and their cloud calls can go over a cap by that much.

Spend is calculated from `prices.json` in the data folder, the same file Lunete reads (USD per million tokens, keyed by model name in `config.yaml`):

```json
{"claude-sonnet": {"input": 2, "output": 10, "cache_read": 0.10, "cache_write": 2.50, "cache_write_1h": 4}}
```

These are Anthropic's prices for Claude Sonnet 5.5, the model `claude-sonnet` is in `config.example.yaml`, read on 25 December 2026 ([pricing](https://platform.claude.com/docs/en/about-claude/pricing)); [cached prompt tokens](#cached-prompt-tokens) explains the last three.

Rather than typing prices, import them (*experimental*, like `plan`, `refit` and `reinforce`: see [compatibility.md](compatibility.md)) from a provider-facts file, which lists each model's price with the documentation page it came from (for example the one [Ninshubur](https://github.com/alexb-joat/ninshubur) writes from the providers' own pages with `ninshubur export provider-facts`, in Ninshubur releases after 0.3.1). Models are matched by the `id` in `config.yaml`; prices of models it does not list are left as they are, and each imported entry keeps its `_source` and `_fetched` date:

```bash
trioditis prices import provider-facts.json --dry-run   # show old -> new
trioditis prices import provider-facts.json
```

It warns when a configured model's price was read more than 30 days ago.

A model whose price rises with the prompt size carries a tier. Above `threshold` prompt tokens, the tier's prices apply to the whole call. The name and prices here are invented, so put in your model's own:

```json
{"my-long-model": {"input": 0.1, "output": 0.5, "long_context": {"threshold": 100000, "input": 0.5, "output": 2.5}}}
```

**A dearer service tier has its own price.** A request with `service_tier` `fast` or `priority` (OpenAI, Gemini), or `ultrafast`, is priced under `"priority"` or `"ultrafast"` in the model's entry, with the same keys as the entry itself:

```json
{"gpt": {"input": 2, "output": 10, "long_context": {"threshold": 272000, "input": 4, "output": 15},
         "priority": {"input": 4, "output": 20, "long_context": {"threshold": 272000, "input": 8, "output": 30}}}}
```

These are OpenAI's Standard and Fast prices for GPT-6.2 Sol, read on 25 December 2026 ([pricing](https://developers.openai.com/api/docs/pricing)). Without that block, or without any entry for the model, the model is not asked while a cap is set (any cap, of another provider too; `$1` a day and `$15` a month are set by default), and the answer says so. The same goes for a tier Trioditis doesn't know, such as `scale` or `performance`; `auto`, `default`, `standard`, `standard_only`, `flex` and `on_demand` count as no dearer tier. With no cap at all (`{"daily_usd": Infinity, "monthly_usd": Infinity}` in `budget.json` and no cap under `providers`) the call is sent: the server's output and the decision's reasons say that its cost is not known, and the call is marked unpriced unless the provider answers in the standard tier or OpenRouter names what it charged. The tier named in the provider's answer counts: a request it served as `default` costs the standard price. An answer in a dearer tier that nobody asked for (an OpenAI project can be set to Fast) can't be foreseen, so it is held at the standard price, and one call can pass a cap by the difference. Without a price it counts at 2.5 times the standard price (GPT-5.5 costs that much in Fast, most models twice or less; six times for Ultrafast), is marked unpriced, and the server's output says so. Claude's compatible endpoint ignores the field.

**Claude's side work counts at its own model's price.** With the advisor tool, compaction or a server-side fallback, the answer's top-level counts leave work out, and `usage.iterations` lists every part with its model. Each part is priced by its own model's entry ([advisor](https://platform.claude.com/docs/en/agents-and-tools/tool-use/advisor-tool), [compaction](https://platform.claude.com/docs/en/build-with-claude/compaction-threshold), [fallback](https://platform.claude.com/docs/en/build-with-claude/refusals-and-fallback/server-side-fallback), read on 25 December 2026). A part whose model has no price adds nothing to the cost: the call is marked unpriced and the server's output names the model. So give the advisor's and the fallback's model an entry too. A stream that ends early never sends the list.

**Thinking tokens count as output.** When an answer's `total_tokens` is more than `prompt_tokens` and `completion_tokens` together, the rest counts as output. Gemini reports thinking that way and bills it as output. A provider whose total holds something cheaper is counted too high, never too low.

**Fees the answer names are added.** On the Claude Code passthrough, an answer that says `inference_geo: "us"` costs 1.1 times on its tokens, one that says `speed: "fast"` (fast mode) counts at the entry's `fast` price, or 2 times the standard one, and each web search it reports adds $0.01 ([Claude pricing](https://platform.claude.com/docs/en/about-claude/pricing), read on 26 December 2026). A stream with an API key that is cut or stopped before a search is reported counts the searches held for its request. OpenRouter says what it charged in `usage.cost`; when that is more than the price list gives, it counts ([usage accounting](https://openrouter.ai/docs/cookbook/administration/usage-accounting)). Other fees are not counted: audio rates, OpenAI's web search calls, Claude's code execution.

<a id="cached-prompt-tokens"></a>
**Cached prompt tokens** count at the `input` price unless the entry says otherwise. Many providers charge less for tokens read from their cache, and Anthropic charges more for tokens written to it, so for Claude Code with an API key, where most of each turn is usually read from the cache, the count without these prices can be many times the bill. Add up to three prices, in USD per million tokens like the others, copied from the provider's page:

```json
{"claude-opus": {"input": 4, "output": 20, "cache_read": 0.20, "cache_write": 5, "cache_write_1h": 8}}
```

These are Anthropic's prices for Claude Opus 5.6, read on 24 December 2026 ([prompt caching](https://platform.claude.com/docs/en/build-with-claude/prompt-caching)); `cache_write` is for tokens kept 5 minutes, `cache_write_1h` for an hour. A turn with 2,000 new input tokens, 180,000 read from the cache, 1,000 written for 5 minutes and 800 output tokens costs $0.008 + $0.036 + $0.005 + $0.016 = **$0.065**. Without the three prices it counts 183,000 input tokens and 800 output tokens: $0.748.

- A price you leave out counts as before: `cache_read` and `cache_write` at the `input` price, `cache_write_1h` at `cache_write`. For Claude models give all three. With `cache_read` alone, tokens written to the cache count less than Anthropic charges, and so does an hour's write without `cache_write_1h`.
- For Claude Code with an API key, written tokens count as an hour's when the answer doesn't say how long they are kept.
- A `long_context` tier has its own: write them inside it too. A tier without them counts cached tokens at the tier's `input` price. Cached tokens count toward `threshold`.
- Routed calls use `cache_read` for the `cached_tokens` a provider reports and `cache_write` for its `cache_write_tokens` (OpenRouter reports both). When the client's own marks ask for an hour, all written tokens count at `cache_write_1h`, because the answer doesn't say which ones are kept that long. The estimate held against the caps before a call takes the whole prompt at the `input` price, or at `cache_write` when Trioditis asks for caching itself or the request carries cache marks of the client's own, and at `cache_write_1h` when a mark asks for an hour. A stream you stop is recorded the same way.
- `trioditis prices import` keeps the cache prices you wrote, because the facts file has none, and says so: check them when the input price changes.
- `trioditis check` names the cloud models whose key is set and whose entry has no `cache_read`, and warns about a Claude model at OpenRouter that Trioditis caches and that has no `cache_write`: its written tokens would count too low. Costs already recorded are not recalculated.

**Fast mode** costs more than the standard price, and an answer that ran in it says so (`"speed": "fast"` in its `usage`). Give its price beside the standard one:

```json
{"claude-opus": {"input": 4, "output": 20, "fast": {"input": 8, "output": 40}}}
```

These are Anthropic's prices for Claude Opus 5.6, read on 25 December 2026 ([fast mode pricing](https://platform.claude.com/docs/en/about-claude/pricing#fast-mode-pricing)). Without `fast`, such a call counts at twice the entry's price, a `long_context` tier's too, because every Claude model with a fast mode cost exactly twice its standard price that day; the server's output then says once per model that the price is missing. A cache price that `fast` leaves out rises by the same factor as `input`. The price in `fast` holds for every prompt size. A request that asks for fast mode (`"speed": "fast"`) is held against the caps at the fast price, and counts at it when its answer doesn't say how it ran. `trioditis prices import` keeps the price you wrote.

**A model Ollama runs on its own servers counts as cloud**, though its provider is `local: true`: one its `/api/tags` lists with `remote_host`, or named `…:cloud` or `…-cloud`. The router asks for that list before any chat call to a local provider, whether routed or asked for by name, unless the name already says it. Such a call is checked against the caps, recorded as a cloud call, and ordered by its price under `prefer: cheapest`, last when it has none. Trioditis knows no price for these models: add one to `prices.json` under the model's name in `config.yaml`, or set `assume_unpriced_usd` in `budget.json`. `trioditis check` marks each one and says whether it has a price. If the list can't be read, a model whose name doesn't say it counts as local here, though a local-only prompt still isn't sent to it.

**A cloud model without a price counts as $0 toward the caps** unless you set `"assume_unpriced_usd": 0.05` (an assumed cost per such call) in `budget.json`; Lunete raises an alert when calls without a price happen, so add every cloud model you use. A price of $0 counts nothing too, and is right only for a model whose provider charges nothing: `trioditis check`, the server's output at its start and the reasons of each call name a cloud model that has one, unless its `id` ends in `:free`, as OpenRouter's free models do. Streaming answers carry their token usage too: Trioditis asks the provider for it (OpenAI's `stream_options`) and retries once without for a provider that doesn't know the option, or set `stream_usage: false` on that provider. A priced cloud answer that comes back without usage, or without both its prompt and its completion tokens, is charged its estimate (the prompt's size plus `max_tokens`, or `assume_output_tokens`), and its log line says `usage_missing`, so it never counts $0. A stream you stop early (the client closes it) never gets its usage event, so it is charged for the prompt plus the part that was streamed, [counted on the high side](#how-the-caps-size-a-prompt), and its log line also says `cancelled`. A stream that the provider breaks off before it reports usage is charged the same way, and its log line says `stream_broken`. A try that ended in an error status, `504` and `524` included, counts nothing, though a provider may charge for it. A try that got no status (a lost connection, a timeout of Trioditis's own) counts its estimate. Local models always cost $0.

**Caps per provider** go in the same file, under the provider names from `config.yaml`, on top of the global ones:

```json
{"daily_usd": 1.0, "monthly_usd": 15.0, "providers": {"openrouter": {"monthly_usd": 5.0}, "anthropic": {"daily_usd": 0.5}}}
```

A provider over its own cap is skipped while the others stay available.

### Upgrading from a `.env` that named your data

Up to 1.4.0 a `.env` could set `TRIODITIS_HOME`, `HLIDSKJALV_HOME` or `TRIODITIS_DATABASE_URL`. From 1.5.0 it can't, so Trioditis would read other caps and start the spending count at $0. It holds routed cloud calls instead (local models keep working, and `/v1/messages`, which has no cap, is not held) when `.env` has:

- a data folder variable that would put the data in another folder than the one in use, and that folder holds `metrics.db`, `budget.json` or `prices.json`, or can't be read; or
- `TRIODITIS_DATABASE_URL`, when the environment doesn't set it.

A variable set in the shell, the service, the Docker image, Compose or Kubernetes counts, not the file, so those are not held. The refused call gets a 429 (`budget_exceeded`) that only says to run `trioditis check` on the router's computer, because the client may be elsewhere, or a coding agent that would answer for you. `trioditis check` and the start of `serve` say what changed, where the data named in `.env` is, and the two ways on:

- **Keep the earlier data:** move the line from `.env` to the shell or service that starts Trioditis, as a full path, and start it again. Do that only if you wrote that `.env`: the folder sets your caps and prices, and a `trusted.json` in it can allow other addresses for your keys. That is why Trioditis names the folder but prints no line to paste for it.
- **Go on with the data in use now:** run the line that `check` or the start of `serve` prints. It is `trioditis trust --current-data` with the full path of the program, the `.env` and, when the service sets one, the data folder, so it works from any folder and shell. The answer is remembered in `trusted.json` in the data folder and covers only the folder or database it was given for (of a database, only a hash of the `.env`'s path and the host, port and name is kept, never the user or password). No restart is needed, and nothing in the project folder can give it. `trust --remove --current-data` takes it back. In a service or container, setting the variable to the folder in use (or `TRIODITIS_DATABASE_URL=`, empty) where it starts says the same.

A folder that is not there when Trioditis starts, for example on a drive that is not connected, gets a warning and no hold: it can't be told from a folder that never existed. Connect it and start Trioditis again.

### How the caps size a prompt

Before a call, and for a call whose provider reports no usage, Trioditis has to estimate the tokens. It counts one token for every two Latin letters or spaces, one for every digit or sign, and one for every 2.5 bytes of anything else (a Cyrillic letter is two bytes, a Chinese character three). This is meant to be too high: a hold that is too low lets calls past a cap, while one that is too high only refuses a large prompt somewhat early when little is left of the cap, and the real cost replaces it as soon as the provider reports it. Up to 25 December 2026 it was four characters a token for any text, which was too low for all of these:

| Text | Characters per token, measured | Old estimate, share of the real count | Estimate now |
|---|---|---|---|
| English prose | 3.4 | 85% | 174% |
| Python and JSON | 2.3 | 57% | 142% |
| Serbian, Latin letters | 2.1 | 54% | 111% |
| Russian | 2.4 | 60% | 184% |
| Table of numbers and ids | 1.6 | 41% | 156% |
| Chinese and Japanese | 0.9 | 23% | 108% |

Measured on 25 December 2026 against the token usage that Claude Opus 5.6 reported for one invented passage of each kind, 450 to 3,300 characters long. Other providers' models may split text differently; none of them was measured.

Everything else in the request counts too: `response_format`, `prediction`, tool definitions (plus 804 tokens, the most Anthropic adds for them) and every other field. Its pictures count the most that the provider's documentation says one can cost, whatever their real size, because an address doesn't tell it (read on 25 December 2026):

| Model id contains | Tokens a picture | Source |
|---|---|---|
| `claude` | 4,784 | [Anthropic](https://platform.claude.com/docs/en/build-with-claude/vision) |
| `gemini-3` and later | 2,240 | [Google](https://ai.google.dev/gemini-api/docs/media-resolution) |
| `gpt-6-astra`, `gpt-5.6` | 36,000; with `"detail": "high"` 3,000, with `"low"` 308 | [OpenAI](https://developers.openai.com/api/docs/guides/images-vision) |
| `gpt-5.5`, `gpt-5.4` | 12,000; `gpt-5.5` with `detail` as above | OpenAI |
| `gpt-5.1`, `gpt-4.1`, `gpt-4o` | 1,445 | OpenAI |
| `gpt-4o-mini` | 48,169 | OpenAI |
| another `gpt-` | 36,000, an assumption: OpenAI publishes nothing for `gpt-6.1` to `gpt-6.3`, say | |
| anything else | 48,169, an assumption: the highest of the above | |

If a cap refuses calls with pictures too early, send `detail`. Some things have no published most: a PDF or another file that isn't text, a film, a file sent as an address or id, a picture for Gemini 1 or 2, and what a web search brings (`web_search_options`, `plugins`, a tool that the provider runs, a model id with `:online`). A lost Claude Code answer has no window to count: a PDF then counts its pages where they can be seen, and at least 45,680 tokens where they can't, which is too low for a long PDF with compressed object streams. A call with one of them counts the model's whole `context_tokens`, so set that to the real size of its window. A cloud model without `context_tokens` counts 1,000,000 tokens for such a call (routing still takes its window as 8,192), and `trioditis check` names it. The same amount is recorded if you stop its stream before the provider reports usage. Sound counts a token for every 32 characters of its base64, at the entry's `input` price; a provider's higher price for sound isn't in it, nor is a fee per web search in the amount held before the call.

OpenAI writes prompts to its cache without being asked from GPT-5.6 on and charges 1.25 times the input price for that ([prompt caching](https://developers.openai.com/api/docs/guides/prompt-caching)), so those calls are held at `cache_write` if the entry has it. Add it.

### Request fields the caps can't count

Providers take fields that may run, or bill, more than the model in your config. OpenRouter has `models` (fallback models), `preset`, `deferred_tools` (extra model turns), `web_search_options`, plugins and server tools. A LiteLLM proxy used as a provider has `fallbacks`, `context_window_fallbacks`, `content_policy_fallbacks`, `router_settings_override`, `user_config`, `context_window_fallback_dict` and `deployment_id`. An `extra_body` field that holds any of these, plugins, tools, `model`, a dearer or unknown `service_tier`, `max_tokens` or `max_completion_tokens`, or a `tool_choice` that forces or lists a server tool, is left out too. A server tool that a `tool_choice` of `allowed_tools` lists is taken out of that list. Trioditis lets through only the plugins `armor`, `context-compression`, `file-parser` (not with the `mistral-ocr` engine), `moderation`, `response-healing` and any set to `"enabled": false`, and the tool types `function`, `custom`, `openrouter:apply_patch` and `openrouter:datetime`. A tool without a `type` stays when it has a `function` or a `name`; one without either, such as `{"google_search": {}}`, is a server tool. When Trioditis picks the model, it sends the request without the rest and says so in the `X-Trioditis-Dropped` header and in the call's reasons: an answer to a request that asked for web search then comes without a search. Without the provider's tool search, tools marked `defer_loading` are sent whole. When you name a cloud model, such a request is refused (400). To use another model, add it to your config and ask for it by name.

A PDF sent to a model that reads no files may still be parsed by OpenRouter's paid OCR, which the caps don't count. `provider` and `service_tier` are sent as they are and can pick a dearer host or tier of the same model: a tier is priced, or refused, as described above, a dearer host only when OpenRouter's `usage.cost` names what it charged. Other gateways' own switches for paid work are not known to Trioditis.

### Web searches and US-only inference

A provider bills some things beside tokens, and the caps count them on top of your prices (read 26 December 2026):

| What | Counted | Source |
|---|---|---|
| US-only inference (`inference_geo: "us"`) | every token price times 1.1 | [Anthropic](https://platform.claude.com/docs/en/about-claude/pricing#data-residency-pricing) |
| A web search, Claude or OpenAI models | $0.01 | [Anthropic](https://platform.claude.com/docs/en/about-claude/pricing#web-search-tool), [OpenAI](https://developers.openai.com/api/docs/pricing) |
| A model id with `search-preview` | $0.025 | [OpenAI](https://developers.openai.com/api/docs/pricing) |
| Google Search, Gemini 3 and later | $0.014 a search | [Google](https://aistudio.google.com/docs/pricing) |
| Google Search, Gemini 1 and 2 | $0.035 (Google's price for 2.5 Flash-Lite, a grounded prompt) | Google, same page |

Before a call, each search tool counts its `max_uses`, and one without it counts 10 searches, an assumption: no provider publishes a most. `web_search_options`, the `web` plugin and an `:online` model id count one more. After the call, the number of searches the answer reports is recorded. A request that always searches counts one when the answer reports none. Claude Code calls with an API key count both the same way.

A routed call to a cloud model is sent without its search tools, `web_search_options` and the `web` plugin (see above), and the caps still count their searches as asked: the figure for such a call is on the high side.

Not counted: Google's and OpenAI's free allowances (so these figures are on the high side), OpenRouter's other search engines, some of which cost more (Exa's deep reasoning $0.015; Firecrawl adds $0.0125 a result, [OpenRouter](https://openrouter.ai/docs/guides/features/server-tools/web-search)), OpenAI's 10% for regional processing, US-only inference set for a whole Anthropic workspace (no call is held for it, and only an answer that says so is recorded with it), and the fees of other provider tools such as code execution.

### Prompt caching for Claude at OpenRouter

A chat sends its whole history every turn. For a Claude model at OpenRouter, Trioditis adds one field to the request, `"cache_control": {"type": "ephemeral"}`, so OpenRouter keeps the prompt for 5 minutes and the next turn reads the shared part from the cache. The prices below are from [OpenRouter's documentation](https://openrouter.ai/docs/guides/best-practices/prompt-caching), read on 25 December 2026; the rest is arithmetic. No live call was made.

- **Writing costs more than plain input: 1.25x. Reading costs far less.** The page says 0.1x; OpenRouter's own model list, read the same day, charges 0.05x for Opus and Sonnet 5.5 and 5.6, 0.025x for Fable 5.2 and 0.1x for Haiku 5.5, as Anthropic's pricing page does. Copy the model's own price. A prompt that is written and never read back costs a quarter more.
- **So a chat's first turn is sent without the field**, and a one-turn chat costs what it did. Trioditis adds it once an earlier answer is in the conversation.
- **It pays when the next turn comes within 5 minutes.** Written once and read once, a prompt costs 1.25 + 0.05 = 1.30 times its input price on Opus 5.6 (1.35 on Haiku 5.5), against 2 without caching.
- **Example:** 30 turns that share a 20,000-token opening, at Opus 5.6's $4 per million input tokens: $2.40 for that part without caching, $0.29 with it (once plain, once written, 28 times read). The tokens each turn adds are written once at 1.25x.
- **It loses** when a chat ends at its second turn, or when each turn comes more than 5 minutes after the last: input then costs up to a quarter more. The same goes for single requests that carry example answers in `messages`. If most of your use looks like that, set `cache_claude: false` under the provider in `config.yaml`.
- A prompt under the model's minimum (512 to 4,096 tokens, by model) is not cached and costs the same as before.
- A client that sends cache marks of its own keeps exactly those. Every other model and provider gets the request it got before.
- OpenRouter can serve a Claude model from several providers, each with its own cache. By its page, a chat stays with one provider once a cache hit was seen, so until then a prompt may be written more than once. A client can send OpenRouter's `session_id` in the request body to hold it from the start; Trioditis passes that on and sends none of its own.

Give the model `cache_read` and `cache_write` in `prices.json`, or the caps count its written tokens too low and its read ones too high. The **cache hit** column of `trioditis usage --outcomes` shows whether it works.

## When a provider says "too many requests"

A model that answers `429` is skipped like one that is down, and the next candidate is tried. If **every** model that was tried answered `429`, the client gets a `429` with `"type": "rate_limited"` and a `Retry-After` header holding the shortest wait among them, instead of a `502` it would retry at once. A route over its budget still answers `429` with `"type": "budget_exceeded"`, which means stop, not wait. Trioditis never sleeps inside a request; waiting is the client's call. It does remember the wait: until it is over (or until a reported rate limit at zero refills), that provider's models are tried last by every request, so the next ones go straight to a model that can answer. A provider's wait is the one it asked for (its `Retry-After` in seconds or as an HTTP date, at most an hour); one that named none is tried last for 15 seconds, or until a rate limit it reported at zero refills if that is later, and `Retry-After` gives that instead. `logs/decisions.jsonl` records which of the two it was in an `error` field.

## Usage reports

`trioditis usage` reads the metrics database and prints calls, errors, tokens and spend per group. A request Trioditis refused itself, such as a private prompt sent to a cloud model by name (422), called no model and is not counted; `trioditis watch` shows it. The command needs no config and never writes to the database, so it is safe while the router runs. If the database is there but damaged, locked or not readable, it says so with what to do and ends with exit code 1; "no calls recorded yet" (exit code 0) means that there is no record so far:

```bash
trioditis usage                          # last 24 hours, per model
trioditis usage --since 7d --by client   # per calling tool
trioditis usage --since month --by day
trioditis usage --session eval/run-7 --json
```

`--since` and `--until` take `30m`, `24h`, `7d`, `2w`, `today`, `month` or a date (`2026-10-01`). `--by` is `model` (the default), `route`, `provider`, `client`, `session` or `day`. With `--plan` it is `model-effort` (the default), `model`, `effort`, `day`, `source`, `person` or `agent`.

**Per tool.** Each call records the calling tool's name: the `X-Trioditis-Client` header when a client sets one, else the first word of its `User-Agent` (`ninshubur/0.1 …` → `ninshubur`, `curl/8.5` → `curl`). Tools built on a shared library show that library's name; Cline, for example, sends `ai-sdk/openai-compatible/…` and appears as `ai-sdk`.

**Per session.** Requests that carry `X-Session-Id` (or the OpenAI `user` field) are stored under a hash of it salted with your install's secret, the same hash `logs/decisions.jsonl` holds; `--session ID` hashes the id you give the same way and matches on that, and also finds rows from before 0.9.3, which hold the unsalted hash (`--by session` lists those as a group of their own). A batch job that sends `X-Session-Id: myjob/<run id>` can therefore read back exactly what one run cost.

**Outcomes.** `--outcomes` swaps spend for how the answers went, each rate with a 95% interval (Wilson), so 1 error in 3 calls doesn't read like a finding:

```
model          calls        errors        cut off  asked again  cache hit
claude-sonnet     21   5% (1%-23%)              -            -          -
```

- **errors**: calls no model answered, or answered with an error status.
- **cut off**: answers that stopped at the length limit (`finish_reason: length`), out of those whose provider said why they ended. Raise `max_tokens` for that model or route.
- **asked again**: answers after which the same conversation was sent again within 2 minutes from the same session and tool, which usually means a regenerate or a retry. The 2 minutes run from the end of the answer to the next request, however long that one takes, and the same words with another picture or file are another conversation (in calls recorded before Trioditis hashed those, they still count as the same). Out of the answers recorded with a prompt fingerprint (from 0.6 on).
- **cache hit**: prompt tokens served from the provider's cache, out of the tokens of calls whose provider reports it (OpenAI and OpenRouter do; Anthropic's OpenAI-compatible endpoint has no prompt caching, so its calls show `-`). A token ratio, so it has no interval.

Each row counts a call under the model that answered it. A model that was asked first and failed is named below the table, with how often and why, with and without `--outcomes`:

```
failed tries (asked and gave no answer; the table counts a call under the model that answered): claude-sonnet 11 (503)
```

A model that a spending cap held was not asked, so it isn't there. Calls recorded before Trioditis kept these names are not in it either. `--json` has them under `failed_tries`, and `trioditis refit` names them too, but its drift chart doesn't count them.

`-` means no data, never zero. `--json` always includes these rates, with the counts behind them.

## Plan usage

*Experimental:* this works and is tested, but its commands, files and output may still change in a minor release; [compatibility.md](compatibility.md) says what that means.

A subscription (Claude, ChatGPT) has usage meters instead of a bill. To learn how heavy each model and effort really is on those meters, Trioditis can keep a ledger of plan use beside its API calls: `plan_usage` (one row per message) and `plan_meter` (meter readings over time), in the same metrics database. Spend, caps and `trioditis usage` without `--plan` never read them.

```bash
trioditis plan import --claude-code --dry-run   # what would be imported, nothing written
trioditis plan import --claude-code             # token counts from Claude Code's transcripts
trioditis plan import events.json               # a plan-usage.v1 events file (format below)
trioditis plan import --meter meter.json        # plan meter readings
trioditis usage --plan --since 7d               # messages and tokens per model and effort, meter rise
```

Without arguments, `plan import` imports what the config's `plan:` section names (`claude_code: true`, `meter_file: PATH`, `person: LABEL`); the Linux daily timer runs it that way before `refit`. Every import can run again: rows are keyed by id, a repeat adds nothing, and a message seen half-written is completed with its final counts. Unchanged transcripts are skipped.

**What is kept, and what never is.** From Claude Code's transcripts (`~/.claude/projects`, or `$CLAUDE_CONFIG_DIR`): each assistant message's token counts (uncached in, cache read, cache write, out), model, effort, speed, whether a subagent sent it, its time, its position and context size in its conversation, and salted hashes of the message and session ids. Message content, folder names, paths, branches, titles and URLs are never written. The salt is a random secret in `plan-salt` in the data folder (owner-only), made the first time Trioditis needs it (by `serve` or the first import). Claude Code deletes old transcripts after a while, so the daily import is what keeps the history. Effort is kept as the transcript writes it (its `effort` or `perTurnEffort` field).

**`plan-usage.v1`**, one event per message sent, never any text:

```json
{"format": "plan-usage.v1", "events": [
  {"id": "e-1", "at": "2026-11-08T09:00:00Z", "source": "browser-extension", "service": "claude",
   "model": "Opus 5.5", "effort": "max", "task": "code", "tokens_in_est": 300, "tokens_out_est": 900,
   "tokens_measured": false, "thread_turns": 4, "thread_tokens_est": 5200, "thread_fp": "3f9a0c1d",
   "suggested": "Sonnet 5.5", "followed": false, "regenerated": false, "asked_again": false, "vote": 0}]}
```

`id`, `at` (ISO time, or epoch seconds or milliseconds) and `model` are required; an event without them is rejected. Other fields are dropped, and so is any string longer than three short words or 40 characters, so free text can't reach the database even if an exporter sends it. The import prints how many events and fields it rejected.

**Meter readings** come as `{"format": "plan-meter.v1", "readings": [{"at": …, "meter": "weekly_all", "model": null, "percent": 17, "resets_at": …}]}`, or as snapshots, `{"history": [{"at": …, "limits": [{"kind": "weekly_all", "model": null, "percent": 17, "resets_at": …}]}]}`. `usage --plan` adds up how far each meter rose in the window. Meters show whole percents, and a reset (the percent drops or the reset time moves) counts the new window from zero. A reading up to 5 points lower with the same reset time counts as a late one, not as a reset, and so does a reading of a window that has already ended. In a file without reset times, any drop of up to 5 points counts as late.

### Measure your own effort weights
How much heavier is the top effort than the one below it? Providers don't publish a figure, so measure it on your own prompts:

```
python scripts/effort_trial.py run --prompts prompts.json --out ~/trial --meter-file METER_FILE
python scripts/effort_trial.py report --out ~/trial
python scripts/effort_trial.py blind --out ~/trial --prompts prompts.json
```

- `prompts.json` is `{"prompts": [{"id": "code", "text": "..."}]}`. Use prompts with nothing private in them.
- Each prompt runs once per effort (default `medium,high,xhigh,max`) through `claude -p`: tools off, no user or project settings, a short neutral system prompt. It bills to whatever Claude Code is signed in with. `--bare` is never used, because it switches to API-key billing.
- Runs go one at a time, one effort per batch, with a pause between batches (`--gap`, 360 s) so the meter file gets a fresh reading. The run stops if the weekly meter rises more than `--max-weekly-rise` points (3).
- `report` gives output tokens per prompt (thinking included), the geometric mean ratio of each effort against the top one with a 95% t-interval on the log scale, and the meter rise per batch. The meter is in whole percents and counts everything else using the plan at the same time, so treat it as a rough check. The daily `refit` fits meter points per token from everyday use instead ([plan weights](staying-current.md#plan-weights)).
- Answers stay in the output folder, readable by you only. `blind` writes them under shuffled letters, with the key in `key.json`.

## What providers report about your account

There is no universal API for balances and limits, so Trioditis collects what each one offers and writes it to `accounts.json` in the data folder every 5 minutes (also `GET /v1/accounts`), for Lunete to show:

| Provider (by host) | What you get | What it needs |
|---|---|---|
| openrouter.ai | The key's usage and limit, budgets; with a *management* key in `admin_key_env`, the account balance | the normal API key |
| api.anthropic.com | This month's organization spend from the Admin API's cost report (Anthropic calls that API legacy since; read 25 December 2026) | an Admin API key (`sk-ant-admin…`) in `admin_key_env`; organizations only, individual accounts have no Admin API |
| api.openai.com | This month's organization costs | an admin key in `admin_key_env` |
| any other | nothing yet (an adapter is ~30 lines in `trioditis/accounts.py`) | |

```yaml
providers:
  openrouter:
    base_url: https://openrouter.ai/api/v1
    api_key_env: OPENROUTER_API_KEY
    admin_key_env: OPENROUTER_MANAGEMENT_KEY   # optional, read-only use
```

Admin keys are only ever sent to that provider's own host, with GET requests, and never used for model calls. Independently of adapters, the **rate-limit headers** every provider returns (requests and tokens remaining, when they refill) are kept per provider in the metrics database.

Your Claude *subscription* (the 5-hour and weekly limits of a Pro/Max plan) is not reachable through an API key at all; Lunete estimates it from Claude Code's transcripts instead.
