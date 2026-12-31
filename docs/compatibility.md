# Compatibility: what stays stable

This page lists everything you can build on: commands and flags, environment variables, HTTP endpoints and headers, error shapes and the files Trioditis writes. Each item carries one of three labels. The config file has its own page, [configuration.md](configuration.md), with the same labels.

`tests/test_contract.py` reads these lists from the code: a command, flag, variable, endpoint, header, database column or log field that is missing here, or listed here but gone from the code, fails the test suite.

## The labels

- **stable**: from 1.0.0, it keeps its name and meaning for every 1.x release. New optional flags, keys, fields and columns may be added; nothing stable is renamed, removed or made to mean something else before 2.0.
- **experimental**: it works and is tested, but its shape may still change in a minor release (1.1, 1.2 and so on). Every change is in the [CHANGELOG](../CHANGELOG.md). Today this covers `reinforce`, `refit`, `plan`, `prices`, the notebook, the route picker's shadow log, the rate-limit table and the hardware and account files.
- **internal**: there for the program or its tests. It may change in any release; don't depend on it.

**Deprecation.** A stable item is removed only in a major release. Before that it is deprecated: it keeps working, prints or logs a one-line warning that names its replacement, and the CHANGELOG says so, for at least one minor release.

**Version numbers.** What makes a release major, minor or patch, and when one is made, is in [RELEASING.md](../RELEASING.md): a new row in these tables needs at least a minor release, and a stable row removed or relabelled needs a major one. `scripts/release_grade.py` checks every release against these tables and the CHANGELOG. Releases before 1.0.0 followed the deprecation rule too: an old name or path kept working with a warning. 0.9.1 moved the data folder from `~/.hlidskjalv` to `~/.trioditis` (variable `TRIODITIS_HOME`); the old path and `HLIDSKJALV_HOME` are still read, with a warning.

**Python and systems.** Trioditis needs Python 3.11 or newer. CI runs the full test suite on Python 3.11 to 3.15 on Ubuntu, Windows Server 2022 and Windows Server 2025, and on 3.11 and 3.15 on macOS. The Docker image uses Python 3.15. Other versions and systems may work but are not tested.

**Messages are not part of the contract.** The wording of errors, `--help`, warnings, `check` output and the decision log's `reasons` may change in any release; exit codes, error `type` values and field names don't.

## Commands and flags

`serve` runs when no command is given. Every command has `-h` / `--help`.

