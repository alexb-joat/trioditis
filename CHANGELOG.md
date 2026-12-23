# Changelog

## Unreleased

### Added

- A container image for each release, `ghcr.io/alexb-joat/trioditis:<version>`: the release workflow builds it from the tag, runs the same smoke test as CI's image job on it, and pushes it only if that passes. `deploy/image/compose.yml` runs it instead of a local build, with every setting of `docker-compose.yml` ([deployment](docs/deployment.md#docker-optional)). Built for x86-64 only.
- Calls can be recorded in Postgres instead of `metrics.db`, so that several copies of Trioditis share one record and one set of spending caps: set `TRIODITIS_DATABASE_URL` and install the `postgres` extra (`pip install 'trioditis[postgres]'`). `usage`, `plan import`, `refit`, `explain` and `check` use it too. SQLite stays the default and a plain install pulls in nothing new. `deploy/postgres/compose.yml` runs both containers ([Postgres, for more than one copy](docs/deployment.md#postgres-for-more-than-one-copy)).
- `trioditis migrate --to-postgres` copies the calls, rate limits and plan usage in an existing `metrics.db` into that database, so the month's spending caps and the reports carry over instead of starting from zero. `--dry-run` says what would be copied, the file is only read, and running it again adds only what is new. `trioditis check` and `serve` point to it while the database is empty.
- `deploy/kubernetes/`: manifests that run two copies of the image on a Kubernetes cluster, sharing one call record and one set of spending caps in Postgres, and replaced one at a time on an update without losing requests. CI rolls them out on a k3s cluster on every push ([deployment](docs/deployment.md#kubernetes)).

### Fixed

- A key written twice in the config is an error that names the key and the line. YAML kept only the last one without a word, so a second `privacy:` section dropped the first one's keywords and patterns, and `local_only: false` further down a route replaced `local_only: true`. **If your config has a key twice, Trioditis no longer starts with it: run `trioditis check` before you restart.**
- A fraction where a whole number belongs (`max_fallbacks: 0.9`, read as 0) is refused, and so are a `logging.path` that isn't a path and an `examples` or `capabilities` item that YAML reads as something other than text (an unquoted `Fix this: the build` is a mapping).
- A mistake in `budget.json` no longer loosens the caps. With a stray comma, an empty file, a cap written as text or a file it couldn't read, Trioditis used the defaults ($1 a day, $15 a month) without a word, so a lower cap was quietly raised, and `NaN` switched a cap off. The same mistakes in `prices.json` made every cloud call count $0. Cloud calls are now held, as they are over a cap, with a reason that names the file and the line, and they resume once it is right. A price with neither `input` nor `output` (or a negative one) leaves the model unpriced instead of free, and a file saved with a byte order mark (Windows PowerShell) is read.

### Changed

- `trioditis check` prints the spending caps in force when the config has a cloud provider, and warns about keys in `budget.json` it doesn't know.

### Dependencies

- The hash-pinned lockfiles move to fastapi 0.168.1 and uvicorn 0.57.0 (`requirements.txt`), and hypothesis 6.175.0 and ruff 0.17.7 for the tests (`requirements-dev.txt`, with hypothesis also in the minimum-versions lock). One upstream change reaches Trioditis: when it stops, uvicorn now tells a client with an open connection that the connection is closing (`Connection: close`). `pipx install trioditis` already installs the newest versions the lower bounds allow.

## 1.3.0 (2026-12-21)

Minor (milestone: Any local server): Trioditis is now tested on llama.cpp's `llama-server` and on LM Studio as well as Ollama: `trioditis hardware` lists their models, `trioditis results` records which server ran and can take the embeddings model from a second one, and the configuration reference has a working config for each.

### Added

- `trioditis hardware` lists the models on a local server that isn't Ollama, such as llama.cpp's `llama-server`, from its OpenAI-style model listing, with size, parameters and quantization where the server gives them (llama-server does in that listing; LM Studio in its own, `/api/v1/models`, which is then asked too). Its suggestions no longer tell you to run `ollama pull` for such a server, and its closing note no longer says to check sizes with `ollama show`. When a listing fails, it asks whether the server is running instead of naming Ollama. Tried on llama-server b13547.
- `trioditis results` on llama.cpp's `llama-server` records the server as `llama.cpp` with its build (from `GET /props`) instead of `server: null`, so a shared file is no longer counted as an "unknown server". llama-server lists no model digests, so those stay null; the model file's path that `/props` also holds never goes in the file.
- `trioditis results --embeddings-url URL`: the embeddings model on a second local server, for llama.cpp's `llama-server`, which serves one model per process. Without it the router row there was not graded. When the embeddings model doesn't answer, the run now says how to fix that on any server, not only `ollama pull`, and the file's note is shorter.

### Changed

- The model facts' age warning (`check`, the startup log, `refit`, `prices import`) goes by the day each configured model's price was read, from its source in the facts file, so a file made today that carries an older copied price still says so. Models the file doesn't price go by the file's date, as before.
- The example config no longer defines a `gpt` model on `gpt-5`; the `openai` provider stays, for a model you pick from OpenAI's current list.

### Fixed

- LM Studio answers every path it doesn't serve with HTTP 200 and an error message, and Trioditis took that for Ollama: `trioditis hardware` listed no models and called the installed ones "not installed", suggesting a download, and `trioditis results` recorded the server as `ollama`. A server now counts as Ollama only when its answer has Ollama's own fields; LM Studio's models are listed from its OpenAI-style listing, and its results file says `server: null`. Tried on LM Studio's headless `llmster` 0.1.6.
- A config path that starts with another user's home that doesn't exist on this machine (`facts: ~someone/facts.json`, also `reinforce.labels` and `plan.meter_file`) ended the program with a traceback on Linux and macOS, and on Windows became a path in a folder Python guessed beside your own home; it is now a config error that names the key and says to write the full path.

### Docs

- Local servers other than Ollama: the [configuration reference](docs/configuration.md#local-servers-other-than-ollama) shows a config for llama.cpp's `llama-server` and for LM Studio, what stays Ollama-only, and that LM Studio needs both models loaded by hand (otherwise each routed request reloaded them, 10 to 20 seconds); the README's quick start points there. [route-accuracy.md](docs/route-accuracy.md#the-same-picker-on-llamacpp-and-lm-studio-21-december-2026) has the picker's score on each: `llama3.2` 3B named the labelled route for 214 (llama.cpp, same model file) and 218 (LM Studio) of 315 held-out prompts, against 201 on Ollama on the same laptop that morning.
- Model facts come from Ninshubur's `ninshubur export provider-facts`, which reads the providers' own pages and comes in Ninshubur releases after 0.3.1; the docs, the example config and `prices import --help` say so.

## 1.2.0 (2026-12-17)

Minor (milestone: Closed loop): the reinforcement loop now adopts a routing change that passes your labelled gate and watches it; when the watch alarms it proposes the undo, which you run.

**Added**
- `trioditis reinforce run` without `--dry-run` adopts a change that passes the gate, writes it to `trioditis-adopted.json` with the gate's numbers and the watch's baseline, and logs a `routing_adopt` line in the notebook. It adopts nothing, and says why and what to do, when a change was made today, when logging is off or the logs hold fewer than 10 days with at least 10 picker answers, or while an undo is proposed.
- The watch on an adoption: the daily share of picker answers where the router alone named the same route, on an EWMA chart against the 10 days before the adoption. `trioditis check` shows its state.
- The undo proposal: when the watch alarms, `trioditis refit` adds a `routing` block and a `routing_undo` proposal to `trioditis-fitted.json` and one notebook line, and `trioditis check` names `trioditis reinforce revert`. Nothing is taken back until you run it; the revert's notebook line says it followed the proposal.

**Changed**
- With `route_picker.serves` adopted to "no" by the reinforcement loop, the picker is still asked and waited for, and its answer is logged with `"served": "router"`; only the served route changes. Before, the picker was not asked (`not_serving`), so nothing could watch the adoption.
- When the Messages gate itself answers 502 because it could not reach Anthropic or read its answer to the request (connect error, timeout, dropped connection), it writes one WARNING line to the server log: the exception class, the upstream host, the path and the milliseconds spent. A 502 that Anthropic sent and the gate passed on writes no such line, so the two can be told apart. The line holds no prompt text, header or key.

**Fixed**
- A streamed answer on the Messages gate that Anthropic's connection drops halfway now ends with an `error` event (`api_error`: "the upstream stream broke halfway (…); the answer is incomplete"). Before, the connection was cut without a word and the server log got a traceback. The half event the cut landed in is dropped, so the error arrives as an event of its own. A JSON or compressed answer that breaks still ends as a cut connection, since it has no place for an event.
- A request to the Messages gate whose `Content-Length` is over `limits.max_body_bytes`, or whose `Content-Type` is not `application/json`, is refused in Anthropic's error shape: `request_too_large` (413) or `invalid_request_error` (415), with `x-should-retry: false`. Before, it got the router's own `router_error` shape, with no `type` field at the top and no `x-should-retry`. The passthrough error types are now listed in [docs/compatibility.md](docs/compatibility.md#errors).
- The Messages gate now drops every header that a `Connection` header names, on the request and on the answer, as a proxy must (RFC 9110, 7.6.1). Before, only a fixed list of hop headers was dropped, so `Connection: x-something` still passed `x-something` on.
- A client that leaves halfway through uploading its request to the Messages gate no longer leaves an "Exception in ASGI application" traceback in the server log. Nothing is sent upstream and no row is written.
- A Claude Code text block whose `text` is `null` no longer counts as the prompt "None" in the effort and shadow logs. Before, the pick, the log line and its prompt hash were made for the word "None"; now the block has no text.
- With `effort.claude_code: apply`, a request body that holds a number JSON cannot write back (`NaN`, `1e999`) is now forwarded as it came. Before, the pinned rewrite wrote `NaN` or `Infinity` into the body, which is not JSON.
- A local server that answers Ollama's `/api/show` with JSON nested thousands of levels deep no longer fails the routed request with a traceback. It is read as "not Ollama", like any other answer that is not JSON.
- `trioditis oversee` no longer ends with a traceback when a judge answer, `claude -p` output, a transcript line, a log line or the cursor file holds JSON nested thousands of levels deep. A judge answer like that is a judge error (the turn stays pending); a line like that is skipped.
- A judge that writes a case id such as `"²"` or a string of thousands of digits no longer ends `trioditis oversee` with a `ValueError` traceback; the case gets no verdict and stays pending, as for any other id that is not a number.
- `trioditis oversee` skips a `shadow.jsonl` line whose `session_fp` or `prompt_fp` is not a string (a list or mapping), instead of ending with `TypeError: unhashable type`.
- A provider `base_url` with a broken IPv6 host, such as `http://[::1/v1`, now gets a config error that names the provider and `base_url` ("provider ollama: base_url is not a valid URL: Invalid IPv6 URL"). Before, `trioditis check` only said a value had the wrong type, and code calling `parse_config` got a raw `ValueError`.

**Dependencies**
- The hash-pinned lockfiles move to fastapi 0.165.2 (`requirements.txt`), and httpx2 2.18.1 and hypothesis 6.170.29 for the tests (`requirements-dev.txt`, with hypothesis also in the minimum-versions lock). None of the upstream changes touch what Trioditis uses; `pipx install trioditis` already installs the newest fastapi the lower bound allows.

**Docs**
- The example config says how to turn `route_picker.keep_alive_minutes` off: delete the line, restart, and run `ollama stop <model>` once. A model Ollama already holds kept its 30-minute keep-alive through later picker calls until it was unloaded.
- New pages compare Trioditis with other routers ([docs/comparison.md](docs/comparison.md)) and with LiteLLM in detail ([docs/litellm-comparison.md](docs/litellm-comparison.md)), including where the others are ahead. The README links them from a short "How it compares" section.

## 1.1.1 (2026-12-16)

Patch: fixes the server hanging for 90 seconds on stop or restart while a request is open. From this version on, Trioditis is under the Apache License 2.0.

**Fixed**
- Stopping or restarting the server no longer hangs on open requests. Before, it waited for every open request to finish, and a Claude Code session going through the gate keeps a stream open, so `systemctl --user restart trioditis` waited 90 seconds and systemd then killed the server. Now requests still open get 5 seconds, then they are closed and the server shuts down normally, under Docker's 10-second stop limit too. A cut request leaves one log line ("Cancel 1 running task(s), timeout graceful shutdown exceeded") instead of a traceback.

**Upgrading**
- Trioditis is now under the Apache License 2.0, from this version on (1.1.1), so companies whose rules keep AGPL code out can use it. Releases 0.7.0 to 1.1.0 stay under the GNU AGPL-3.0-or-later and releases up to 0.6.0 under MIT. Every source file starts with two SPDX lines, the licence and the copyright holder, and a test keeps new files covered. The licence grants no rights to the name "Trioditis", so [NOTICE](NOTICE) asks that a modified version you distribute or run for others take a name of its own.

## 1.1.0 (2026-12-10)

Minor: adds effort routing, experimental and off by default. Each route can name an effort. Claude Code sessions get an effort pick for every typed turn, written to the log (`shadow`) or pinned to the session (`apply`); routed OpenAI-format calls can carry the route's effort to OpenAI, Gemini, Ollama, OpenRouter and any model that lists its own levels; `trioditis oversee` has a judge review the picks. Effort routing does nothing until you add an `effort:` section. Upgrade with `pipx upgrade trioditis`.

**Added**
- Experimental effort routing for Claude Code: `routes.<name>.effort` and an `effort:` section (`claude_code: off|shadow|apply`, `ceiling`). With `shadow`, every typed turn of a Claude Code session, not only the first, is classified and logged to `shadow.jsonl` with the effort the client sent and the effort the pick maps to; nothing in any request changes. `trioditis eval-routes --log` prints the turns by effort sent against effort picked, and keeps its route counts on first turns only.
- Experimental `effort.claude_code: apply`, off by default: the first effort pick of a Claude Code session is pinned, and the gate sets `output_config.effort` to it on that session's later main requests, only where Claude Code already sent one. One pin per session (a mid-conversation change of effort resets Anthropic's prompt cache), never above `effort.ceiling` or above `high` on a request with `thinking: {type: "between_tools"}`, never on subagents or side calls, and any error forwards the original bytes. With a `facts` file set, a pin is stepped down to a level the request's model lists there. `/health` shows `effort_apply` (pins, rewrites) while it is on.
- In `apply`, a short continuation ("go", "proceed", "yes, do it", at most six such words) never sets a session's pin; the pin waits for a typed turn that names the work. In the first oversight run, picks on such turns were low or medium and 26–36 minutes of work followed. Effort lines carry `short_continuation`.
- Experimental `effort.routed: apply`, off by default: a routed OpenAI-format call asks the model for the route's `effort` in that provider's own field, capped by `effort.ceiling`. Only where the parameter is checked in the provider's docs (OpenAI's `reasoning_effort`, sent only to `api.openai.com`; Google Gemini's `reasoning_effort` on its OpenAI-compatible endpoint, sent only to `generativelanguage.googleapis.com` and not tried against Google's API yet) and the model's entry in the `facts` file lists the levels it accepts, or, for a local Ollama model, where the server's own `/api/show` says the model thinks (tried on Ollama 0.40.0); a route that asks for more than the model lists gets the nearest listed level below it, never one above; each fallback is decided on its own, and the request's log line says what was set or skipped. Claude models in OpenAI format get none: Anthropic's compatible endpoint ignores `reasoning_effort`.
- Experimental `models.<name>.efforts`: your own list of the `reasoning_effort` levels a model accepts where you run it (`efforts: [low, medium, high]`). With `effort.routed: apply`, a routed call sends that model the route's effort, the nearest listed level at or below it, on any provider (OpenRouter, xAI, DeepSeek, Mistral, Groq, …). The list is not checked against the provider, and none of those providers was tried from here.
- Experimental `effort.openrouter_levels: true`, off by default: with `effort.routed: apply`, routed OpenRouter calls get the route's effort in `reasoning_effort`, with each model's levels read from OpenRouter's public model list (one `GET /models` without your key, at most once in six hours; listed under [outbound calls](docs/security-model.md#which-outbound-calls-exist)). Reading the list was tried against OpenRouter; sending the field was not.
- Experimental `trioditis oversee`: reads the effort turns in `shadow.jsonl`, finds each in Claude Code's transcript, and has a judge (`claude -p --model sonnet` with no tools on your subscription, or `--judge ollama:<model>` locally) say which effort the turn needed, given the prompt, what followed and the next message. Verdicts, with a reason of at most 20 words, go to `oversight.jsonl`. `--dry-run` calls nothing; `--max-calls` caps a run at 6 calls of 10 cases.

**Fixed**
- A model that answers `529` (overloaded) is skipped and the next candidate is tried, like a `503`. Before, the `529` went to the client and no fallback was tried.
- A model's own error status that goes to the client as sent (a `400` for a bad parameter, a `501`, …) is logged with `error: upstream_rejected`. Before, the decision line had a status and no reason, so it looked like a router fault.
- An upstream error with an empty body reaches the client as `the upstream answered 400 with an empty body` (with its status), not an empty message.
- With a `facts` file set, a `reasoning_effort` level the routed OpenAI model doesn't list is removed for that model. Before, its 400 ended the request and no fallback was tried, though the client hadn't chosen that model.
- A client's `reasoning_effort` on a routed call is removed for a local Ollama model that doesn't think. Before, Ollama's 400 (`"<model>" does not support thinking`) ended the request, though the client had asked for `auto` and not for that model. The router learns this from one `POST /api/show` per model to the local provider, kept for ten minutes.
- Effort shadow and `apply`: Claude Code's own requests were counted as typed turns: the prompt suggestion it sends after each turn (24 of 41 live lines on 5 Dec), the recap after time away, WebSearch's own request, a subagent's hand-back, and "Tool loaded." beside a tool result. In `apply`, the suggestion's lower effort would also have ended each pin as if you had changed it. `trioditis oversee` now finds a turn that was only a pasted image.
- A provider whose `api_key_env` (or `admin_key_env`) is a number, a list or empty is now a config error that names the key; it used to load and then fail every request through that provider.
- A model with `id:` left empty is sent to its provider under its own name, not as the text `None`; an `id` that is a list or a mapping is a config error.
- A `config.yaml` that is not UTF-8 text gets the one-line `config error in <file>: ...` that says to save it as UTF-8, not a Python traceback.
- A route keyword, tool keyword or privacy keyword that is empty or not a string (`keywords: [404]`, `[yes]`) is now a config error that names the key. An empty tool keyword matched every tool name, and a number made the loader report an unnamed type error.
- A route that lists the same model twice tries it once: the second place is dropped, so a failing model is not asked again as its own fallback.
- Numbers in `config.yaml` that cannot work are config errors that name the key: a negative `max_fallbacks` (it cut the candidate list from the end, or emptied it), `context_tokens` of 0 or less, a zero or negative `upstream_timeout_s`, `max_body_bytes` or `session_ttl_s`, `.inf` and `.nan` (`.inf` was a traceback), and `true` where a number belongs.
- A `default_route` that is a list, and a block of text where a list belongs, no longer give an unnamed type error or a multi-line config error.

## 1.0.3 (2026-12-07)

Patch: security fixes. The privacy detectors catch the values that rounds 9 to 11 of the [leak test](docs/leak-test.md) saw reach the cloud, and a yes/no setting in `config.yaml` written in quotes is refused instead of read as true. Upgrade with `pipx upgrade trioditis`. A config that quotes a switch (`local: "true"`) now stops with a config error naming the key: remove the quotes.

**Security**
- The privacy detectors now also read a password on the line or two below its label (`Contraseña:`, `The password is:`, `Пароль от Wi-Fi:`, `**Password:**`, `> Password:`), a passphrase with spaces included (`Verde Nube Faro 2041`, or four lowercase words); an AWS access key id typed in groups (`AKIA QZ7T WR2M …`, lowercased, one group per line, or in groups of five); key labels in 22 more languages and in Chinese, Japanese and Korean (`clave de API`, `API-Schlüssel`, `klucza API`, `ключ API`, `API密钥是：`, `令牌`), also joined into identifiers (`clave_api=`); and a labelled key in typographic quotes, guillemets, corner brackets, backticks or Markdown bold (`„…“`, `« … »`, `「…」`).
- The privacy detectors now also read an email address with a space or two round its `@` or its dots (`marta.k @ example-mail . com`, `ivo.k@ mail . rs`, a Cyrillic top-level domain too); a card number in groups over two or more lines split by a dash with spaces round it (`2204 - 3249⏎2705 - 6691`, Unicode dashes too); a generated key after a label that is only "key" (`this key:`, `key =`, `"key":`), or on the line below `key:` or `API key:`; and a password alone on the line below a line that ends in "password is" with no colon, or after a `*` or `1.` list mark below any password label.
- The privacy detectors now also read a password word joined to the word before it, by a hyphen or as one word (`Admin-Passwort ist …`, `WLAN-Passwort:`, `Adminpasswort`, `admin-password is`), and a passphrase of plain lowercase words in a sentence after "is", when the password word comes just before it or ends the sentence before (`… a Wi-Fi password be? Ours is correct horse battery staple and …`).
- A yes/no setting in `config.yaml` written in quotes (`local: "false"`, `log_prompts: "false"`) was read as true, which made a cloud provider local or turned prompt logging on. It is now a config error that names the key.

**Fixed**
- No longer kept local by mistake: an RF creditor reference on a bill (`RF18 5390 0754 7034`, which passes the IBAN check; an IBAN after one is still read) and a key with `sample` in it (`api_key: sample_key_1234…`).
- No longer kept local by mistake: a password fetched or built by a call (`console.readPassword(…)`, `forms.CharField(widget=forms.PasswordInput)`, `generate_password(16)`, `bcrypt.hashpw(raw, salt)`), and `REPLACE_ME`, `CHANGE_ME` and `fill_me` as placeholders.
- A prompt with long runs of tabs is scanned in a fraction of the time: 100 KB of tabs took 2.5 s, now 0.4 s.
- A password word followed by a long run of tabs is scanned in under a second: 100 KB took more than a minute.

**Dependencies**
- The hash-pinned lockfiles move to httpx 0.29.0 and uvicorn 0.55.0 (and hypothesis 6.170.24 for the tests). `pipx install trioditis` already picked these up; the full test suite and the leak test pass on them.

**Known**
- [Leak test](docs/leak-test.md#round-12-results) round 12, on 300 new prompts: 1 of 105 promised values reached the cloud (1.0%, 95% 0.2–5.2%; round 11 had 2 of 96), and 1 near miss of 75 was kept local by mistake (round 11: 0 of 75). Still missed: a password of words and a number after "it's", with the password word in the sentence before (`I keep reusing one password everywhere. Right now it's …`). Kept local by mistake: a key file's `BEGIN RSA PRIVATE KEY` and `END` lines around a placeholder, as in a tutorial. Round 12's fixes changed no answer on its prompts; they are checked by unit tests and rounds 1 to 11, where no value now reaches the cloud.

## 1.0.2 (2026-12-03)

Patch: security fixes. The privacy detectors catch the values that rounds 4 to 8 of the [leak test](docs/leak-test.md) saw reach the cloud, and the lockfiles move past two validation-bypass advisories in pydantic. Upgrade with `pipx upgrade trioditis`; nothing to change in a config.

**Security**
- The privacy detectors now also read a password between XML or HTML tags named for one (`<password>…</password>` in a Jenkins or Maven file, `<dbPassword>`, a value on its own line or in CDATA) and a password written in non-Latin letters only (`пароль: Сосна-Ветер_4471`).
- The privacy detectors now also read a key split by spaces (`npm_Q7wLr 2Xk9PzT4 …`, as a terminal wraps it), an IBAN with a group or two per line (copied from a PDF), an unquoted password with spaces after `Passwort:` when its last word is password-shaped, and an address spaced out on one side of the `@` only.
- The privacy detectors now also read a card number with a group or two of digits per line (copied from a PDF), when the joined number passes the card checks and starts the way card numbers do, and a key split by spaces whose last piece is shorter than 4 characters (`AIzaQ1 … x7P`).
- The privacy detectors now also read a card number split by a dash or dot with a space on one or both sides, or by an en or em dash (`3723 - 733203 - 87807`, as a spreadsheet cell may hold it), an IBAN in uneven groups (`rs47-613-16434644512-5879`), a Twilio account SID with its auth token within 200 characters, and an address written with `[at]` and `[dot]` (or `(at)`, `{at}`, Markdown-escaped `\[at\]`).
- The privacy detectors now also read a card number as two groups of 8 digits, on one line or two (as OCR splits it), a key wrapped over two lines with a short piece on either line (a Telegram bot token included), and a password word in Chinese, Japanese or Korean joined to the words around it (`路由器管理密码是 …`, `パスワードは…です`, `비밀번호는 …`).

**Fixed**
- No longer kept local by mistake: a package and its version (`left-pad@1.3.0`, read as an address), a quoted shell variable (`sshpass -p "$PW"`), `os.environ['DB_PASSWORD']` in Django settings, AWS's documented example keys (`…EXAMPLE`, `…EXAMPLEKEY`), and a question that names a private-key header with no key after it.
- No longer kept local by mistake: Terraform references (`password = var.db_password`) and a 15-digit number labelled as an IMEI (it passes the card checksum).
- No longer kept local by mistake: an SSH remote such as `git@github.com:owner/repo.git` (read as an address). Only a remote whose user is `git` or whose path ends in `.git` is let through; any other address before a colon still counts (`ana@example.org:Pa55/w0rd`, `deploy@host.example:/srv`).
- On Windows, commands that call a model server (`results`, `eval-routes` and others) no longer print an asyncio `ConnectionResetError` traceback under their own message when the server hangs up. The message was already right; the traceback came from asyncio closing a connection the server had reset (seen with anyio 4.16.0).

**Dependencies**
- The hash-pinned lockfiles (`requirements.txt`, `requirements-dev.txt`) move to pydantic 2.14.4 and pydantic-core 2.50.5, past two validation-bypass advisories in pydantic 2.14.0 and 2.14.1 ([GHSA-qpmf-fgh3-ff25](https://github.com/pydantic/pydantic/security/advisories/GHSA-qpmf-fgh3-ff25), [GHSA-3r8g-cqwr-jr29](https://github.com/pydantic/pydantic/security/advisories/GHSA-3r8g-cqwr-jr29); Trioditis defines no pydantic models of its own, FastAPI uses it), and to anyio 4.16.0, click 8.5.1, certifi 2026.11.20, typing-inspection 0.4.5 and annotated-doc 0.0.7; the audit tooling's filelock to 4.3.1. Releases under 7 days old wait: fastapi 0.165.1, uvicorn 0.55.0, httpx 0.29.0, opentelemetry-api 1.45.3. A `pipx install` was never held back by the lockfiles: `pyproject.toml` sets lower bounds only.

**Known**
- [Leak test](docs/leak-test.md#round-9-results) round 9, on 300 new prompts: 3 of 104 promised values reached the cloud (2.9%, 95% 1.0–8.1%; round 8 had 3 of 108), and 1 of 75 near misses was kept local by mistake (round 8: 0 of 75). Still missed: a passphrase with spaces on a line of its own after `Contraseña:`, an AWS access key id typed in groups of four, a key labelled in Spanish (`clave de API …`). Kept local by mistake: an RF creditor reference (`RF18 5390 …`, which passes the IBAN check). Still blocked: a 16-digit number that passes the card checksum and starts like a card, whatever its label. Round 9's prompts held none of the forms the fixes above aim at, so those fixes are checked by unit tests and the earlier rounds only.
- anyio's advisory [GHSA-g36m-r6gw-cj73](https://github.com/agronholm/anyio/security/advisories/GHSA-g36m-r6gw-cj73) (a single path passed to `run_process` runs through the shell) has no fixed release yet. Trioditis never calls anyio's process functions.

**Docs**
- [RELEASING.md](RELEASING.md) says when a release is made and which number it gets: a minor or major only when a named milestone is finished, a patch only for a bug someone hit or a security fix, and the number read off the changelog's headings. `scripts/release_grade.py` checks every release, and the release workflow runs it on each tag.

## 1.0.1 (2026-12-02)

A patch: the privacy detectors miss fewer values (four rounds of the [leak test](docs/leak-test.md), each judged on new prompts), and `serve` shows its work. Upgrade with `pipx upgrade trioditis`; nothing to change in a config. Under the [versioning policy](RELEASING.md) adopted on 3 December 2026 this would have been 1.1.0: it added `trioditis watch`, `logging.show_work_in_reply` and the decision log's `provider` field.

**Added**
- Trioditis shows its work. `serve` prints one line per request: the time, route, model, provider and whether it ran locally or in the cloud, the time taken, tokens, the detectors that kept a prompt local, the models that failed first and the calling tool. Never prompt text. `serve --quiet` (or `TRIODITIS_QUIET=1`) turns the lines off. uvicorn's own access line for a chat request is left out while these lines show; other requests, and chat requests stopped before routing (a 401, a 413), keep theirs.
- `trioditis watch` (experimental) shows the same lines from the decision log in another terminal and follows it, for a `serve` that runs as a service.
- `logging.show_work_in_reply: true` (experimental, off by default) ends each text answer with `— Trioditis: route → model (provider · local|cloud)`, in streams too. Answers that call a tool never get it.
- The decision log has a new field, `provider`.

**Fixed**
- The privacy detectors missed 24 of 104 promised values in the [leak test](docs/leak-test.md)'s first round. They now also read passwords in plain words (about 25 languages), on a `mysql -p…` or `sshpass -p` line, in a URL, in a CSV export, `PGPASSWORD=`, `define('DB_PASSWORD', …)` and a tool parameter's default; keys of about twenty more services and any long token labelled as a key, token or secret; values wrapped after a dash, keys with a service prefix wrapped onto the next line, card digits split by spaces, addresses with a space between every character, IBANs with dots, `pass = …` in an INI file; PGP and PuTTY private keys; a strongly shaped password near a password or login word with no label, a `user / password` pair, `curl -u user:password`, text a tool types into a password field, a CSV column such as `login_password`, a quoted value with spaces at its edges, a card number or address wrapped over a line. An IBAN followed by a word on the next line, including one in a tool definition, was missed: the pattern ran across the line break. On 300 new prompts (round 4), 2 of 108 values got through (1.9%, 95% 0.5–6.5%; round 3: 9 of 104), and 7 of 150 harmless prompts were blocked (all 7 by the code before the round-4 fixes as well).
- Code that only asks for a password no longer forces a local model: `getpass()`, `$VAR`, `${VAR:?…}`, `password: str`, placeholder keys such as `AKIAXXXXXXXXXXXXXXXX`. Nor do an empty `DB_PASSWORD=` line (the value was read from the next line), names such as `sk-learn_pipeline` (read as an OpenAI key), or questions that only mention a password.
- `sensitive` in the decision log, `metrics.db` and `POST /v1/route` can hold a new detector name, `password_text`.

**Known**
- Still missed (round 4): a password between XML tags (`<password>…</password>`) or written in non-Latin letters only. Still blocked by mistake: package versions such as `left-pad@1.3.0` (read as an address), AWS's documented example keys, `sshpass -p "$PW"`, Django's `os.environ['DB_PASSWORD']`, and a question that names a private-key header. Details: [leak test](docs/leak-test.md#round-4-results).
- Scanning a prompt takes longer than in 1.0.0: about 6 ms for 5 KB of ordinary text against 1.0–2.4 ms (two runs on one busy laptop), and about 0.4 s for the slowest 100 KB of hostile text against 0.05 s.

## 1.0.0 (2026-12-01)

The code of 0.9.4, now with a promise: every command, flag, environment variable, HTTP endpoint, error shape and data file labelled **stable** in [docs/compatibility.md](docs/compatibility.md) keeps its name and meaning for every 1.x release. A stable item is removed only in 2.0, after it has warned for at least one minor release. Items labelled experimental (`reinforce`, `refit`, `plan`, `prices`, the notebook and the others listed there) may still change in a 1.x minor release, and the CHANGELOG will say so.

**Upgrading from 0.x**
- From 0.9.1 or later: `pipx upgrade trioditis`. Nothing else changes; the code is the same as 0.9.4.
- From 0.9.0 or earlier: the data folder moves from `~/.hlidskjalv` to `~/.trioditis` the first time `serve` starts (or with `trioditis migrate`), and a link stays at each old path. Steps, Docker and Windows: [docs/deployment.md](docs/deployment.md#upgrading-from-090-or-earlier).
- `HLIDSKJALV_HOME` is deprecated: it is still read when `TRIODITIS_HOME` is unset, with a one-line warning. Rename it to `TRIODITIS_HOME` (same value). It is labelled experimental, so it may be removed in a 1.x minor release.

**Changed**
- Security fixes now go to 1.x. 0.x releases get none: upgrade to the latest 1.x ([SECURITY.md](SECURITY.md)).
- The PyPI classifier moves from `Development Status :: 4 - Beta` to `5 - Production/Stable`.

## 0.9.4 (2026-12-01)

One fix from real use and seven corrected docs sentences. A large Claude Code request through the passthrough no longer times out while it uploads. The Docker image now installs fastapi 0.165.0 and starlette 1.10.0.

**Fixed**
- A large Claude Code request through the passthrough (a long conversation holding screenshots, about 13 MB) failed with `502 trioditis could not reach https://api.anthropic.com: WriteTimeout` on every retry when the upload took more than a minute, while smaller requests went through. The 60-second write timeout applied to the whole body at once, because it went out as a single write. The body now goes up in 64 KiB pieces, still with its `Content-Length`, so the 60 seconds only run out when the upload stalls. Claude Code going direct had no such limit.

**Docs**
- Seven sentences said more than the code does, or had gone stale: `GET /health` needs no router key; `trioditis results` writes `--out` and `--answers` with your usual file mode, not `0600`; `claude-t` replaces an inherited key line only when `TRIODITIS_API_KEY` is set; the 156-of-200 drift figure is for the weekday/weekend sizes; the Claude Code shadow check uses the embeddings provider only when one is configured; `plan-salt` is made on first use, by `serve` too; the import keeps effort as the transcript writes it.

## 0.9.3 (2026-11-30)

The fixes from real-world runs: faster and steadier under load (each call's records are written after the answer is sent, `metrics.db` uses SQLite's write-ahead log, and memory grows about a ninth as fast per request as before), config mistakes reported in one line instead of a traceback, a decision-log line for every request Trioditis refuses, and data-folder moves that recover from a clash or a read-only folder. Three changes you may notice: the fingerprints in the logs are now salted per install, so new rows no longer match rows from 0.9.2 or earlier (`usage --session` still finds both); `metrics.db-wal` and `metrics.db-shm` appear next to `metrics.db` (back up all three); and while `metrics.db` can't be written, cloud calls are held (the local model answers, or the request gets `429 budget_exceeded`).

**Changed**
- The prompt and session fingerprints (`prompt_fp`, `session_fp`) in the decision log, the metrics database and `logs/shadow.jsonl` are now salted with a random secret per install: `plan-salt` in the data folder, made on first use and owner-only, the salt the Claude Code gate and `plan import` already use. Unsalted, they were the same on every install, so whoever could read the logs could confirm a guessed short prompt or session id. They are still 16 hex characters. Older rows keep the unsalted value: `usage --session ID` finds both, and `--by session` lists the older rows as a group of their own. If Trioditis can't write its data folder, the fingerprints stay unsalted and it prints a warning.
- `metrics.db` now uses SQLite's write-ahead log (WAL) with `synchronous=NORMAL`. Each call's row was committed with a full disk sync on the router's event loop, which took 20–40 ms under load and held up every other request meanwhile; a commit now takes well under a millisecond. Two files, `metrics.db-wal` and `metrics.db-shm`, appear next to it while the router runs: copy all three to back it up (or use SQLite's `.backup`). A crash of the router loses nothing; a power cut can lose the last few calls from the counts, never the file. Read-only readers (Lunete, `trioditis usage`) work as before. `trioditis migrate` folds calls left in the log into `metrics.db` before moving it, no longer refuses over the empty log a dashboard opens, and says when the old folder isn't writable instead of blaming another program.

**Fixed**
- Every routed answer, and every Claude Code passthrough answer, waited for its own decision-log line and metrics row before its last bytes went out. Those writes usually take under a millisecond, but in a load test the kernel sometimes held one for 30–40 ms, in bursts, and in an hour at 8 clients about 1 request in 13 finished 20 ms or more late, most of them about 40 ms. The records are now written once the client has the whole answer, and they are still written, with the spending reservation released, when the client leaves early. A client that left before the answer started was not recorded at all, and its spending reservation counted against the caps for 15 minutes; it is now recorded as cancelled.
- Memory still grew with every request under load, by about 1 KB per request in an hour at a light load and about 2.8 KB at a heavy one. httpx keeps each response in a reference loop with its own stream, and that loop held the response, its upstream connection and socket until Python's next full garbage collection, which under steady load did not come: 40,254 requests in 12 minutes left 801,425 objects behind, about 112 MB. Each upstream response (and each embeddings and route-picker answer) is now freed as soon as it is closed.
- Session pins (one route per conversation) were kept until the same conversation asked again, so a busy router held every conversation of the last hours, up to 10,000, long after the 30-minute `session_ttl_s`. Expired pins are now dropped as new ones come in.
- Memory grew by about 3.2 KB per request for as long as the router ran under load (measured over 50 minutes). The middleware that checks every request left a reference cycle per request (a cancelled task and its traceback) that only Python's garbage collector frees. It is now plain ASGI middleware, with the same checks and nothing left behind. Refusals (403, 401, 413, 415) now also carry `X-Content-Type-Options: nosniff` and `Cache-Control: no-store`, like every other answer.
- `scripts/claude-t` and `claude-t.ps1` replace an `X-Trioditis-Key` line already in `ANTHROPIC_CUSTOM_HEADERS` (any case) instead of adding a second one; your other header lines stay. Before, a `claude-t` started inside a `claude-t` session could send the inherited key first; the router reads the first one, so a stale key got a 407.
- `scripts/claude-t` and `claude-t.ps1` said "starting Claude Code direct" when the router was down but kept an `ANTHROPIC_BASE_URL` they inherited (from a `claude-t` session, say), so Claude Code pointed at the stopped router. Now a base URL naming that router is dropped; one naming another host is kept and the message says Claude Code starts with it. The `X-Trioditis-Key` line is taken out of `ANTHROPIC_CUSTOM_HEADERS` in both cases, so the router key never goes to Anthropic or another host.
- A value of the wrong type in `config.yaml` (`max_fallbacks: three`, `upstream_timeout_s: 3s`, a route written as a list, an empty provider) printed a Python traceback. `check` and `serve` now print one line, `config error in <file>: limits.max_fallbacks must be a whole number (got 'three')`, naming the key, and exit 1 as before.
- A YAML syntax error in `config.yaml` (an unclosed bracket, a line indented too far) printed a 50-line traceback that called the file `"<unicode string>"`. It is now one line, `config error in <file>: YAML syntax error at line 42, column 29: ...`, exit 1 as before; `plan import` reads the file the same way.
- A list written as a single word in `config.yaml` (`models: fake-slow` instead of `models: [fake-slow]`) was read letter by letter, which gave `unknown model 'f'`. It is now an error that says the key must be a list and how to write it. This covers a route's `models`, `keywords`, `patterns`, `examples` and `tool_keywords`, a model's `capabilities` and `privacy.keywords` and `patterns`; a single word there was never valid.
- `serve` stopping with "can't write logs: permission denied" now gives the full path, such as `/app/logs/decisions.jsonl` in Docker: `logs/` is relative to the folder `serve` runs in, which a systemd or Docker user may not know.
- A model that isn't pulled on a local Ollama gave only `all candidate models failed: missing-model: HTTP 404.` The 502 now adds the fix `trioditis check` already printed: `missing-model is not on the local server (ollama at http://127.0.0.1:11434/v1): ollama pull <id>.` Only for local Ollama providers; a 404 from another server is unchanged.
- A `rate_limited` 429 now always carries `Retry-After`, as `docs/compatibility.md` promised. When no provider named a wait, it is the time Trioditis itself tries that provider last: 15 seconds, or until a rate limit it reported at zero refills.
- A stream whose body ended cleanly but early, with neither a `finish_reason` nor `data: [DONE]`, was relayed and logged as a success. It now ends with the same `stream_broken` error event and `[DONE]` as a dropped connection, and is logged as failed (status 502, `error: stream_broken`). A stream that sends either one is a success as before.
- Requests Trioditis refuses itself (a 400 for a malformed body, a 404 for an unknown model or route, a 413, the 422 for a sensitive prompt with no local model, a 503) left no line in `logs/decisions.jsonl`, though it promises one line per chat request. Each now writes one, with `error: refused`, the status and the reason, never the prompt; `metrics.db` still counts only calls to models. The 503 "no configured model can serve this request" now names each model ruled out and why, such as `small: context too small (context_tokens 8192; this request needs about 12024)`, and what to change in `config.yaml`.
- When `metrics.db` couldn't be written (a full disk, a read-only data folder), calls were silently not recorded, the warning said "metrics.db still records them", and the spending caps, which add up what that file holds, could no longer hold. Now the server warns once that calls aren't counted and names the folder, and while writes fail every cloud call is held like one over a cap: the local model answers, or a route without one gets `429 budget_exceeded` ("cloud calls are held: ..."). It clears by itself once a write succeeds. A security log that can't be written now warns once too, instead of dropping the lines silently.
- One Trioditis file already in `~/.trioditis` before the move (copied there by hand or from a backup) stopped the move, and Trioditis then switched to that nearly empty folder: `usage` said "no calls recorded yet", and `serve` started a second `metrics.db` and a second `plan-salt` there. Following the message's `ln -sf` advice made the clash bigger. Trioditis now keeps the old folder until every file has moved, and the message says to delete the stray copy in the new folder (after copying anything wanted from it) and run `trioditis migrate` again.
- When the move stopped because the old folder wasn't writable, the new folder kept hard links to every file, so Trioditis switched to it while `serve` warned it "keeps using" the old one; a file the server rewrote then split the pair, and the rerun the message asked for refused with a clash. A move that stops now takes its copies back out of the new folder, so the old folder stays in use as the warning says, and `trioditis migrate` finishes once the folder is writable. The message now names the folders to check.
- `trioditis migrate --dry-run` said "would move" and exited 0 when the old folder wasn't writable, so the real run then stopped partway. It now names each folder the move can't write, says the move would stop, and exits 1.
- Running 0.9.0 or earlier after the move turned the links at `~/.hlidskjalv/hardware.json` and `accounts.json` back into files, and every later `check`, `migrate` and `serve` start then reported a clash and blamed an editor. Both files are written for dashboards and never read back, so `serve` (and `trioditis migrate`) now links them again, keeping the newer copy. For any other file the message names an older Trioditis as the likely cause and suggests a relative link, the kind migrate makes. `docs/deployment.md` has a new "Going back to an older version" note.
- `trioditis serve` on a port already in use printed "Application startup complete", then uvicorn's raw bind error, and exited 3, outside the documented exit codes. It now stops before starting with one line that names the address, says it is often another Trioditis (such as the background service) and points to `--port` and `TRIODITIS_PORT`, and exits 1. Any other start-up failure of the server also exits 1.
- In the documented Linux Docker setup, an Ollama that runs on the host but listens on `127.0.0.1` only got the hint "start it (ollama serve)" in the 502 and in `check`. With a `host.docker.internal` base URL the hint now says Ollama may be listening where the container can't reach it and points to the `OLLAMA_HOST` step in `docs/deployment.md`; inside a container, a `localhost` base URL is called out as the container itself. That step in the docs now also says `OLLAMA_HOST` is described as one address, so Ollama may stop answering on `localhost:11434` (not tested).
- `trioditis hardware` printed `need ~None GB` for a model that a server lists without a size (stand-ins such as `scripts/fake_ollama.py`); it now prints `size unknown`.
- A Docker image built from a working tree copied untracked files inside the package folders, such as a local `trioditis/.venv` (6.1 MB in one build). `.dockerignore` now also leaves out virtual environments, `.env` files, caches, `*.egg-info` and editor files there. The wheel and sdist never took them (checked with a stray `.venv` and `.env` in place).

**Docs**
- The README's row for Open WebUI and other chat UIs says what to do when the UI runs in Docker: `127.0.0.1` there is the container, and the router listens on this machine only, so `host.docker.internal` can't reach it. On Linux, `--network host` works (tested with Open WebUI 0.13.5); Docker Desktop is not tested.

## 0.9.2 (2026-11-28)

Python 3.14 and 3.15 join the tested versions, and the fixes from a fresh-eyes audit land: privacy detectors that catch more, owner-only files, a Docker build that no longer sends `.env` to the daemon, and data-folder moves that survive an interruption. Two changes you may notice: a request whose models all stay silent fails after 240 s (`limits.total_timeout_s`), and `eval-routes --log` with `--dry-run`, `--notebook` or `--compare-threshold` exits 2 (was 1).

**Added**
- A test runs every command the README and docs show that works offline (16 commands and one bash block) and checks it exits 0. Each command that needs the network, a model, Docker or a file of your own is listed with that reason, so a new or renamed command in the docs fails the test until it is sorted.
- An unknown key in `config.yaml` (a typo such as `upstream_timeout` for `upstream_timeout_s`) is still ignored, but `trioditis check` and the server's start now print a warning that names it and the nearest known key.
- `trioditis check` warns when a provider marked `local: true` has a public address. Sensitive prompts may go to local providers, so the flag must be true; private ranges (`10.0.0.0/8`, `192.168.0.0/16`, Tailscale's `100.64.0.0/10` and the like) count as your network. Only the host name is resolved; nothing is sent to the provider for this.
- The README has upgrade and uninstall steps: what to run for pipx, a clone and Docker, and the four places Trioditis writes to, so an uninstall leaves nothing behind.
- `limits.total_timeout_s` (default 240, or `upstream_timeout_s` when you raised that higher) caps how long one request waits for an answer to start, fallbacks included. Before, a provider that never answered cost the full `upstream_timeout_s` (120 s) for each of up to four models, about 8 minutes before the 502. Now the model still silent at the deadline is given up and the rest are not tried; `failed_attempts` and the 502 name them as `total_timeout`. A stream that has started is not cut. The Claude Code passthrough (`/v1/messages`) is unchanged. Set below `upstream_timeout_s`, `check` and the server's start warn that no model gets its full wait.

**Changed**
- `eval-routes --log` with `--dry-run`, `--notebook` or `--compare-threshold` now exits 2, like every other command-line error (it was 1). `docs/compatibility.md` now lists every case that exits 2 (`plan import` and an invalid `prices.json` were missing) and says that `migrate` exits 0 on Windows, where nothing moves yet.
- A weekly CI job installs Trioditis the way `pipx` does, with the newest release of every dependency (leaving out releases younger than a week, the same hold as Dependabot), and runs the tests and the smoke test. A dependency release that breaks Trioditis shows up there before you hit it.
- `pyproject.toml` now states lower bounds: fastapi 0.133.0, starlette 1.3.1, uvicorn 0.30.0, httpx 0.27.0, PyYAML 6.0.1. These are the oldest versions the test suite passes on, and starlette 1.3.1 is the first with no known advisory (pip-audit). starlette is listed itself because Trioditis imports it. A new CI job installs exactly these versions on Python 3.11 and runs the tests and the server smoke test. An older environment that `pip` used to accept now gets these versions or newer.
- CI builds the Docker image and runs it as `docker-compose.yml` does (read-only, no capabilities, as the host user, with a pre-0.9.1 volume to move): `scripts/docker_smoke.py`, which you can also run yourself. Linux only; Docker Desktop on macOS and Windows stays untested.
- The PyPI page lists the Python versions and systems CI tests (3.11–3.15; Linux, macOS, Windows), "Development Status :: 4 - Beta" while on 0.9.x, and links to the docs and this changelog.
- `--help`, the README and the docs now mark `plan`, `prices`, `refit` and `reinforce` as experimental, as `docs/compatibility.md` already did: they work and are tested, but may still change in a minor release.
- The example config and `trioditis hardware` suggestions give the general, coder and reasoner local models `context_tokens: 16384` (was 32000; the example's vision and legacy models keep 4096 and 8192), the `OLLAMA_CONTEXT_LENGTH` the docs tell Ollama to serve. With 32000, a prompt longer than the window Ollama actually serves was routed there and cut without an error; now Trioditis skips that model with a reason. If you raised `OLLAMA_CONTEXT_LENGTH`, raise `context_tokens` with it. The docs no longer say Ollama's default window is always 4,096: Ollama 0.40 picks 4k, 32k or 256k by GPU memory, and `ollama ps` shows it.
- A request whose models all stay silent now fails after 240 s instead of up to about 8 minutes. A raised `upstream_timeout_s` (a slow local model) still gets its full wait for the first model; for fallbacks after it, raise `limits.total_timeout_s`.
- pydantic 2.14.0 (with pydantic-core 2.50.0) and PyYAML 6.0.4 in both lockfiles, the first releases with binary wheels for Python 3.15; with the old pins pip would have built pydantic-core and PyYAML from source there, with build tools the lockfile's hashes don't cover. Every runtime pin now installs from a wheel on 3.15 (checked with `pip download --only-binary :all:` on Linux x86_64, macOS arm64 and Windows x64). Both lockfiles were regenerated with uv from their own header commands, and only these three pins moved.
- CI also runs the full test suite and the server smoke test on Python 3.14 and 3.15, on all four runners.
- The Docker image runs Python 3.15 (`python:3.15-slim`, pinned to its digest; was 3.12), a version CI now tests.
- The tests run Starlette's `TestClient` on httpx2 2.16.2 (with httpcore2 2.16.2 and truststore 0.10.5, in the dev lockfile only), as Starlette asks; on httpx it warned that this use is deprecated. The router itself still uses httpx. The suite passes with `-W error::DeprecationWarning` on Python 3.14 and 3.15.
- A misspelt `local_only` in a route (`local-only`, `localonly`, `Local_Only`) is now read as `local_only`, and a misspelt `keywords` or `patterns` under `privacy` (`keyword:`, `pattern:`) adds its entries to the real key. Ignored, these typos failed open: the route's prompts, or the prompts your keywords should have caught, could go to cloud models. The config still loads; the warning now says which key the typo was read as. Other unknown keys, including typos of `privacy.enabled` and `builtin_detectors` (whose default, on, is the safe side), are still ignored with a warning.

**Fixed**
- `--help` and the spending and staying-current pages gave `~/.trioditis/...` as the default path even with `TRIODITIS_HOME` set; they now say the file is in the data folder (`~/.trioditis`, or `$TRIODITIS_HOME`).
- `trioditis hardware` guessed a route's kind from any part of its name, so `decode` got a coding model, `breakfast-menu` a quick one and `aftermath` a reasoning one. A word in the name now has to start with the hint (`codegen`, `planner` and `myCode` still match).
- `trioditis hardware` called every Intel GPU integrated, discrete Arc cards included, and said "integrated GPU shares it". Only the GPU at Intel's integrated slot (PCI 00:02.0) counts as integrated now; an Arc card is named discrete with its VRAM unknown, and the budget says it counts RAM because that VRAM wasn't read (as it now does for an NVIDIA card without `nvidia-smi`, which said "no GPU with dedicated memory").
- Plan weight and ratio intervals from 31 to about 120 data points used the normal 1.96 instead of the t quantile (2.040 at 31, 2.000 at 60), so they came out up to 2% too narrow. The t value now follows a series past the end of its table, within 0.000001 of the exact value.
- `eval-routes --dry-run` said it would add a threshold proposal that the notebook already holds; it now says the proposal is already there, as the real run does.
- `plan import` and the Claude Code gate write the salt in full before it appears, so a crash can't leave an empty `plan-salt`, which made every later hash unsalted; an empty one left before is replaced. Two of them creating it at once now share one salt instead of the second failing.
- `refit` on an empty database file now says no calls are recorded yet, and `refit` or `plan import` on a file that isn't SQLite says it can't read it and exits 1; both ended in a traceback.
- Shadow counts: a text block with typed text between two `<system-reminder>` blocks was read as one long reminder and left out, so the line recorded "no text to classify" and the default route. Each reminder now ends at its own closing tag; a block of whole reminders is still left out.
- The built-in detectors missed common shapes of what they cover: a card number after another number (`pay 100 4111 1111 1111 1111`), split by no-break spaces (as copied from a web page or a PDF) or dots; a lower-case IBAN; an email with a full-width `＠`; Stripe, GitHub fine-grained and OAuth, Hugging Face and JWT tokens, and a labelled AWS secret key; and a key with a zero-width character inside. The text is now read after NFKC normalisation without zero-width characters, card numbers are found in the layouts cards are written in, and an IBAN must carry valid check digits. False alarms fell as well: a line of ten random 4-digit numbers set off the card detector 19% of the time and now 0% (n = 5,000 lines; also 0% for twenty random numbers per line, was 45%); the 515 labelled routing prompts in the repo set off nothing, before and after. Still missed: a card right after another 4-digit number written the same way (`1000 4111 1111 1111 1111`).
- Without a router key, any web page open in your browser could loop `<img src="http://127.0.0.1:8787/v1/accounts">` (a GET with no `Origin`, so the guard let it through), and every request made fresh calls to the providers' account APIs with your admin keys. `/v1/accounts` now serves a reading less than a minute old, callers at the same moment share one reading, and a keyless router refuses any request the browser marks `Sec-Fetch-Site: cross-site` (403, logged in `logs/security.jsonl`).
- A request body with arrays or objects nested very deeply (`[[[[…]]]]`, about 1,000 levels on Python 3.11, 100,000 on 3.14) got a 500 with a traceback in the server log; on 3.11 a body a few levels shallower was read, then failed when it was sent on. Both now get a 400, "body is JSON nested too deeply to read".
- `reinforce run --dry-run` (experimental) with the embeddings server down (Ollama stopped, the model not pulled) printed a full verdict and exited 0: the router answers from keywords alone when the embedder fails, so the gate silently graded a keywords-only router, and asked the dead server again for every row and threshold. It now asks the embedder for every row first and, at the first failure, stops with a message that names the provider and the fix (exit 1); nothing is gated.
- `refit`'s drift chart (experimental) judged every day against the spread of an average-sized day, so small days raised false alarms: with 500 calls on weekdays and 15 at weekends and no change in the error rate, nearly every 28-day window logged a drift alert. Each day is now judged by its own size, and the limits include the baseline's own uncertainty; a simulation (`scripts/drift_false_alarms.py`) puts false alarms at 24 of 300 such windows, and 7 of 300 with equal days.
- `prices import` dropped a long-context tier you had written by hand when the facts file listed none, and its change line showed the same prices, so nothing said the tier was gone; calls above the threshold were then priced at the base rate, loosening your caps. Your tier now stays and the change line says so, and `refit` no longer proposes a "price change" with the same numbers.
- Two error messages could print `None`: the 502 hint for a cloud provider without `api_key_env` ("the key in $None") now says no key is configured for it, and a write error without a file name now says the data or log folder.
- A plain `trioditis` (no command, which runs `serve`) ignored `TRIODITIS_HOST` and `TRIODITIS_PORT` and always used 127.0.0.1:8787. It now reads them as `trioditis serve` does. A `TRIODITIS_PORT` that isn't a port number gave every command a traceback; now only `serve` stops, with exit 2 and a message naming the value.
- A facts file (`facts:` in `config.yaml`) that is valid JSON with the right `$schema` but an unexpected shape (`providers` as a list, a price given as text) stopped `serve` before it started, and gave `check` and `refit` a traceback. A wrong overall shape is now a warning that names the problem, and an odd model entry is skipped like an unpriced one.
- The password detector missed the most common forms: a `.env` line such as `DB_PASSWORD=…` or `POSTGRES_PASSWORD=…`, and a JSON or YAML key in quotes (`"password": "…"`). A prompt with a pasted `.env` or config file could go to a cloud model. They now keep the request local, and so do `passphrase=` and `MYSQL_PWD=`.
- A stream you stopped early was charged as if the model had written all of `max_tokens`: the provider never sends its usage event to a closed stream, so the full estimate went against your caps. A coding tool asking for 32,000 tokens and stopped after a few words could use up a $1 daily cap. It is now charged for the prompt plus the part that was streamed (about four characters per token), and its log line says `cancelled`.
- `trioditis migrate` ended in a traceback when the move stopped partway (a folder it can't write to); it now names the cause, exits 1, and running it again finishes the move.
- A move across disks that was interrupted (the server killed after the files were copied, before the old paths became links) was never finished: every copied file counted as a clash, so `check` warned at every start and Lunete kept reading the old copies. A copy with equal bytes now finishes the move, and so does a `trials/` folder whose old copy was half removed. `trials/` is copied under a temporary name first, so an interrupted copy never looks finished.
- When the new data folder already existed on another file system (`TRIODITIS_HOME` as its own Docker volume or bind mount), the move failed with "Invalid cross-device link" at every start. The files are now staged inside that folder, so they are copied across and moved into place there.
- With both `TRIODITIS_HOME` and `HLIDSKJALV_HOME` set (the Docker image sets both), a move that was refused or failed, or one on Windows, left the router on the new, empty folder: spend back at $0, budget caps and prices gone, while the warning said it kept using the old folder. Trioditis now uses the old folder until the move has happened, also when the new folder exists but is empty.
- Without a router key, the only guard against other computers was the bind address and the `Host` header. A router started with `uvicorn --factory trioditis.app:app_from_env --host 0.0.0.0` (which skips the bind check), or put behind a reverse proxy that writes `Host: 127.0.0.1` (nginx's default), answered anyone who sent that header, and spent your provider keys. Without a key the router now answers only callers whose address is this computer, and refuses requests a proxy forwarded, with a 403 that says to set `TRIODITIS_API_KEY`. With a key nothing changes.
- The privacy detectors read only the messages' text parts and string tool-call arguments, but the whole request goes to the provider. A secret in `prediction` (a coding tool's whole file), a tool's description, tool-call arguments sent as an object, `refusal`, `reasoning_content` or a field of the client's own reached a cloud model unchecked. They now read every text and number in the body, except `model` and inline images, audio and files. A custom keyword that appears in a tool definition now keeps that request local too.
- `"stream_options": true` (or any value that isn't an object) got a 500; it now gets a 400 that shows the right shape. Found by the same property test.
- One request could stall the whole router. The email detector took quadratic time on text such as `a.a.a.…` with no `@`: 20 KB took about 2 s, and a 100 KB prompt stalled every other request, `/health` and the Claude Code passthrough for minutes. It now reads each run of text once (1 MB in about 0.1 s, the same matches as before), and a prompt over 64 KB is scanned in a worker thread.
- A request body with `NaN`, `Infinity` or a number too large for a float (`1e400`) got a 500: Python reads them, but they aren't JSON and the call to the provider failed. Now it gets a 400 that names the value. Found by a new property test that posts thousands of malformed bodies and expects a clean 4xx, a 503 or an answer, never a 500.
- Docker on Linux: the container ran as the image's user 10001, which can't write a `logs/` folder the host user owns (or one Docker created as root), so the first start ended in a traceback. Set `TRIODITIS_UID` and `TRIODITIS_GID` in `.env` and `docker-compose.yml` runs the container as you; you can then read `logs/` from the host too. Unset, nothing changes. Any start that can't write its log now says which file, the user id and the fix instead of a traceback.
- A decision-log line that can't be written (a full disk, a folder without write permission) no longer turns an answer the provider already gave, often a paid one, into a 500, or breaks the end of a stream. The answer goes out, metrics.db still records the call, and the server prints one warning until the log can be written again.
- On Windows, `trioditis hardware` and `results` could run an `nvidia-smi.exe` found in the current folder, because Python's `shutil.which` looks there first even when given a path. The GPU probe now runs tools only from fixed system folders (`System32` and the NVIDIA folder under Program Files on Windows; `/usr/bin` and the like elsewhere).
- An x86_64 Python on an Apple Silicon Mac (under Rosetta) was treated as an Intel Mac: `hardware` budgeted 70% of RAM and said the GPU was not probed. It now asks macOS (`hw.optional.arm64`), uses the unified-memory budget, records the machine as `arm64` and notes that Python runs under Rosetta. Not run on a Mac.
- Two writers of the same file at once (the daily refit and one you started, or two `prices import` runs) shared one `<name>.tmp` and could fail or leave mixed JSON, and nothing was flushed to disk before the rename. `prices.json`, `hardware.json`, `accounts.json`, `trioditis-fitted.json` and `trioditis-adopted.json` are now written through a temp file with a unique name, flushed before it replaces the old file; a `<name>.tmp` left by an older version is removed. On Windows, where a rename onto a file another writer is replacing (or a reader has open) is refused for a moment, the rename is retried for up to 2 s.
- Folders Trioditis creates (the data folder, `logs/`) are now owner-only (`0700`); before, they took the default mode (often `0775`), so other users on the machine could list the file names. A log or data file an older version left with a looser mode is set back to `0600` the next time it is written, and `metrics.db` is created `0600` before SQLite opens it. A folder that already exists keeps its mode.
- `docker compose build` sent the whole folder, `.env` with your provider keys included, to the Docker daemon as build context (the image never contained it). A `.dockerignore` now lets through only what the Dockerfile copies.
- `trioditis check` now warns when a provider at `host.docker.internal` resolves to a public address. Plain `http` is allowed to that name for Docker, but outside a container it is looked up in DNS like any other name, so prompts could go to whatever the resolver answers. The config still accepts it, so no setup that worked stops working.

## 0.9.1 (2026-11-27)

Trioditis gets its own data folder, `~/.trioditis`, and `docs/compatibility.md` writes down what 1.0 will keep stable.

**Upgrading from 0.9.0 or earlier:** Trioditis's files move from `~/.hlidskjalv` to `~/.trioditis` the first time `serve` starts (or with `trioditis migrate`), and a link stays at each old path; rename `HLIDSKJALV_HOME` to `TRIODITIS_HOME`. Steps, Docker and Windows: [docs/deployment.md](docs/deployment.md#upgrading-from-090-or-earlier).

**Added**
- `docs/compatibility.md` lists every command and flag, environment variable, HTTP endpoint, header, error type, file, metrics-database column and decision-log field, each labelled stable, experimental or internal, with the deprecation rule and the tested Python versions and systems.
- `docs/configuration.md` documents every `config.yaml` key with its default and label.
- SECURITY.md has a table of supported versions (0.9.x).
- A contract test reads these lists from the code: an undocumented flag, key, variable, endpoint, header, column or log field fails the test suite, and so does a documented one that is gone.
- `TRIODITIS_HOME` names the data folder, default `~/.trioditis`.
- `trioditis migrate` moves Trioditis's own files (metrics.db, budget.json, prices.json and the rest) out of the folder it shared with the dashboard, `~/.hlidskjalv`, into `~/.trioditis`, and leaves a link at each old path so dashboards that read the old paths keep working. The dashboard's files stay where they are. `serve` does the same when it starts. `--dry-run` shows the move first. If Trioditis is still writing to metrics.db, or both folders already hold the same file, nothing moves and the message says why. On Windows nothing moves yet; Trioditis keeps reading the old folder. `check` says when files are still waiting in the old folder.

**Changed**
- After the move, edit `budget.json` and `prices.json` in `~/.trioditis`: an editor that saves by replacing the file would cut the link at the old path (`check` then reports both copies). Trioditis's own writers follow the link.
- A folder that holds only the dashboard's files is no longer taken for Trioditis's data folder: a fresh install next to it starts `~/.trioditis`.
- The Docker image keeps the data folder in `/app/logs/trioditis` (`TRIODITIS_HOME`). On a volume from an earlier image, the first start moves the files from `/app/logs/hlidskjalv` and leaves relative links there, so they also resolve from the host's `./logs`. A new volume gets only `trioditis/`.

**Deprecated**
- `HLIDSKJALV_HOME`: still read when `TRIODITIS_HOME` is unset, with a one-line warning. Rename it to `TRIODITIS_HOME` (same value).

## 0.9.0 (2026-11-27)

Fixes from a readiness check before Trioditis is announced: sensitive text in tool calls stays local, a refused cloud key falls back to the next model, broken streams and malformed requests get clear errors.

**Fixed**
- The privacy detectors now also read the arguments of earlier tool and function calls, and text parts of any type. Before, a card number that appeared only in an agent's earlier tool call could reach a cloud model. Images, files and audio are still not read; the README's Known limits says so.
- A cloud provider that refuses its key (401, 403) or wants payment (402) no longer ends the request: the next model answers, as for an outage, so a mistyped key doesn't stop the local fallback. When nothing answers, the error names the key's variable to check (never its value).
- A priced cloud answer that comes back without token usage is charged its estimate instead of $0, and its log line says `usage_missing`. A cloud answer with neither usage nor a price is counted as unpriced.
- A streamed answer that breaks halfway now ends with an error event and `[DONE]`, and is logged as a failed call (502, `stream_broken`) instead of with the upstream's 200.
- A malformed request (a message that isn't an object, content that isn't text or a list, a `max_tokens` that isn't a number, `tools` that isn't a list) gets a 400 that names the field, not a 500.

**Changed**
- `check`, `serve` and `explain` without a config now print where they looked and how to fix it (`trioditis init --dir`, `cd`, or `--config`).
- `check` shows the embeddings model's state and the `ollama pull` command when it's missing. Without it the router picks routes from keywords alone (116 of 315 held-out prompts instead of 205).

**Docs**
- The spending page says the Claude Code passthrough is metered but never refused by the caps. The README says `serve` reads `config.yaml` and `.env` once, at start.

## 0.8.1 (2026-11-27)

Trioditis itself is unchanged apart from the version number. PyPI shows the README as it was at the latest release, so this release brings the new first screen there.

**Docs**
- The README's first screen says who Trioditis is for, shows real `trioditis explain` output for a coding question and for a prompt with a card number, and points at `trioditis results`. A test checks that every line of that output is what `explain` prints.
- "Why Trioditis" is a list instead of a four-column table, so it reads on a phone, and says about 8,600 lines of Python (8,562 counted; it said 8,200).
- `docs/community-results.csv` has its first row, from a result shared through the form (issue #22).

## 0.8.0 (2026-11-27)

**Added**
- `trioditis results` measures the route picker and the router on your machine: the picker on the 315 held-out prompts (now shipped with the package), the router at the shipped settings on the same prompts, and the picker's waiting time at 100 to 2,000 characters. It uses the shipped config, not yours, so results from different machines measure the same thing; you choose the picker model (`--model`, default `qwen2.5-coder:7b`). With `--own-labels FILE` it also runs both on your labelled prompts and reports counts only. Everything goes to the local server at `--base-url`; an address not on this machine is refused.
- It writes `trioditis-results.json` (schema `trioditis-results.v1`) and prints it in full: numbers, model names and digests, versions, a hardware summary and the date. Never prompt text, file paths, user or host names, or times finer than the date. Then it asks once whether to share the numbers on GitHub, default No. Yes opens the form in your browser with the numbers filled in; Trioditis itself sends nothing, and you press Submit. It doesn't ask with `--no-share` or outside a terminal.
- A "Share results" issue form. When you answer yes, `trioditis results` opens it with your numbers filled in; you read them and press Submit, and nothing is sent before that. The numbers are public and CC0, and the form asks you to tick a box saying so.
- `scripts/collect_results.py` (maintainer) checks each shared result as untrusted data: the consent box, the exact keys and types, counts that add up, the shipped held-out set. It works out each 95% interval and the sign test again, holds the counts to the 315 shipped prompts route by route, and leaves out hidden or control characters, repeated keys and numbers too long to read. Each one that passes becomes a row of `docs/community-results.csv`. It shows the rows first and writes them only with `--write`; one bad submission never stops the others, and the sheet is replaced in one step, so a failed write leaves it whole.

- `trioditis results` stops with a plain message, writes no file and asks nothing when the run cannot be a measurement: no answer from the server, an HTTP error for the picker model (only a 404 suggests `ollama pull`), a reply that is not a chat completion, or more than half of the picker's calls failing even after a retry. A few failed calls are counted as wrong and named in a Note under the numbers. A bad `--out` or `--own-labels` is found before the first call, and if the file cannot be written at the end its contents are printed first.
- `trioditis results` grades the router from the vectors its embeddings check already holds and asks the server nothing more, so a server that drops out after the check can no longer turn the router row into keyword answers without a word. It refuses an address it cannot read (a port that is not a number) before any call, tells a wrong address from a missing model on HTTP 404, never writes `--out` or `--answers` over the `--own-labels` file, names failed calls on your own prompts in the Note, and writes the sign-test p-value to 6 significant digits, so a clear difference is no longer written as 0.
- `trioditis results --answers FILE` also writes the route the picker named for each of the 315 public held-out prompts, by row number (schema `trioditis-answers.v1`: the held-out fingerprint, the picker model, the version and the rows, nothing else), so two models can be compared prompt by prompt. Never your own labelled prompts, never prompt text, not part of the results file or the share form. Off unless asked for. The bench workflow keeps it with each run.
- A results file from a local server that is not Ollama (LM Studio, llama.cpp and the like have no `/api/version`, so `models.server` is null and there are no digests) is no longer left out of the community sheet. `scripts/collect_results.py` checks it like every other submission and writes `unknown server` in the `server` cell, so it is never taken for an Ollama row; a null server that still carries a version or a digest is left out. `trioditis results` says at the end when the file will be counted that way.
- `scripts/compare_results.py` (maintainer) compares pickers prompt by prompt from their `--answers` files: right of n with a Wilson 95% interval, the prompts only one of the two got right, the exact two-sided sign test, and the Holm-adjusted p over several candidates against one baseline; "ahead and significant" only when the candidate is ahead and the adjusted p is below 0.05. `changed` counts how many prompts got a different route between two runs. It refuses files written for another held-out set.
- `scripts/fake_ollama.py` and `scripts/rehearse_results.py` (maintainer) run `trioditis results` end to end against a stand-in server that answers like Ollama and measures nothing, from the source tree or from an installed wheel, and check the file with the collector. The stand-in has modes that misbehave (server error, wrong reply shape, missing embeddings, no Ollama API, dropping out mid-run) for the tests of what a stranger sees. The release workflow runs the wheel rehearsal after its clean-install checks.
- `tests/test_workflows.py` guards what the README and the security model say about the workflows: every `uses:` is a full commit SHA or a local path, every workflow is read-only at the top with write scopes only where listed, no `pull_request_target`, no event or input expression inside a `run:` line, and every service image is pinned by digest.
- A "Help measure" section in the README: the one command, what it needs, where the prompts go, what the file holds and that sharing defaults to No.
- `route_picker.keep_alive_minutes` (optional, absent by default): after each answered picker call, an empty Ollama `/api/generate` request keeps the picker's model loaded that many minutes (1 to 1440), so the next first turn finds it warm instead of waiting for a load. The model stays in memory that long. Absent, the picker's requests are exactly as before (docs/claude-code.md, "Keeping the picker loaded"). Not yet checked on a live Ollama server.
- Each shadow line (`logs/shadow.jsonl`) also holds `prompt_fp`, a 16-character hash of the whole prompt as classified, before any `long_prompts` cut (the decision log's formula; it can confirm a prompt someone already has, and the text is never written), and the picker's limits in force under `route_picker.limits`. `eval-routes --log` splits the picker's outcomes by those limits.
- `route_picker.long_prompts` (optional; `skip` when absent, as before): `cut` has the picker read the first `max_chars` characters of a longer prompt instead of skipping it. The router still reads the whole prompt, and `trioditis reinforce` asks the picker the same way the running router does. The wait is that of a `max_chars` prompt, measured on one laptop on 20 November 2026 (`docs/route-accuracy.md`, "The picker on longer prompts"). How often a cut prompt gets the right route is not measured. Shadow lines log the setting in `route_picker.limits` and the cut in `route_picker.cut`. The shipped defaults stay `timeout_ms` 2500 and `max_chars` 200.
- `scripts/fake_ollama.py` answers `/api/ps` and an empty `/api/generate` the way Ollama does and can load slowly (`--load-delay`, `--keep-alive`, `--per-char`), so the picker's `cold`, `timeout`, `skipped` and `busy` outcomes are reproduced in `tests/test_picker_speed.py`.
- `trioditis_metrics.stats` gains McNemar's test in full (`mcnemar`: exact, mid-p, and chi-square with and without the continuity correction, checked against the eight p-values of Fagerland, Lydersen and Laake 2013, Table 6), exact power for the paired test with the disagreements it needs (`sign_test_power`, `discordant_needed`, `paired_power`), stratified sampling by route with its estimate and standard error (`stratum_allocation`, `stratified_sample`, `stratified_proportion`), and the paired 2×2 table (`paired_counts`). Standard library only, as before.
- `scripts/compare_results.py table FIRST SECOND --out FILE` (maintainer) writes both pickers' routes side by side, one CSV row per held-out prompt with no prompt text, and prints the paired table and McNemar's test. The verdict still comes from `compare`, whose output is unchanged.
- `docs/eval-statistics.md` teaches each of these methods, with when to use it and when not, on one worked example: `scripts/stats_walkthrough.py` sets the keyword rule against a saved `llama3.2:3b` run on the 100 public development prompts, from committed files only, with no model call. A test keeps the page's copy of its output word for word.
- `docs/route-accuracy.md` gains the result of the small-picker comparison set out before any run: eight models of at most 4B parameters against `qwen2.5-coder:7b`, two runs each on GitHub's machines (`bench.yml`). None picked the route more often than the 7B; `gemma3:4b` and `ministral-3:3b` were not shown to differ from it, and the other six were behind. The example config keeps `qwen2.5-coder:7b`. All 36 results and answers files are in `docs/route-accuracy/picker-models/`, so the test reruns with `scripts/compare_results.py`.

**Fixed**
- The test suite no longer fails when `TRIODITIS_API_KEY` is already set in the developer's shell (21 tests answered 401 or 407).
- `scripts/claude-t.ps1` waits up to 5 s for the router's `/health` answer (was 2 s). On a Windows CI runner it once started Claude Code direct, most likely because a cold PowerShell's first call took longer than 2 s. A router that is down still answers at once.
- `scripts/stats_walkthrough.py` runs the keyword rule with no asyncio event loop, so it builds no socket pair and opens no connection on any OS. The loop's own wake-up pipe is a localhost TCP pair on Windows, which failed the walkthrough's no-network test on every Windows CI job. A new test puts that pair in place on any OS and refuses every connection.
- When the stand-in server does not answer within 15 s, `scripts/rehearse_results.py` now says why as far as it can tell: the tries made and what the last one met, whether the stand-in still runs, whether its port is bound, and what it printed. Both rehearsal tests timed out on every macOS CI job with no cause in the log.

**Changed**
- The held-out labels moved from `tests/fixtures/routes-heldout.csv` to `trioditis/data/routes-heldout.csv`, unchanged, so the installed package carries them. The dated run records in `docs/route-accuracy/` keep the old path they were run with.
- `scripts/route_study.py model-baseline` sends the route picker's own request (the router's code), and both study scripts use the package's local-only address check.
- The README, the banner and the package description no longer say that every prompt gets the right model, that sensitive prompts stay on your machine, or that every response names its route. They now say what happens: a route and a model are picked for each prompt (the router chose the labelled route for 205 of 315 held-out prompts); a prompt in which the detectors find an email, card number, key or password stays away from cloud models; routed answers carry the route and model headers, error replies and the Claude Code passthrough don't.

**Removed**
- `privacy.on_no_local_model` is gone. Its `allow_cloud` value never sent a sensitive prompt to a cloud model; it only turned the 422 refusal into a 503. A sensitive prompt that no local model can take is now always refused with 422. A leftover `on_no_local_model:` line is ignored.

**Security and engineering**
- `scripts/console_check.py`'s local HTTPS stand-in refuses TLS 1.0 and 1.1: its server context now sets a TLS 1.2 floor (CodeQL's `py/insecure-protocol`).
- FastAPI 0.163.1 and ruff 0.17.5. Both lockfiles were regenerated with uv from their own header commands, so the Windows-only `colorama` line that pytest needs stays in `requirements-dev.txt`.
- The CodeQL action is pinned at 4.39.3.
- Two guard tests: `tests/test_tls_floor.py` requires every `SSLContext(...)` in the repo to set a TLS 1.2 or 1.3 floor, and `tests/test_lockfiles.py` fails when a lockfile drifts from its own `uv pip compile` command (a runtime pin missing or different in the dev lockfile, the Windows `colorama` line gone, a pin without a hash).
- The stand-in servers in `scripts/` and the tests bind without the reverse-DNS lookup `HTTPServer` makes of its own address, which can stall for many seconds on GitHub's macOS runners: the results rehearsal's stand-in had not answered within 15 s on any macOS job.
- CI's dependency audit installs `pip-audit` from its own hash-pinned lockfile (`requirements-audit.txt`, 28 packages) into a separate environment; before, `pipx run pip-audit` fetched whatever release was newest that day. `tests/test_workflows.py` now fails on any workflow line that runs `pipx run`, `uvx` or `npx`, or a `pip install` without `--require-hashes` (a local file with `--no-deps` passes), and `tests/test_lockfiles.py` also checks the audit and release lockfiles' headers and hashes.

## 0.7.0 (2026-11-24)

**Licence**
- Trioditis is now under the GNU AGPL-3.0-or-later, from this version on. Versions up to 0.6.0 were released under MIT and stay MIT. If you run a modified Trioditis as a service for other people, the AGPL asks you to offer them your modified source. "Trioditis" is the project's name and not part of the licence: a fork needs its own name.
- Contributions now need a contributor agreement (`CLA.md`, adapted from the Apache Software Foundation's individual agreement): you keep your copyright and license your contribution to the maintainer. `CONTRIBUTING.md` says how.

**Claude Code**
- Claude Code can run through Trioditis: set `ANTHROPIC_BASE_URL=http://127.0.0.1:8787`, or start it with `scripts/claude-t`. Requests go to Anthropic unchanged with your own claude.ai login, and the answer streams back unchanged. Each call's token counts go to plan usage, merged with `plan import --claude-code`, so `usage --plan` also shows calls the transcripts leave out. Calls made with an API key count as spend. Trioditis doesn't choose the model here. [docs/claude-code.md](docs/claude-code.md)
- Opt-in shadow counts: with `route_picker: {shadow_claude_code: true}`, the first turn of each Claude Code session is classified by the router and the picker in the background, and one line of numbers (routes, outcome, lengths, never text) goes to `logs/shadow.jsonl`. The request is not changed or held. `eval-routes --log` counts these lines. When the picker misses its timeout, the line also waits for the call to end and records the route it would have named (`route_picker.late`), which `eval-routes --log` reports apart; served requests never wait for it.
- Shadow counts read Claude Code's first turn as typed: the notice and command lines Claude Code adds after `/clear` (or another local command), IDE selections and task notices are left out of the prompt, and a chat that was mid-task when the router restarted is no longer counted as a new first turn. New lines carry `messages`; lines without it were read the old way.
- The Claude Code page now says whose login the passthrough is for: your own, on your own machine. It quotes Anthropic's terms on credential use and says not to put a router in front of other people's subscriptions.
- `/health` now says `"anthropic_gate": true`, so `claude-t` routes only to a router that has the passthrough.
- `scripts/console_check.py` starts Claude Code through the real gate from every console the machine has (bash, zsh, PowerShell 7, Windows PowerShell 5.1, cmd, Git Bash), through `claude-t` and by hand, against a local https stand-in for Anthropic, and checks tool search and the shadow count; nothing is billed. The `consoles` workflow runs it on Linux, macOS, windows-2022 and windows-2025.
- `scripts/claude-t.ps1` (Windows PowerShell 5.1 and PowerShell 7) and `scripts/claude-t.cmd` (cmd) do what `claude-t` does on Windows: the same URL checks, the `/health` check without a proxy, the router key in its own header, and `ENABLE_TOOL_SEARCH`.
- `claude-t` sets `ENABLE_TOOL_SEARCH=true` unless you set it yourself. Claude Code 2.1.296 turned tool search off for any base URL that isn't Anthropic's and sent every tool in full on every turn (289 tools, about 1.4 MB a request, with many MCP servers); 2.1.322 and later keep it on, and the flag changes nothing there.
- The router key is refused when it arrives as `Authorization` or `x-api-key`, bare or after a scheme word such as `Bearer`, so the usual mistake no longer sends it to Anthropic. `claude-t` refuses a `TRIODITIS_URL` that is plain `http` to another machine or has an `@` in it. [docs/security-model.md](docs/security-model.md) and `SECURITY.md` now describe the passthrough: it forwards Claude Code's own credential to Anthropic and runs no privacy detector.
- A missing, wrong or misplaced router key on the Claude Code paths is answered 407 (Proxy Authentication Required) instead of 401, and the message says which of the three it was. Claude Code took the 401 for its own claude.ai login failing: it retried, and the VS Code chat opened its sign-in picker, so changing the router key sent every open chat to that picker. With 407 the error shows once, as written.

**Routing**
- Opt-in `route_picker:` block: a local model picks the route for the first turn of each `auto` conversation (every turn, for a client that sends no session id and no tools). On the 315 held-out prompts `qwen2.5-coder:7b` chose the labelled route for 231 against the router's 205 (p = 0.023), but sent more quick questions to pricier routes. On a laptop CPU with the model loaded, a first turn's median wait was about 1 s at 100 characters and about 2 s at 200. Only a `local: true` provider is accepted. Off unless configured; `config.example.yaml` has the block commented out. [Study](docs/route-accuracy.md#a-local-model-picks-the-route-19-november-2026)
- The router still runs beside the picker and is used when the picker times out (`timeout_ms`, default 2500), fails or names no route. A call that times out is left to finish rather than cancelled, so a model that was loading finishes loading; one picker call runs at a time, so until that call ends, other requests skip the picker (outcome `busy`). Prompts over `max_chars`, tool lists that match a route's `tool_keywords`, forced routes, named models and pinned turns never reach it. `max_chars` defaults to 200: the test prompts were at most 206 characters, and on that laptop 2 of 20 calls passed the 2.5 s timeout at 200 characters, 7 of 20 at 250 and 12 of 20 at 300. Values over 4,000, the most the picker reads, are refused. `scripts/picker_timing.py` in the repository measures another machine.
- Each decision logs `router_route` and `route_picker` (model, instruction version, outcome, route, ms), never prompt text. A picker timeout while Ollama is still loading the model is logged as outcome `cold` (one local `GET /api/ps` after the timeout; providers that aren't Ollama keep `timeout`), and `eval-routes --log` also prints the picker's rate without cold starts. `trioditis check` reports whether the picker answers and how long a call takes, and warns when the picker's first call takes longer than `timeout_ms`.
- `trioditis eval-routes --log` reads the decision log and counts, for requests classified with `route_picker:` on, how often the picker named a route, how long it took, how often it and the router disagreed and where, with a cost estimate for the disagreements. It reads files only and has no labels, so it shows disagreement, not which of the two was right.
- First half of an opt-in reinforcement loop (`reinforce:` block, absent = off). `trioditis reinforce run --dry-run` scores "should the route picker's route be served?" on your own labelled prompts and prints the verdict: the candidate passes only when it is right on more rows and the 95% interval of the paired difference stays above -5 points. `trioditis reinforce revert` (and `--all`) takes adopted values back. Adopted values live in `~/.hlidskjalv/trioditis-adopted.json`, never in `config.yaml`; the running router picks up a change without a restart, `check` lists each value with the layer that set it (default, `config.yaml` or adopted, with the date), and `explain` names an adopted value among its reasons. Not in this version: adopting (`run` without `--dry-run` refuses until the watch that reverts an adoption exists) and threshold steps proposed from traffic. [docs/staying-current.md](docs/staying-current.md#the-reinforcement-loop-opt-in-the-gate-and-the-undo-are-built-adopting-is-not-yet)
- An `embeddings:` block without `threshold` now uses 0.45, the value the example config sets and the held-out test chose (was 0.55). Configs that set `threshold` are unchanged.

**Docs**
- The README's size and privacy claims now match the code: about 7,700 lines (it said 3,400), four direct dependencies and 18 pinned packages (it said four), and the privacy line names its two limits (detectors are patterns; the Claude Code passthrough is relayed unread). Tests fail if the numbers drift again.
- "Every network call" in the README, and the full list in the security model. The list now includes two background calls it left out: the account readouts (every 5 minutes, to a cloud provider's own account API, when its key is set) and Ollama's model list (every 10 minutes).
- The README no longer mentions a Sponsor button; the repository has none.
- Examples use `/path/to/provider-facts.json` in place of a path in the author's home folder, and no longer name a tool that exports `plan-usage.v1` files: none did yet.

**Fixed**
- Calls to local models no longer go through a proxy. With `HTTP_PROXY`, `HTTPS_PROXY` or `ALL_PROXY` set and no `NO_PROXY` entry for the local server, the router sent every call to a `local: true` provider (chat, embeddings, the route picker, the installed-model list) to that proxy, including prompts the privacy check had kept local. Those calls now ignore proxy variables. Cloud calls still use the proxy. If you reach a `local: true` server through a proxy on purpose, that stops working: give the router a direct address.

## 0.6.0 (2026-11-16)

Measured rather than assumed: outcome rates per model, a ledger of plan usage, and the router's accuracy on held-out prompts. The first release on PyPI.

**Install**
- `pipx install trioditis` is now the Quick start. Installing from a clone, with every package checked against the lockfile's hashes, stays as the second option; from a clone the command is `python -m trioditis`, and the background-service scripts still need the clone.
- The docs write `trioditis ...` instead of `python -m trioditis ...`.

**Usage reports**
- `trioditis usage --outcomes`: per model, route, tool or day, the share of calls that failed, of answers cut off at the length limit, of answers asked again within 2 minutes, and of prompt tokens served from cache. Every call-based rate has a 95% interval, and `-` means no data, never zero. `--json` always includes the rates.
- Each call now records why its answer ended (`finish_reason`, for streams too), why no model answered (`error`), a fingerprint of the conversation and cached prompt tokens where the provider reports them. Older databases gain the columns on open; reports on them show the new rates as unknown.

**Plan usage**
- `trioditis plan import` keeps a ledger of what a subscription's chats and agents used: token counts from Claude Code's transcripts (`--claude-code`), `plan-usage.v1` event files, and plan meter readings (`--meter`). Counts, model, effort and salted hashes only: message content, folder names, paths and titles are never written. Without arguments it imports what the new `plan:` config section names; the Linux daily timer does that before `refit`.
- `trioditis usage --plan`: messages and tokens (uncached, cache read, cache write, out) per model and effort, or per day, source, person or subagent, and how far each meter rose in the window. Spend and caps never count plan usage.
- `trioditis refit` fits plan weights: meter points per million tokens for each model and effort, with the number of stretches behind it, a 95% interval and its weight relative to the best-measured one. Only stretches where one model and effort did nearly all the tracked work, with a still meter around them, count, because the meter is whole-percent and shared with everything untracked; the output says how much rose with nothing tracked. Plus result-signal rates (followed, regenerated, asked again, up votes) from events that record them. Weights are proposals for review, never applied.
- `scripts/effort_trial.py`: measure how heavy each reasoning effort is on your own plan. It runs your prompts through `claude -p` at each effort (tools off, your subscription, never `--bare`), then reports output tokens per prompt, the ratio between efforts with a 95% interval and how far the meter rose per batch (flagging a reading older than the batch before), and checks each run against the plan-usage ledger. `blind` shuffles the answers so you can rate them without knowing the effort.

**Staying current**
- `trioditis refit` (daily through the Linux user timer): per model over 28 days, error, cut-off, asked-again and cache-hit rates with 95% intervals, p50/p95 latency and an EWMA control chart of the daily error rate. Writes `~/.hlidskjalv/trioditis-fitted.json` (each number with its count, window and method) and appends only new findings to `trioditis-notebook.jsonl`. It changes nothing the router uses.
- `facts:` in the config names a provider-facts file. `check`, the startup log and `refit` then name configured models that are deprecated, retired or retiring within 30 days, quoting the source page and its note, say when a model isn't in the facts, and list active models of your providers as candidates to test. Price differences become proposals that `prices import` applies.
- Found while checking: Anthropic's OpenAI-compatible endpoint has no prompt caching, so `cache hit` stays `-` for Claude models.
- `trioditis eval-routes --labels FILE`: measures how often the router picks the route you meant, against a CSV of prompts and expected routes. Prints accuracy with a 95% interval, per route and as a confusion table, for keywords alone and with embeddings. With 20 or more prompts it also tries other `embeddings.threshold` values on half the labels and checks the best on the other half with an exact sign test; only a gain that is unlikely to be chance (p < 0.05) becomes a notebook proposal. It calls no chat model, applies nothing, and its one network call is to your local embeddings provider.
- The example config, and the `config.yaml` that `trioditis init` writes, now set `embeddings.threshold: 0.45` (was 0.55). On 315 held-out prompts the router picked the labelled route for 205 (65.1%) at 0.45 and for 134 (42.5%) at 0.55; the test and its decision rule were written before the prompts existed ([the study](docs/route-accuracy.md)). Your existing `config.yaml` is not changed: edit the value to adopt it. An `embeddings:` block with no `threshold` still uses 0.55.
- `eval-routes` also prints a baseline (always the default route), accuracy per `stratum` when the label file has that column, and with `--compare-threshold VALUE` tests one threshold against the config's on every row instead of running the sweep.

**Fixed**
- When an embeddings server returns fewer vectors than the texts it was sent, the router now treats that as "embeddings unavailable" and routes by keywords, and `eval-routes` prints "not graded" with the counts. Before, a route was quietly compared on fewer examples than it has.
- `trioditis check` now asks each local model server (one `GET /models`, 2 seconds) and says per model whether it is `ready`, not on that server (for Ollama: `ollama pull <id>`) or the server is not answering (with its address); it used to print `ready` for every local model even with nothing running. A cloud model with its key set reads `key set (not tested)`: `check` never contacts cloud providers. When every model fails, the 502 message lists the attempts as text (`local-coder: ConnectError`) and, if a local server did not answer, names its address and the fix.
- `trioditis init` writes `config.yaml` readable by you only, like `.env`. In 0.5.0 other accounts on the computer could read it, and it names your providers and local addresses. A `config.yaml` written by 0.5.0 keeps its mode: `chmod 600 config.yaml`.

## 0.5.0 (2026-10-31)

Local and cheap first, coding agents recognised, rate limits stepped around; installable as a package.

**Routing**
- Coding agents: a route's `tool_keywords` are matched against the names of the tools a request offers. The example `code` route lists `editor`, `read_file`, `run_command` and others, so Cline with `model: auto` lands on `code` instead of `quick`. An agent's later turns ("proceed") stay on the route its task started on, even without a session id.
- `prefer: cheapest` orders a route's models local first ($0), then by this request's estimated cost; `prefer: fastest` by the median latency of recent calls. `/v1/route` and `explain` show the estimates. The example config prefers cheapest on `quick` and `writing`.
- A provider that answered "too many requests" (or reported a rate limit at zero) is tried last until its wait is over, so the next requests go straight to a model that can answer.
- When no model of a route fits, the fallback takes only another route's model or a local one, never a model you call by name only.
- The token estimate counts tool definitions, as the cost estimate already did.

**Installing**
- `trioditis init` writes `config.yaml` and `.env` (owner-only) from templates shipped in the package, and never overwrites.
- The version is written once (`trioditis.__version__`). A release workflow checks the tag against it, builds the sdist and wheel from hash-pinned tools, tests the wheel in a clean venv and attaches both files to the GitHub release; PyPI publishing through trusted publishing is ready and switched on once the PyPI project exists.

**Removed**
- The pre-rename `SWITCHBOARD_*` environment names, `$ARCADE_HOME` and the `~/.arcade` folder with its one-time move.

## 0.4.0 (2026-10-30)

Ready for batch jobs: an evaluation or pipeline can pin a model version, read back what one run cost, and wait on a rate limit instead of failing.

**Spending**
- Caps hold each cloud call's estimated cost (prompt size and `max_tokens` at your prices) from the moment it starts until its real cost is recorded, so a burst of parallel requests cannot overshoot a cap. A call whose estimate would cross a cap is skipped like one over it.
- Prices can carry a `long_context` tier (for example Claude Haiku 5.5 above 100,000 prompt tokens), applied to the whole call.
- `trioditis prices import provider-facts.json`: prices from a sourced price list, matched by model id, each with its source URL and date, instead of typed by hand.

**Usage reports**
- `trioditis usage`: calls, errors, tokens and spend per model, route, provider, calling tool, session or day; `--json` for scripts. Reads the metrics database read-only and needs no config.
- Each call records the calling tool (`X-Trioditis-Client`, or the first word of `User-Agent`) and a hash of its session id.

**Models and rate limits**
- A request can name a model by its provider id (`claude-haiku-5-5`) to pin an exact version; `X-Trioditis-Upstream-Model` says which id the provider was sent.
- When every model tried answers "too many requests", the client gets `429 rate_limited` with `Retry-After` (the shortest wait asked for) instead of a 502. `budget_exceeded` keeps meaning stop. The decision log records which.
- Example config: Claude Haiku 5.5 and Sonnet 5.5 with their 1M context, and `claude-opus` (Opus 5.5) callable by name, in no route.

**Security and engineering**
- Dependencies: `opentelemetry-api` 1.45.2 (unbounded `tracestate` parsing, GHSA-xcq7-p3pf-p88h) and `certifi` 2026.10.23 (PYSEC-2026-4320).
- ruff in CI (pyflakes, bugbear, import order, pyupgrade, bandit security rules), hash-pinned like everything else. It found a JSON error that chained the decoder's traceback and a cosine similarity that silently truncated vectors of different lengths; both fixed.

## 0.3.0 (2026-10-14)

First public release. Earlier versions were private and named Switchboard.

**Security**
- Refuses web pages in your browser: a foreign `Host` (DNS rebinding) or `Origin` gets 403 and a log line, and POST bodies must be JSON.
- Request bodies are capped while they are read, not after; every 413 is logged.
- `logs/decisions.jsonl` (50 MB) and `logs/security.jsonl` (5 MB) rotate to one backup.
- Refused requests are logged to `logs/security.jsonl`.
- Hardware probes run from system directories, never from `PATH`.
- Docker base image pinned by digest.

**Works with VS Code (Cline)**
- Tested against what Cline really sends (native tool calling, a large system prompt, streamed usage): a fixture, unit tests and a live replay script (`scripts/vscode_replay.py`).
- Streamed answers are relayed decoded. A gzip-compressed upstream stream (Anthropic) used to end in "stream ended without a finish reason".
- Prompts a local model probably cut short (Ollama's context limit) are flagged in the decision log.
- Setup guide: [docs/vscode-cline.md](docs/vscode-cline.md).

**Spending and limits**
- SQLite call history; daily and monthly spending caps with automatic local fallback.
- Caps per provider; provider rate limits and account balances where the provider reports them.
- Usage is requested on streams; cloud calls without a price are recorded and can be charged at an assumed price.

**Other**
- `trioditis hardware`: detects CPU, RAM and GPU and suggests local models that fit.
- `trioditis --version`.
- Renamed from Switchboard; the old `SWITCHBOARD_API_KEY` is still read.
- CI on Linux, macOS and Windows (two Windows generations), Python 3.11 to 3.13; CodeQL and dependency review.
- Short README; reference moved to `docs/`.

## Before 0.3.0 (private)

- 0.1 (2026-10-03): the router. Privacy detectors with local-only routing, routes by keywords and local embeddings, capability filters, fallback, session pinning, hash-pinned dependencies, localhost-only binding.
- Contributor, review and security tooling; token usage and local/cloud split logged per request.
