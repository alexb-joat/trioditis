# Security model

How Trioditis is built to resist misuse, what it deliberately does not cover, and how to run it safely. To report a vulnerability, see [SECURITY.md](../SECURITY.md).

## Threat model

Trioditis sits between your apps and every LLM you use, so it sees all prompts and holds all provider keys. The design assumes:

- **Dependencies can be hijacked** (as LiteLLM's PyPI package was on 2026-03-24). Mitigation: minimal dependency set, exact versions with hashes, install with `--require-hashes`, `pip-audit` on every pull request and push to main, Dependabot version updates held 7 days before proposing (its security updates are not held).
- **The network is hostile.** The server binds `127.0.0.1` by default and refuses to bind anything else unless `TRIODITIS_API_KEY` (≥32 chars) is set. Keys are compared in constant time. No docs/OpenAPI endpoints are exposed; `/health` answers without a key and returns `ok`, whether this build has the Anthropic passthrough (`anthropic_gate`) and, with `effort.claude_code: apply`, two counts (`effort_apply`: sessions pinned, requests rewritten).
- **The browser is on the network too.** Without a key, anyone who can reach `127.0.0.1` is trusted, and a web page open in your browser can reach it: by DNS rebinding (its requests then carry a `Host` that is not ours) by a plain cross-site POST (a foreign `Origin`), or by a GET from an `<img>` or `<script>` tag, which carries no `Origin` but which the browser marks `Sec-Fetch-Site: cross-site`. All three are refused with 403 and logged; `*.localhost` and loopback addresses are the only names the router answers to. POST bodies must be `application/json` (415 otherwise), so a form or `text/plain` request that needs no CORS preflight is refused as well. With a key set, the key is the defence: a page cannot send it, so remote UIs that hold it keep working from any origin.
- **Prompts may contain secrets or personal data.** Built-in and custom detectors force local-only routing; if no local model fits, the request is refused with 422. In a conversation, `serve`'s line, the refusal and the log's `reasons` usually say where the first match is (`email in message 3 of 41 (tool), line 12`; not when the first message alone is over 64 KB, or the match lies across two parts), never what it is: a client sends the whole conversation every turn, so one early match keeps the chat on local models until that message is gone. Such a local-only request takes pictures, sound and files as their own content (`data:`) only: a link is refused with 400, because a local model server may fetch it from the web. Once a detector has fired, no setting sends that request to a cloud model; turning detectors off (`privacy.enabled: false`, or `privacy.builtin_detectors: false` for the built-in ones) is your choice, and then nothing is checked. Embeddings must use a local provider, since embedding a prompt sends it somewhere. The Anthropic passthrough ([claude-code.md](claude-code.md)) is the exception: it relays Claude Code's requests to Anthropic as bytes and runs no detector on them.
- **Clients are not trusted to choose destinations.** Upstream URLs come only from the config file. The passthrough has one destination, `https://api.anthropic.com`; only the environment the router starts in can change it (`TRIODITIS_GATE_UPSTREAM`, https only, no user or password in the URL), never a request and never the `.env` file. A `.env` file sets only the router key, the port, the quiet flag and the key names the config gives that end in `_KEY` or `_TOKEN`, so it cannot move your spending record or caps, open the router to the network, change how programs load or add a proxy. That is what Trioditis itself reads from the file: the shipped Docker Compose file (`env_file: .env`) and the Kubernetes Secret made from it put every name in it into the container's environment, where these limits do not apply. `config.yaml` chooses which environment variables are read as keys (it can name any variable you have set) and which address each one is sent to: start Trioditis only in a folder whose `config.yaml` you trust. Plain `http` is only allowed for local hosts, URLs with embedded credentials are rejected, and HTTP redirects are not followed.
- **Logs leak.** Decision logs and the metrics database contain metadata and a salted SHA-256 prefix of the prompt, never the prompt itself, unless `logging.log_prompts: true`. The session id (`X-Session-Id` or `user`) is stored only as a salted SHA-256 prefix too; the calling tool is stored by name only (`X-Trioditis-Client`, or the first word of `User-Agent`, kept only if it is a short lower-case name). The salt is a random secret made on first use, `plan-salt` in the data folder (owner-only), so the logs alone can't confirm a guessed prompt or session id, and logs from two installs never share a value. Whoever can also read `plan-salt` can still confirm a guess, so treat the logs and the data folder as private. Deleting `plan-salt` makes new fingerprints unrelated to older ones. Logs written before 0.9.3 hold unsalted prefixes, the same on every install; delete those logs if that matters to you. Both files are `0600`, and so is every other file Trioditis keeps in its data folder or `logs/`, including one an older version left looser; the files `trioditis results` writes where you point it (`--out`, `--answers`) get your usual file mode; folders it creates are `0700` (a folder that already exists keeps its mode).
- **Upstream providers are separate trust zones.** Each provider receives only its own key; the client's `Authorization` header and the session id are never forwarded. The passthrough is the one path that forwards the caller's credential: Claude Code's `Authorization` or `x-api-key` goes to Anthropic unchanged, because it is Anthropic's to check. The router key is refused if it arrives as either of those headers, bare or after a word such as `Bearer`.

## Which outbound calls exist

No telemetry, update checks or remote config. Every connection Trioditis opens is in this list.

While `trioditis serve` runs:

- **Requests you send** go to the providers your config names. Cloud calls obey `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` and `NO_PROXY` (or their lower-case forms) if you set them. Calls to `local: true` providers never do: a proxy would otherwise receive the prompts the privacy check kept on this machine.
- **Claude Code's requests through the passthrough** go to `https://api.anthropic.com`, unless you set `TRIODITIS_GATE_UPSTREAM` in the router's environment.
- **The route picker.** With `route_picker:` configured, the router sends the first turn of each `auto` conversation (every turn, for a client that sends no session id and no tools; sensitive prompts too, at most 4,000 characters) to that provider's `/chat/completions`, which must be `local: true`. When that call outlives `timeout_ms`, one `GET /api/ps` to the same provider (beside its `/v1` base URL, a quarter-second limit) asks Ollama whether the model was still loading. With `keep_alive_minutes`, each answered picker call is followed by one `POST /api/generate` to the same provider carrying only the model name and `keep_alive` (no prompt), so the model stays loaded. With `route_picker.shadow_claude_code: true`, each Claude Code session's first turn is also classified by the local picker, and by the local embeddings provider when `embeddings:` is configured (each must be `local: true`).
- **Embeddings.** With `embeddings:` configured, prompts and each route's examples go to that provider's `/embeddings`, which must be `local: true`.
- **What a local model's thinking takes.** With `effort.routed: apply` and a route that has an `effort`, or when a client sends `reasoning_effort` on a routed call: `POST /api/show` with the model's name to the `local: true` provider the call is about to go to (beside its `/v1` base URL, 2-second timeout, no proxy), at most once per model in ten minutes (again after 30 seconds if the server didn't answer). Never to a cloud provider.
- **OpenRouter's model list.** Only with `effort.openrouter_levels: true` and `effort.routed: apply`: `GET /models` on the `base_url` of a provider on `openrouter.ai`, when a routed call to it has a route effort to send, at most once in six hours (after a failure, once in five minutes); calls that arrive during a fetch never start another. No key and no part of any request is sent with it.
- **Where a local model really runs.** `local: true` describes the server, and Ollama can run some of its models on its own servers. Before a local-only prompt (sensitive content, or a `local_only` route), before any chat call to a local provider, whether routed or asked for by name, and before each embeddings or route-picker call, the router asks that provider `GET /api/tags` (a routed call whose model's name already says `cloud` needs no asking). A model listed with `remote_host`, or named `…:cloud` or `…-cloud` on Ollama, gets no local-only prompt; a remote embeddings or picker model gets no prompt at all. If the listing can't be read (an error or a late answer; not a failed connection, or a server that has no such listing), the model gets no local-only, embeddings or picker prompt; other prompts still count it as local, at no cost. Other prompts may still go to a remote model a route lists; it then counts as a cloud model in the cost order, the records and the [spending caps](spending-and-limits.md#spending-caps-and-call-history).
- **Installed models.** Every 10 minutes, and when `/v1/hardware` is asked, `GET /api/tags` to each `local: true` provider. The answer goes to `hardware.json` in the data folder (`~/.trioditis`, or `TRIODITIS_HOME`).
- **Account readouts.** Every 5 minutes, and when `/v1/accounts` is asked and the last reading is more than a minute old, read-only `GET` requests to a cloud provider's own account API, on the host in that provider's `base_url`. This runs only when a cloud provider with a key is one of `openrouter.ai`, `api.anthropic.com` or `api.openai.com`. OpenRouter: `/api/v1/key` with your normal key (or the older `/api/v1/auth/key` when that path answers 404), and `/api/v1/credits` if `admin_key_env` holds a management key. Anthropic: `/v1/organizations/cost_report`, only with an Admin API key in `admin_key_env`. OpenAI: `/v1/organization/costs`, only with an admin key in `admin_key_env`. Without the admin key nothing is sent to those two. The answers go to `accounts.json` in the data folder and never affect routing.
- **Your Postgres database.** Only with `TRIODITIS_DATABASE_URL` set: the call record (the columns of `metrics.db`, never prompt text) goes to that server, encrypted if its address asks for it (`sslmode`). No proxy. The address holds a password, so it is read from the environment only, never from `config.yaml` or a `.env` file (Docker Compose and Kubernetes put their `.env` into that environment), and messages show the host and database, never the password.

Commands:

- `trioditis init`, when it writes a new `config.yaml`, asks `localhost:11434` (Ollama) for `GET /api/tags` and, for up to 13 models, `POST /api/show` with the model's name; when Ollama lists no chat model, it asks `127.0.0.1:1234` (LM Studio) and `127.0.0.1:8080` (llama-server) for `GET /v1/models`; when 1234 lists a model, it also asks it for `GET /api/v1/models` and, failing that, `GET /api/v0/models`. 2-second timeout for each read and 20 seconds for all of it, no proxy, no redirects, no prompt; `--no-detect` asks nothing. A server is not written as local when 11434 does not list each model with a size and a hash, when 1234 answers neither of LM Studio's own listings (LM Studio before 0.3.6 has none), or when 8080 does not name itself llama-server. An empty Ollama list passes, because a new Ollama has none, and when nothing listens on 11434 the example config is written as it is, with Ollama local. This is no proof of who answers: a program that copies those listings or forwards the port passes, and LM Studio's LM Link can serve another machine's model at its address.
- `trioditis check` lists each *local* provider's models with read-only `GET {base_url}/models` (for the model table, and again for the embeddings and picker lines; 2-second timeout, no proxy, no redirects), asks Ollama which context window its loaded models got (`GET /api/ps`), looks up the address of a `local: true` provider whose host isn't loopback, and contacts no cloud provider. It also asks local providers for `GET /api/tags`, to find models they run elsewhere. With `TRIODITIS_DATABASE_URL` set it opens one connection to that database, as do `usage`, `refit`, `plan import` and `explain`. With a route picker configured it also sends that local provider two calls on a made-up message.
- `trioditis hardware` asks local providers for `GET /api/tags`.
- `trioditis eval-routes` sends your labelled prompts to the config's local embeddings provider, and nowhere else.
- `trioditis reinforce run` sends each prompt of your labelled gate set to the config's local embeddings provider and local route picker, and nowhere else.
- `trioditis results` sends the 315 held-out prompts (and, with `--own-labels`, yours) to the local server at `--base-url`, and the embeddings model's input to the one at `--embeddings-url` when you give a second server (it refuses any address not on this machine; no proxy, no redirects), and asks those servers for their version and model list. It does not read your `config.yaml`: it measures with the shipped settings. Like every command it loads `.env` from the current folder, and sends nothing from it. When you answer yes to its question, it asks your browser to open GitHub's results form with the numbers filled in; it sends nothing to GitHub itself, and nothing is public until you press Submit.
- `trioditis oversee` (experimental) runs only when you run it. By default it starts `claude -p --model sonnet` with no tools and no settings, which sends its cases, the logged turns' prompt text cut to 2,000 characters, to Anthropic on your own Claude Code login, where those sessions already sent it. With `--judge ollama:<model>` the cases go to a `local: true` provider's `/chat/completions` instead (no proxy, no redirects) and nothing leaves the machine. `--dry-run` calls nothing ([details](claude-code.md#the-overseer-trioditis-oversee-experimental)).
- `trioditis migrate --to-postgres` copies the call record to your Postgres database, and `explain` may ask local providers for `GET /api/tags`. Every other command reads and writes local files only.

## Controls at a glance

| Risk | Control |
|---|---|
| Malicious/hijacked dependency | 5 direct deps, every package hash-pinned (`--require-hashes`), `pip-audit` in CI, Dependabot with a 7-day cooldown on version updates. One exception: the weekly `newest-deps` job installs the newest releases at least 7 days old without hashes, on purpose, to test what `pipx` users get; it holds no secret, only reads, and never runs on a pull request |
| Router exposed to the network | Binds `127.0.0.1` by default; refuses any other bind without a ≥32-char API key. Without a key it also answers only callers on this computer (by their address, not the `Host` header) and refuses requests a proxy forwarded (`Forwarded`, `X-Forwarded-For`, `X-Real-IP`, `Via`), however the server was started |
| A web page in your browser reaching the router | Without a key, requests with a foreign `Host` (DNS rebinding) or `Origin` (cross-site POST), or marked `Sec-Fetch-Site: cross-site`, get 403 and a line in `logs/security.jsonl`; POST bodies must be `application/json` |
| Key leakage | Keys only in env vars (config loader rejects inline keys); client's router key is never forwarded upstream; a local provider gets a key only if you give it `api_key_env` (a LAN server with a token, say) |
| Sensitive data sent to the cloud by accident | Privacy detectors read every text and number in the request body (messages, tool calls, tool definitions, any other field), since the whole body is forwarded, and force local-only routing or reject. They cannot read images, files or audio, and they don't run on the Anthropic passthrough, which relays Claude Code's requests unread |
| A folder's config or link writing to your files | A log path must end in `.jsonl` after following links; nothing is added to a file that holds other text; a log line holds no `$` or backtick. Such a config can still create a new `.jsonl` file, with its folders, or add to an empty one or an older log, anywhere you can write |
| A cloud vendor passed off as local | `local: true` is refused at the built-in vendors' addresses. At any other address it is your word: check it |
| Open proxy / SSRF | Upstream URLs only from config, and one fixed host for the Anthropic passthrough; plain `http` only for local hosts; redirects not followed |
| Prompt content in logs | Logs hold route, model, latency, detector names and a hash — not prompt text (opt-in only) |
| Abuse / DoS | Body size cap, upstream timeouts, bounded fallbacks and session cache |
| Compromised CI | Workflows are read-only except the release jobs (on a version tag: PyPI publishing through OIDC, release files, the container image pushed to ghcr.io with the job's own token after its smoke test) and CodeQL's findings upload; actions pinned to commit SHAs, no persisted credentials |

## Scope and limits

What Trioditis does not try to do, so you can plan around it:

- Multi-user isolation and per-user rate limits (single shared key today).
- Prompt-injection defence for the *content* of responses: Trioditis routes, it does not inspect model output.
- TLS termination: set `TRIODITIS_API_KEY`, then put a reverse proxy (Caddy, Tailscale) in front before exposing beyond localhost. Without a key the router refuses forwarded requests.
- Detectors are pattern-based and will miss some sensitive data; treat them as a safety net, not a guarantee. They read the text as it looks (NFKC, so no-break spaces and full-width characters count, with zero-width characters dropped), but they miss, for example, a card number right after another 4-digit number written the same way (`1000 4111 1111 1111 1111`, which looks like a list of numbers), a key split across two messages, and key formats not in the list in [configuration.md](configuration.md).

## Check the copy you installed

A gateway sees your prompts and holds your keys, so it is worth a minute to check where the package came from. In March 2026 someone who had taken over a maintainer's PyPI account uploaded two LiteLLM versions that its GitHub repository had no release for; one of them ran its payload from a `.pth` file each time Python started ([the project's report](https://github.com/BerriAI/litellm/issues/24518)). In October 2026 a third version was, according to [the report of it](https://github.com/BerriAI/litellm/issues/47826), built from a repository with a lookalike name, so compare the name letter by letter.

Trioditis is uploaded to PyPI by its release workflow, with no stored upload token, and PyPI keeps a signed record of the repository and workflow each file came from. Two ways to read it; put your own version (`trioditis --version`) in place of 1.4.0.

**Without installing anything**, ask PyPI:

```bash
curl -s https://pypi.org/integrity/trioditis/1.4.0/trioditis-1.4.0-py3-none-any.whl/provenance \
  | python3 -c "import json, sys; print(json.dumps(json.load(sys.stdin)['attestation_bundles'][0]['publisher']))"
```

```text
{"environment": "pypi", "kind": "GitHub", "repository": "alexb-joat/trioditis", "workflow": "release.yml"}
```

**With the signature checked**, by the tool [PyPI's own page](https://docs.pypi.org/attestations/consuming-attestations/) names (it is a separate package, so it goes in its own environment):

```bash
pipx run pypi-attestations verify pypi --repository https://github.com/alexb-joat/trioditis \
  pypi:trioditis-1.4.0-py3-none-any.whl
```

```text
OK: trioditis-1.4.0-py3-none-any.whl
```

Given a path instead of `pypi:…`, it checks a wheel you downloaded. A changed file fails with `subject does not match distribution digest`, and a file another repository published fails with that repository's name.

This covers the files on PyPI, not the container image. What it proves: the file was built by this repository's release workflow and has not changed since. What it doesn't: that the code is good, that nobody took over the GitHub account, or anything about the dependencies, of which `pipx` installs the newest versions. For those, install from a clone with `--require-hashes` ([README](../README.md#quick-start)). The wheel holds no `.pth` file and no compiled code: 41 Python files in 1.4.0, plus templates and licences, which `unzip -l` lists.

## Operating checklist

- Generate the API key with `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
- Keep `.env` and `config.yaml` out of Git (already in `.gitignore`).
- Protect `.env`: `chmod 600 .env` on Linux/macOS (Trioditis warns if others can read it); on Windows keep the repo inside your user profile, whose permissions already exclude other users.
- The Dockerfile pins its base image to a digest (Dependabot proposes new ones); keep it pinned if you change it.
- Enable GitHub secret scanning and push protection on the repository.
- Rotate any provider key that was ever pasted into a chat, screenshot or log.