| Item | Label | Notes |
|---|---|---|
| `trioditis --config` | stable | the config file (default `TRIODITIS_CONFIG`, else `config.yaml` in the current folder) |
| `trioditis --version` | stable | prints `trioditis X.Y.Z` |
| `trioditis init` | stable | writes `config.yaml` and `.env`; a new `config.yaml` names the models your local servers list, else it is the example; never overwrites |
| `trioditis init --dir` | stable | folder to set up (default: the current one) |
| `trioditis init --no-detect` | stable | write the example config without asking the local model servers |
| `trioditis trust` | experimental | allows a provider's key and prompts to go to its address, when the pair is not built in. A provider marked `local: true` that isn't on this computer needs its own permission. The answer is kept in `trusted.json` in the data folder, which is not used when that folder is inside the config's folder or the one Trioditis was started in |
| `trioditis trust <provider>` | experimental | the provider's name in `config.yaml` |
| `trioditis trust --remove` | experimental | takes that permission back |
| `trioditis trust --current-data` | experimental | confirms that cloud calls go on with the data folder and database in use, though `.env` names others (one answer per folder or database named); with `--remove`, takes that back |
| `trioditis serve` | stable | runs the router |
| `trioditis serve --host` | stable | default `TRIODITIS_HOST`, else `127.0.0.1` |
| `trioditis serve --port` | stable | default `TRIODITIS_PORT`, else `8787` |
| `trioditis serve --quiet` | stable | no line per request on stdout; default `TRIODITIS_QUIET` (`1`, `true`, `yes` or `on`), else the lines are printed. The line's layout is experimental: read the decision log, not the lines |
| `trioditis watch` | experimental | prints the last requests from the decision log, one line each (route, model, provider, local or cloud, time, tokens, the detectors that kept it local, the models that failed first; never prompt text), then follows the log as `serve` writes it, across its move to `.1`; exits 1 with `--no-follow` and no log |
| `trioditis watch --lines` | experimental | (also `-n`) how many past requests to show first, default 10 |
| `trioditis watch --no-follow` | experimental | show the past requests and stop |
| `trioditis watch --log` | experimental | the decision log to read, default the config's `logging.path` |
| `trioditis check` | stable | validates the config and asks local servers for their models; exits 0 whatever state the models are in |
| `trioditis explain` | stable | the routing decision as JSON, without embeddings or a route picker; calls no model (it reads the call record for the spending caps and may ask local servers for their model list) |
| `trioditis explain <prompt>` | stable | the prompt to route |
| `trioditis eval-routes` | stable | route accuracy against a labelled CSV |
| `trioditis eval-routes --labels` | stable | CSV with `prompt` and `expected_route` |
| `trioditis eval-routes --log` | stable | instead of labels, counts picker/router disagreements in the decision log |
| `trioditis eval-routes --config` | stable | same as the option before the command |
| `trioditis eval-routes --dry-run` | stable | writes nothing |
| `trioditis eval-routes --compare-threshold` | stable | scores one `embeddings.threshold` against the config's |
| `trioditis eval-routes --notebook` | experimental | where a threshold proposal goes |
| `trioditis oversee` | experimental | judges each logged effort decision against what followed; writes `oversight.jsonl`; new in 1.1.0 |
| `trioditis oversee --judge` | experimental | `claude` (default, `claude -p --model sonnet`, no tools) or `ollama:<model>` (a local provider) |
| `trioditis oversee --max-calls` | experimental | at most this many judge calls of up to 10 cases each; default 6 |
| `trioditis oversee --timeout` | experimental | seconds per judge call; default 300 |
| `trioditis oversee --dry-run` | experimental | how many cases would be sent, and one with each text replaced by its length; calls and writes nothing |
| `trioditis oversee --log` | experimental | the shadow log to read |
| `trioditis oversee --claude-home` | internal | hidden; for tests |
| `trioditis results` | stable | measures picker and router on the public held-out set; writes a JSON file |
| `trioditis results --model` | stable | the picker model on the local server |
| `trioditis results --base-url` | stable | the local server; must be on this machine |
| `trioditis results --embeddings-url` | experimental | a second local server for the embeddings model (a `llama-server` started with one model serves only that one); must be on this machine |
| `trioditis results --own-labels` | stable | also score your own labelled prompts (counts only) |
| `trioditis results --out` | stable | default `trioditis-results.json` |
| `trioditis results --answers` | stable | per-prompt picker answers, by row number |
| `trioditis results --no-share` | stable | don't ask about sharing |
| `trioditis hardware` | stable | hardware and local-model suggestions; changes nothing |
| `trioditis hardware --json` | stable | machine-readable output |
| `trioditis usage` | stable | calls, tokens and spend from the metrics database |
| `trioditis usage --since` | stable | `30m`, `24h`, `7d`, `today`, `month` or `YYYY-MM-DD` (default `24h`) |
| `trioditis usage --until` | stable | same forms; default now |
| `trioditis usage --by` | stable | `model`, `route`, `provider`, `client`, `session` or `day` |
| `trioditis usage --session` | stable | one `X-Session-Id`, matched by its hash |
| `trioditis usage --db` | stable | the metrics database |
| `trioditis usage --outcomes` | stable | rates with 95% intervals instead of spend |
| `trioditis usage --json` | stable | machine-readable output |
| `trioditis usage --plan` | experimental | plan usage instead of API calls |
| `trioditis plan` | experimental | subscription (plan) usage |
| `trioditis plan import` | experimental | imports token counts and meter readings |
| `trioditis plan import <file>` | experimental | a `plan-usage.v1` events file |
| `trioditis plan import --claude-code` | experimental | token counts from Claude Code's transcripts |
| `trioditis plan import --meter` | experimental | plan meter readings |
| `trioditis plan import --db` | experimental | the metrics database |
| `trioditis plan import --dry-run` | experimental | writes nothing |
| `trioditis plan import --claude-home` | internal | hidden; for tests |
| `trioditis prices` | experimental | manages `prices.json` |
| `trioditis prices import` | experimental | prices from a provider-facts file, with sources |
| `trioditis prices import <facts>` | experimental | a `provider-facts.v1` JSON file |
| `trioditis prices import --prices` | experimental | the prices file to update |
| `trioditis prices import --dry-run` | experimental | writes nothing |
| `trioditis refit` | experimental | refits rates, latency and drift from the call record |
| `trioditis refit --days` | experimental | window in days (default 28) |
| `trioditis refit --db` | experimental | the metrics database |
| `trioditis refit --out` | experimental | the fitted file |
| `trioditis refit --notebook` | experimental | the findings log |
| `trioditis refit --prices` | experimental | the prices file to compare |
| `trioditis refit --json` | experimental | prints the fitted document |
| `trioditis refit --dry-run` | experimental | writes nothing |
| `trioditis reinforce` | experimental | the reinforcement loop (off unless the config has `reinforce:`) |
| `trioditis reinforce run` | experimental | gates each candidate change on your labelled prompts and adopts the one that passes |
| `trioditis reinforce run --dry-run` | experimental | prints the verdict and writes nothing |
| `trioditis reinforce revert` | experimental | takes back the last adopted value |
| `trioditis reinforce revert --all` | experimental | takes back every adopted value |
| `trioditis reinforce revert --dry-run` | experimental | writes nothing |
| `trioditis migrate` | stable | moves Trioditis's files from the old shared folder (`~/.hlidskjalv`, or `$HLIDSKJALV_HOME` when `TRIODITIS_HOME` is also set) to the data folder, leaving a link at each old path; `serve` does the same when it starts; nothing to do once moved; exits 1 when the move was refused (another program writing to `metrics.db`, or having it open when it must be copied to another disk, calls still in its write-ahead log because a program is reading it, an old folder that isn't writable, a lock it couldn't get), stopped partway, or both folders hold the files (except `hardware.json` and `accounts.json`, which it links again, keeping the newer copy); 0 when it moved, when there is nothing to move, and on Windows, where nothing moves yet. `--dry-run` exits 1 when both folders hold the files or a folder the move must write isn't writable, else 0 |
| `trioditis migrate --dry-run` | stable | shows what would move, or with `--to-postgres` be copied; writes nothing |
| `trioditis migrate --to-postgres` | experimental | copies the record in `metrics.db` into the database `TRIODITIS_DATABASE_URL` names, in one transaction, adding only rows it doesn't hold; the file is only read; exits 1 when nothing could be copied (no address, no such file, the database refused) |
| `trioditis migrate --db` | experimental | only with `--to-postgres`: copies the named file instead of the data folder's `metrics.db` |

**Exit codes** (stable): 0 when the command did its job. 2 when the command line is wrong (argparse's own errors, a value such as `usage --since 3q`, `usage --by colour` or a `TRIODITIS_PORT` that isn't a port, and options that don't go together, such as `eval-routes --log --dry-run`), or when `prices import` or `plan import` can't read or parse a file it was given (the facts file, the events file, an invalid `prices.json`), or `plan import` has no meter file to read. 1 for anything else that stopped the command: a missing or invalid config, a file it couldn't write, a metrics database it couldn't read (`refit --db` or `plan import --db` on a file that isn't SQLite), a local model it needed and couldn't reach, an address `serve` can't listen on (a port already in use), or a `prices import` with nothing to import (no configured cloud model is in the facts file, so no price is written).

## Environment variables

A `.env` file (`TRIODITIS_ENV_FILE`, default `.env` in the current folder) may set `TRIODITIS_API_KEY`, `TRIODITIS_PORT`, `TRIODITIS_QUIET` and the keys the config names with `api_key_env` and `admin_key_env`, if the name ends in `_KEY` or `_TOKEN` (in any case). A key under another name, such as `MY_APIKEY` or `OPENAI_API_KEY_2`, has to be renamed or set in the environment. Everything else comes from the environment Trioditis starts in: the file sits in whatever folder that is. So `TRIODITIS_HOME`, `TRIODITIS_DATABASE_URL`, `TRIODITIS_HOST` and `TRIODITIS_CONFIG` in a `.env` are ignored, and every command says so; `serve` and `check` name other names that were left out. Docker Compose (`env_file`) and a Kubernetes Secret made from the file put every name into the environment, where this limit does not apply. A variable already set in the environment wins over `.env`.

A line in `.env` is `NAME=value`. As in python-dotenv and Docker Compose, `export NAME=value` works too, and a `#` with a space before it starts a note (`NAME=value # note`). A value that holds ` #` itself goes in quotes. A line that can't be read is skipped with a warning that gives its number, never its text. Unlike there, a value fits on one line and nothing in it is expanded: `$OTHER` and `\n` stay as written.

| Item | Label | Notes |
|---|---|---|
| `TRIODITIS_API_KEY` | stable | the router's own key; clients send it as `Authorization: Bearer …`. Unset: only this machine may call, with the `Host`/`Origin` checks. Use plain ASCII letters, digits and signs in the key: the Messages passthrough can refuse a key with other letters |
| `TRIODITIS_CONFIG` | stable | default for `--config` |
| `TRIODITIS_TRUST` | experimental | pairs allowed besides `trusted.json`, space-separated: `VARIABLE@URL`, or just `URL` for a provider with no key; with `local=` in front (`local=VARIABLE@URL`) for a provider marked `local: true`. Never read from `.env` |
| `TRIODITIS_ENV_FILE` | stable | the `.env` file to load (default `.env`) |
| `TRIODITIS_HOST` | stable | default for `serve --host` |
| `TRIODITIS_PORT` | stable | default for `serve --port` |
| `TRIODITIS_QUIET` | stable | `1`, `true`, `yes` or `on` (any case): `serve` (and `uvicorn --factory trioditis.app:app_from_env`) prints no line per request |
| `TRIODITIS_GATE_UPSTREAM` | internal | where the Claude Code passthrough sends calls (default `https://api.anthropic.com`; https only); for tests |
| `TRIODITIS_HOME` | stable | the data folder (default `~/.trioditis`; see "Files") |
| `TRIODITIS_DATABASE_URL` | experimental | a `postgresql://` address: calls are recorded in that database instead of `metrics.db` (needs the `postgres` extra; [Postgres, for more than one copy](deployment.md#postgres-for-more-than-one-copy)) |
| `TRIODITIS_URL` | stable | the router address `claude-t` and `claude-t.ps1` check and point Claude Code at (default `http://127.0.0.1:8787`); read by those scripts, not by Trioditis |
| `TRIODITIS_UID` | stable | the user the container runs as in `docker-compose.yml` (default 10001, the image's own user) |
| `TRIODITIS_GID` | stable | the group the container runs as in `docker-compose.yml` (default 10001) |
| `HLIDSKJALV_HOME` | experimental | the old name of `TRIODITIS_HOME`, read only when that is unset, with a one-line warning; may be removed in a 1.x minor release |
| `CLAUDE_CONFIG_DIR` | experimental | Claude Code's own setting; `plan import --claude-code` reads transcripts there (default `~/.claude`) |

Provider keys live in variables you name yourself (`api_key_env`, `admin_key_env` in the config). Cloud calls follow `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY` (or their lower-case forms); calls to `local: true` providers never use a proxy.

## HTTP endpoints

With `TRIODITIS_API_KEY` set, every endpoint but `/health` needs `Authorization: Bearer <key>` (the passthrough endpoints take it in `X-Trioditis-Key`). Every `POST` needs `Content-Type: application/json` and a body under `limits.max_body_bytes`.

| Item | Label | Notes |
|---|---|---|
| `GET /health` | stable | `{"status": "ok", "anthropic_gate": true}` (plus `effort_apply` counts with `effort.claude_code: apply`); needs no key |
| `GET /v1/models` | stable | OpenAI-style list: `auto`, `route/<name>` for each route, then each model whose provider is available |
| `POST /v1/chat/completions` | stable | OpenAI-style chat; routed, then passed to the chosen provider (see "Request fields") |
| `POST /v1/route` | stable | the routing decision for a chat body, without calling an answering model: `route`, `model` (the one that would be asked first; null when each one is held by the spending caps or not pulled on its Ollama. A dry run doesn't notice a server that is down, so it still names a model there), `fallbacks`, `reasons`, `sensitive`, `local_only` |
| `POST /v1/messages` | stable | Claude Code passthrough to Anthropic ([claude-code.md](claude-code.md)) |
| `POST /v1/messages/count_tokens` | stable | Claude Code passthrough to Anthropic |
| `GET /v1/accounts` | experimental | each cloud provider's own view of your account: OpenRouter with its normal key, Anthropic and OpenAI with an admin key |
| `GET /v1/hardware` | experimental | hardware and local-model suggestions |

## Request fields

What Trioditis reads in a `POST /v1/chat/completions` body. Every other field goes to the provider unchanged, except `reasoning_effort`, which [effort on routed calls](configuration.md#effort-on-routed-calls) may set or remove, and the [fields the caps can't count](spending-and-limits.md#request-fields-the-caps-cant-count), which a routed call goes without and a named cloud model is refused with.

| Item | Label | Notes |
|---|---|---|
| `model` | stable | `auto` (route it), `route/<name>` (force a route), a model name from the config, or a provider's own model id |
| `messages` | stable | read for routing and the privacy check; sent on unchanged |
| `stream` | stable | streams the provider's answer through |
| `cache_control` | experimental | the client's own marks go on as sent. Without any, Trioditis adds `{"type": "ephemeral"}` for a Claude model at OpenRouter from a chat's second turn on (`cache_claude`) |
| `stream_options` | stable | Trioditis adds `include_usage: true` for a provider with `stream_usage` on |
| `tools` | stable | tool names count toward a route's `tool_keywords`; a request with tools goes only to models with the `tools` capability |
| `max_tokens` | stable | used for the cost estimate the caps hold, with `max_completion_tokens` beside it the larger one |
| `max_completion_tokens` | stable | used for the cost estimate the caps hold; with `max_tokens` beside it the larger one |
| `n` | stable | a whole number from 1 to 1000, else 400; the caps hold the cost of that many answers. `best_of` and `extra_body.n` are read the same way |
| `user` | stable | a session id when `X-Session-Id` is absent; never sent upstream |

## Headers

| Item | Label | Notes |
|---|---|---|
| `Authorization` | stable | request: `Bearer <TRIODITIS_API_KEY>` on the OpenAI-style endpoints |
| `X-Trioditis-Key` | stable | request: the router key on the passthrough endpoints, where `Authorization` is Anthropic's; never sent upstream (no `X-Trioditis-*` header is) |
| `X-Trioditis-Client` | stable | request: the calling tool's name for usage per tool (else the `User-Agent`) |
| `X-Session-Id` | stable | request: keeps a conversation on one route (requests with tools and without are kept apart); stored only as a hash |
| `X-Trioditis-Route` | stable | response: the route used (`explicit` for a named model) |
| `X-Trioditis-Model` | stable | response: the model name from the config that answered |
| `X-Trioditis-Upstream-Model` | stable | response: the exact model id the provider was sent |
| `X-Trioditis-Dropped` | stable | response, only when something was left out of the request: what the spending caps can't count |
| `Retry-After` | stable | response: on a `rate_limited` 429, the seconds until a candidate is free again |

## Errors

The OpenAI-style endpoints answer errors as `{"error": {"message": "…", "type": "…"}}`. The `type` and the status are stable; the message is for people.

| Item | Label | Notes |
|---|---|---|
| `router_error` | stable | 400 bad body, 404 unknown route, model or address, 405 wrong method for the address, 413 body too large, 415 wrong content type, 422 sensitive prompt and no local model, 503 no configured model can serve it |
| `auth_error` | stable | 401 missing or wrong key; 403 foreign `Host` or `Origin` when no key is set |
| `rate_limited` | stable | 429, every candidate was rate-limited; with `Retry-After` |
| `budget_exceeded` | stable | 429, a cost cap would be crossed, or `metrics.db` can't be written so spend can't be counted, and no local model can serve it |
| `upstream_error` | stable | 502, every candidate failed; inside a broken stream, an error event with `"code": "stream_broken"` |
| `authentication_error` | stable | passthrough only, in Anthropic's shape `{"type": "error", "error": {…}}`: 407 for a missing or wrong `X-Trioditis-Key` |
| `request_too_large` | stable | passthrough only, in Anthropic's shape: 413 body over `limits.max_body_bytes`, sent or declared in `Content-Length` |
| `invalid_request_error` | stable | passthrough only, in Anthropic's shape: 415 wrong content type |
| `api_error` | stable | passthrough only, in Anthropic's shape: 502 Anthropic can't be reached; inside a plain event stream that breaks halfway, an `error` event in place of the half event it was cut in (a JSON or compressed answer that breaks ends as a cut connection) |

Trioditis's own 407, 413 and 415 answers on the passthrough endpoints carry `x-should-retry: false`.

An error the provider itself returned (a 400, say) is passed through with its own body and status.

## Files

The data folder is `$TRIODITIS_HOME`, default `~/.trioditis`. While a move from an install before 0.9.1 is pending (the old folder still holds one of Trioditis's own files that the new one lacks, for example when a file already in the new folder stopped the move), Trioditis keeps using the old folder: `~/.hlidskjalv`, or `$HLIDSKJALV_HOME` when both variables are set. `trioditis migrate` (or the next `serve` start) moves them. Log files sit where `logging.path` points (default `logs/` under the folder `serve` runs in). On Linux and macOS, `metrics.db` and the log files are readable by your user only (mode 600).

| Item | Label | Notes |
|---|---|---|
| `metrics.db` | stable | written by Trioditis, read by dashboards; schema under "Metrics database" |
| `budget.json` | stable | your cost caps; Trioditis only reads it. Keys: `daily_usd` (default 1), `monthly_usd` (default 15), `providers.<name>.daily_usd` and `.monthly_usd`, `assume_unpriced_usd` (0), `assume_output_tokens` (1024). See [spending-and-limits.md](spending-and-limits.md) |
| `prices.json` | stable | USD per million tokens by model name: `input`, `output`, optional `cache_read`, `cache_write` and `cache_write_1h` (without them cached tokens count at the `input` price), optional `long_context` with `threshold`, `input`, `output` and the same three, optional `fast` with `input`, `output` and the same three for calls in fast mode (since 1.5.0; without it they count at twice the standard price); keys starting with `_` are ignored |
| `decisions.jsonl` | stable | one line per chat request; fields under "Decision log". Rotated at 50 MB to `decisions.jsonl.1` |
| `security.jsonl` | stable | refused requests, next to the decision log: `ts`, `method`, `path`, `client`, `reason`; never keys or bodies. Rotated at 5 MB |
| `trioditis-results.json` | stable | what `results` writes; its `schema` field names the format version |
| `shadow.jsonl` | experimental | the route picker's shadow verdicts on Claude Code sessions, next to the decision log |
| `trioditis-fitted.json` | experimental | written by `refit` |
| `trioditis-notebook.jsonl` | experimental | findings and proposals from `refit` and `eval-routes` |
| `trioditis-adopted.json` | experimental | routing values the reinforcement loop adopted |
| `hardware.json` | experimental | what `/v1/hardware` last found; dashboards such as Lunete read it |
| `accounts.json` | experimental | what `/v1/accounts` last found; dashboards such as Lunete read it |
| `plan-salt` | internal | the install's secret salt for the hashes in the logs, the metrics database and plan usage |
| `migrate.log` | internal | one line per file `trioditis migrate` moved |

## Metrics database

`metrics.db` is SQLite in WAL mode, so `metrics.db-wal` and `metrics.db-shm` sit next to it while it is open; copy all three together, or use SQLite's `.backup`, to back it up while the router runs. In 1.x, tables and columns are only added: none is renamed, dropped or changes meaning. Open it read-only from other programs. With `TRIODITIS_DATABASE_URL` set, the same tables and columns are in that Postgres database (whole numbers as `bigint`, the rest as `double precision` or `text`).

| Item | Label | Notes |
|---|---|---|
| `calls.id` | stable | row id |
| `calls.ts` | stable | when the call was recorded, in Unix seconds |
| `calls.route` | stable | the route used; `explicit` for a named model, `passthrough` for Claude Code calls billed per token |
| `calls.model` | stable | the model name that answered, or `none` |
| `calls.provider` | stable | its provider |
| `calls.status` | stable | the HTTP status returned to the client; 502 in the row of a cloud try whose answer was empty or broke off, though the next model answered (since 1.5.0). Such a try has a row of its own, so `trioditis usage` counts it as one more call, with an error. So has a try that was sent and got no answer (a timeout of Trioditis's own, a lost connection), with its estimate as cost. `102` for a cloud call with no outcome: it is under way, or Trioditis stopped before it ended; its row is written before the request is sent (since 1.5.0) |
| `calls.error` | stable | why no model answered: `rate_limited`, `budget_exceeded`, `upstream_error`, `stream_broken`, `client_left` (status 499; since 1.5.0); or `upstream_rejected`, a model's own error status passed through (since 1.5.0). A cloud model's 200 without an answer has a row of its own beside the request's (since 1.5.0), with `no_answer`, or with `upstream_error` when the answer never arrived whole (the decision log's `failed_attempts` says why) |
| `calls.latency_ms` | stable | the whole request, in milliseconds |
| `calls.fallbacks` | stable | how many candidates failed before the answer |
| `calls.failed_tries` | stable | the models asked in vain before the answer and why, as a JSON list (`[["big", "503"]]`); null when there were none, and in calls from before this column |
| `calls.sensitive` | stable | the privacy detectors that fired, as a JSON list (`[]` for none) |
| `calls.local` | stable | 1 when a local model answered |
| `calls.tokens_in` | stable | prompt tokens as the provider reported them |
| `calls.tokens_out` | stable | answer tokens as the provider reported them |
| `calls.cached_tokens` | stable | prompt tokens read from the provider's cache, if reported |
| `calls.cost` | stable | USD, from `prices.json` (0 for local); Trioditis's estimate where `calls.estimated` is 1 |
| `calls.estimated` | stable | 1 when `cost` is an estimate, not worked out from reported usage (since 1.5.0) |
| `calls.unpriced` | stable | 1 for a cloud call with no price |
| `calls.finish_reason` | stable | as the provider said: `stop`, `length`, `tool_calls` and so on |
| `calls.session_fp` | stable | a salted hash of the session id, never the id |
| `calls.prompt_fp` | stable | a salted hash of the conversation (its text, pictures and files), never the content |
| `calls.client` | stable | the calling tool's name |
| `provider_limits.provider` | experimental | rate-limit headers last seen; dashboards such as Lunete read them |
| `provider_limits.name` | experimental | |
| `provider_limits.lim` | experimental | |
| `provider_limits.remaining` | experimental | |
| `provider_limits.reset_at` | experimental | |
| `provider_limits.seen` | experimental | |
| `plan_usage.id` | experimental | plan usage, filled by `trioditis plan import` |
| `plan_usage.at` | experimental | |
| `plan_usage.service` | experimental | |
| `plan_usage.source` | experimental | |
| `plan_usage.person` | experimental | |
| `plan_usage.agent` | experimental | |
| `plan_usage.task` | experimental | |
| `plan_usage.model` | experimental | |
| `plan_usage.effort` | experimental | |
| `plan_usage.speed` | experimental | |
| `plan_usage.tokens_in` | experimental | |
| `plan_usage.tokens_out` | experimental | |
| `plan_usage.cache_read` | experimental | |
| `plan_usage.cache_write` | experimental | |
| `plan_usage.tokens_measured` | experimental | |
| `plan_usage.thread_fp` | experimental | |
| `plan_usage.thread_tokens` | experimental | |
| `plan_usage.thread_turns` | experimental | |
| `plan_usage.suggested` | experimental | |
| `plan_usage.followed` | experimental | |
| `plan_usage.asked_again` | experimental | |
| `plan_usage.regenerated` | experimental | |
| `plan_usage.vote` | experimental | |
| `plan_meter.at` | experimental | plan meter readings |
| `plan_meter.meter` | experimental | |
| `plan_meter.model` | experimental | |
| `plan_meter.percent` | experimental | |
| `plan_meter.resets_at` | experimental | |
| `plan_files.path_fp` | experimental | files already imported (a hash of the path) |
| `plan_files.size` | experimental | |
| `plan_files.mtime` | experimental | |

## Decision log

`decisions.jsonl` holds one JSON object per chat request. In the file, `$` and the backtick are written as the JSON escapes `\u0024` and `\u0060`, so a JSON reader sees them as before and a shell runs nothing; a search of the raw text for `$` finds none. Fields may be added; the ones below keep their names and meaning. Fields marked "when …" appear only then.

| Item | Label | Notes |
|---|---|---|
| `ts` | stable | local time, `YYYY-MM-DDTHH:MM:SS±HHMM` |
| `route` | stable | the route used (`explicit` for a named model), or null for a request refused before a route was chosen |
| `model` | stable | the model that answered, or null |
| `status` | stable | the HTTP status returned to the client |
| `failed_attempts` | stable | one object per candidate that failed: `model`, plus `status` or `error` (`total_timeout` for a candidate given up or not tried because `limits.total_timeout_s` ran out, `bad_key` for a key that can't be sent, `no_answer` for a 200 with an empty body, a web page or an `error` object (since 1.5.0)), and `usage_missing` when it was charged its estimate (since 1.5.0); both for a 3xx status, with `redirect` (since 1.5.0) |
| `latency_ms` | stable | the whole request |
| `reasons` | stable | why this route and model, as text (the wording may change) |
| `sensitive` | stable | the detectors that fired, or an empty list |
| `prompt_fp` | stable | a salted hash of the conversation (its text, pictures and files), or null when the body couldn't be read |
| `prompt_chars` | stable | its length in characters |
| `session_fp` | stable | a salted hash of the session id, or null |
| `client` | stable | the calling tool's name |
| `local` | stable | whether a local model answered |
| `provider` | stable | the provider of the model that answered (its name under `providers:`), or null; missing in lines written before 1.0.1 |
| `usage` | stable | the provider's usage block, as sent |
| `error` | stable | when no model answered: `rate_limited`, `budget_exceeded`, `upstream_error`, `stream_broken`, `client_left` (status 499: the client closed the connection, so no further model was asked; since 1.5.0); `upstream_rejected` when a model answered with an error status (a 400 for a bad parameter, a 501, …) and it went to the client as sent (since 1.5.0; before, such lines had no `error`); or `refused` when Trioditis refused the request itself (a 400, 404, 413, 422 or 503: no model was asked; the last of `reasons` is the message the client got, and the line is not in `metrics.db`) |
| `finish_reason` | stable | when the provider gave one |
| `usage_missing` | stable | when a priced cloud answer had no usage, or not both its prompt and completion tokens (since 1.5.0), and was charged its estimate, or reported 0 tokens, or a figure sent before its stream was cut short, that was lower than the estimate (since 1.5.0; `usage` keeps what was reported); for a stream that was closed or broke off, the prompt plus the part that was streamed |
| `cancelled` | stable | `true` when the client closed a stream before it ended (a missing usage is then charged for the part that was streamed), or left before any model answered (since 1.5.0) |
| `prompt_truncated` | stable | when the provider reported under half the prompt tokens sent (of at least 1,000): the prompt was probably cut at the model's context window |
| `prompt` | stable | the conversation text, only with `logging.log_prompts: true` |
| `router_route` | stable | with `route_picker:` on, the route the router alone chose |
| `route_picker` | experimental | with `route_picker:` on, what the picker did |
| `effort` | experimental | when a model's effort field was set, dropped or skipped on a routed call: one object per model tried ([details](configuration.md#effort-on-routed-calls)); not in 1.0.3 |
