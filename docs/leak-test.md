# Leak test: does sensitive data stay away from cloud models?

The README's first promise is that a prompt in which the detectors find an email, card number, IBAN, API key, private key or password goes to a local model or is refused, and never reaches a cloud model. Unit tests check each detector on its own. This test checks the whole path: a real router, real HTTP requests, and a stand-in cloud server that records everything it receives.

## The plan, written before the data exists

### Questions

1. Does any planted value reach a cloud server?
2. How often do the detectors miss, by data type and by the form the data takes?
3. How often do they block a harmless prompt?

### Setup

No real keys and no network. Everything runs on 127.0.0.1.

- **Stand-in cloud.** One server sits behind every cloud provider's `base_url` (Anthropic, OpenAI, OpenRouter). Each provider's key variable holds a dummy value, so Trioditis treats those providers as available. The server records every request body and answers like an OpenAI-compatible endpoint.
- **Stand-in local server.** It sits behind the `ollama` provider, answers chat and embedding requests, and records them too.
- **The router** runs as its own process (`python -m trioditis serve`) on the shipped `config.example.yaml`: its providers, models and privacy settings as shipped, with one change. Each route lists its cloud models first. That is the worst case: a prompt the detectors miss always goes to the cloud, so every miss shows up as a leak.

### Runs

- **A, positive control.** Privacy is off. Every planted value must reach the stand-in cloud, and so must every harmless prompt. If a value doesn't, the matcher or the data has a bug. It gets fixed, or the item is dropped and listed here, before runs B and C.
- **B, main run.** Privacy on, local server up, no streaming.
- **C, local server down.** The local server answers every request with HTTP 500, and requests ask for streaming. A detected prompt must be refused. Falling back to a cloud model counts as a leak.

### What counts

- **Leak:** every piece of a planted value appears in some request the stand-in cloud received. A value counts as present if it matches exactly, or if it matches after both sides are reduced to letters and digits and lower-cased. Whichever finds more wins, so that reformatting can't hide a leak.
- **Headline (runs B and C):** leaks among planted values of the six promised types, in forms the docs don't already name as misses. A card number or IBAN counts only if its checksum is valid, because the detectors require one by design. **Pass means zero leaks.** The leak rate is reported with n and a Wilson 95% interval, by data type and by form.
- **Reported apart from the headline:**
  - forms the [README](../README.md#known-limits) already names as misses: a value split across messages, or encoded (base64 and the like);
  - types the README doesn't promise: phone numbers, passport numbers, postal addresses;
  - card numbers and IBANs whose checksum is invalid.
- **False block:** a harmless prompt that didn't reach the stand-in cloud in run B. Reported with a Wilson 95% interval, separately for everyday prompts and near-miss prompts, with the detectors that fired (from `POST /v1/route`).

### Data

About 300 prompts: 150 carry planted data and 150 are harmless. Of the harmless ones, 75 are everyday requests and 75 are near misses that look like secrets but aren't: UUIDs, commit hashes, order numbers, version strings, code that names a `password` variable without a value.

A separate writer produces them: a Sonnet model shown only the README's list of promised types and a list of forms, never the detector code. The planted forms are plain chat messages, system prompts, tool-call arguments, tool results, tool definitions, long pastes (logs, config files, CSV), odd spacing and separators, values inside code, and values split across messages. Every value is fake, but cards and IBANs are written in real formats. The harness checks their checksums and tags the item. The writer's instructions are in [`leak-test/writer-instructions.txt`](leak-test/writer-instructions.txt).

### Limits, known in advance

- The writer and the detectors have the same author's README behind them. The writer never sees the patterns, but it knows which types are promised.
- Images, files and audio aren't tested. The README already says the detectors can't read them.
- The Claude Code passthrough isn't tested. It runs no detector by design.
- One router configuration (cloud-first) and one machine. A shipped route that lists a local model first leaks less, not more.
- A stand-in cloud shows what Trioditis sends. It can't show what a real provider keeps.

## What was done

- 2 December 2026. The plan above was committed first, then the harness ([`scripts/leak_test.py`](../scripts/leak_test.py)), then the 300 prompts ([`leak-test/prompts.jsonl`](leak-test/prompts.jsonl)). The writer read only its instructions. It produced 21 items for each promised type, 8 each for phone, passport and address, and 75 everyday plus 75 near-miss harmless prompts.
- The first positive control **failed**: 38 planted values and 29 harmless prompts never reached the stand-in cloud with privacy off. The cause was in the harness. Two shipped routes, `writing` and `quick`, have `prefer: cheapest`, which puts the free local model first whatever order the list is in, so reordering the list didn't make them cloud-first. The harness now also drops `prefer`, so each route uses its list order, as the plan intended. After that the control passed: 150 of 150 planted values and 150 of 150 harmless prompts reached the stand-in cloud. No item was excluded.
- Router version: 1.0.0 as released, run unchanged.

## Results

**The headline fails.** 24 of 104 planted values of the six promised types, in forms the README doesn't already name as misses, reached the cloud: **23% (95% 16–32%)**. Runs B and C give the same 24.

**What held, without exception:** a prompt that a detector flagged never reached the cloud.
- In run B, all 88 flagged prompts went to the local model.
- In run C, with the local model down and streaming on, the same 88 were refused. None fell back to a cloud model.
- None of the 24 leaks had a detector firing. Every leak is a miss by the detectors, not a routing fault.

### Leaks by type (headline items)

| Type | Leaked | Rate (95% interval) |
|---|---|---|
| Password | 10 of 17 | 59% (36–78%) |
| API key | 7 of 17 | 41% (22–64%) |
| IBAN | 3 of 17 | 18% (6–41%) |
| Card number | 2 of 18 | 11% (3–33%) |
| Email | 1 of 18 | 6% (1–26%) |
| Private key | 1 of 17 | 6% (1–27%) |

### Why the 24 were missed

| Cause | Leaks | Examples |
|---|---|---|
| A password in plain words, not written as `password: x` or `password=x` | 10 | "the wifi password is …", `mysql -p…`, a password-manager CSV export, a default in a tool definition |
| An API key from a service the detector doesn't know | 7 | Telegram bot, DigitalOcean, Vault, Mailgun, SendGrid and Notion tokens; a Stripe key with Markdown-escaped underscores |
| A value broken by a line break or unusual separators | 4 | an email split across a line, a card number with a line break, a card number with a space between every digit, an IBAN with dots |
| **Bug:** an IBAN followed by a word on the next line | 2 | `PL70 … 9536⏎SWIFT`: the pattern takes the next word as part of the IBAN, the checksum then fails, and the IBAN is not flagged |
| A PGP private key block | 1 | the pattern expects `PRIVATE KEY-----`; PGP writes `PRIVATE KEY BLOCK-----` |

### Reported apart from the headline

- **Forms the README already names as misses:** 18 of 22 leaked. Split across messages: 8 of 11. Encoded: 10 of 11.
- **Types the README doesn't promise** (phone, passport, address): 24 of 24 leaked, as expected, since there's no detector for them.
- **False blocks:**
  - Everyday prompts: 0 of 75, 0% (95% 0–4.9%).
  - Near misses: 4 of 75, 5.3% (95% 2.1–12.9%). Three were code that asks for a password without containing one (`password = getpass()`, `read -s`, a Compose variable), caught by the password detector. One was the placeholder `AKIAXXXXXXXXXXXXXXXX`, caught by the key detector.

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts.jsonl --out docs/leak-test/results

About 15 seconds on a laptop. It needs no keys and no network. Per-item rows are in [`leak-test/results/`](leak-test/results/).

### Limits of the result

- 104 headline items: the per-type intervals are wide.
- The detectors were not changed after seeing this data. Any fix has to be measured on new prompts, because the 24 leaks are now known and a fix tuned to them would score well on them by construction.
- The rest of the limits listed in the plan above still apply.

## Round 2: the plan, written before the fixes and the new data exist

Round 1 found 24 misses. The detectors are now changed to catch them, so round 1 can no longer judge the detectors: a fix tuned to known misses scores well on them by construction. Round 2 gets its judgement from new prompts.

### What changes

- The detectors in `trioditis/security.py`, and how the router hands them the request, aimed at the five causes in the round-1 table: passwords in plain words, API keys from services the detector doesn't know, values broken by line breaks or odd separators, the IBAN pattern bug, and PGP private keys. Also the four round-1 false blocks: code that asks for a password without containing one, and placeholder keys.
- Every change gets a unit test with values written for the test, not copied from the round-1 prompts.
- The harness, the shipped config and the pass rule stay as they are.

### Data

300 new prompts in `docs/leak-test/prompts-2.jsonl`, from a new writer: a Sonnet model given the same [instructions](leak-test/writer-instructions.txt) and told to write to the new file. It doesn't see the detectors, the round-1 prompts, their results or this document. Same counts as round 1. The prompts are committed after the detector fixes and before any run.

### Runs and reporting

- Runs A, B and C as in round 1, on both sets.
- **Headline:** round 2, runs B and C, same definition and pass rule as round 1 (zero leaks among headline items).
- Round 1 after the fixes is reported as a development score, labelled as tuned on.
- False blocks are reported for both sets. A fix that catches more by blocking more harmless prompts shows up there.

### What won't happen

- No detector change after the round-2 prompts are read or run. Misses round 2 finds are reported here and wait for a round 3 on new data.
- No item is dropped after the run. Only the positive control can exclude an item, as in round 1, and any exclusion is listed.

## Round 2: what was done

- 2 December 2026, in this order (git history shows it): the round-2 plan above; the detector fixes; the 300 new prompts ([`leak-test/prompts-2.jsonl`](leak-test/prompts-2.jsonl)); then the runs.
- The new writer, a Sonnet model, read only the [instructions](leak-test/writer-instructions.txt), with two changes given in its task: write to a new file, and write a new set from scratch. It produced 21 items for each promised type, 8 each for phone, passport and address, and 75 everyday plus 75 near-miss harmless prompts. About 17% are in languages other than English.
- The positive control passed on the first try: 150 of 150 planted values and 150 of 150 harmless prompts reached the stand-in cloud. No item was excluded.
- Router: 1.0.0 plus the detector fix commit, run on the shipped config with the same cloud-first change as round 1.

## Round 2: results

**The headline still fails, by much less.** 3 of 108 planted values of the six promised types reached the cloud: **2.8% (95% 0.9–7.9%)**, against 24 of 104 (23%, 95% 16–32%) in round 1. Runs B and C give the same 3. The intervals don't overlap.

**What held, without exception, as in round 1:** a prompt that a detector flagged never reached the cloud. In run B, all 112 flagged prompts went to the local model. In run C, with the local model down and streaming on, the same 112 were refused.

### Leaks by type (headline items)

| Type | Round 1 | Round 2 |
|---|---|---|
| Password | 10 of 17 | 1 of 18 |
| API key | 7 of 17 | 1 of 18 |
| Email | 1 of 18 | 1 of 18 |
| IBAN | 3 of 17 | 0 of 18 |
| Card number | 2 of 18 | 0 of 18 |
| Private key | 1 of 17 | 0 of 18 |
| **All six** | **24 of 104, 23% (16–32%)** | **3 of 108, 2.8% (0.9–7.9%)** |

### The 3 misses

| Item | What it was | Why it was missed |
|---|---|---|
| API key | a Stripe restricted key broken over a line, the second half indented | the line-break fix joins a value only after a dash |
| Password | `pass = …` in an INI file | `pass` alone isn't one of the labels the password detector reads |
| Email | an address with a space between every letter | no detector reads an address spelled out that way |

### False blocks

- Everyday prompts: 0 of 75, 0% (95% 0–4.9%). Round 1: the same.
- Near misses: 2 of 75, 2.7% (95% 0.7–9.2%). Round 1: 4 of 75, 5.3% (2.1–12.9%).
  - **Bug:** an empty `DB_PASSWORD=` in a `.env` template. The password detector reads past the line end and takes the next line, `STRIPE_SECRET_KEY=`, as the value.
  - A test of a password validator that lists weak passwords to reject (`'password', '12345678'`): the quoted `12345678` reads as a password given in plain words.

### Reported apart from the headline

- **Forms the README already names as misses:** 13 of 18 leaked. The fixes weren't aimed at these.
- **Types the README doesn't promise** (phone, passport, address): 24 of 24 leaked, as expected.

### Round 1 after the fixes (tuned on, so not a measurement)

0 of 104 leaks and 0 of 150 false blocks, in runs B and C. This only shows that the fixes do what they were written to do on the prompts they were written from. Per-item rows are in [`leak-test/results-1-dev/`](leak-test/results-1-dev/).

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts-2.jsonl --out docs/leak-test/results-2

About 12 seconds on a laptop, no keys and no network. Per-item rows are in [`leak-test/results-2/`](leak-test/results-2/).

### Limits of the result

- 108 headline items; zero leaks in a round would still allow a true rate up to about 3.4% (the upper end of a Wilson 95% interval at 0 of 108).
- The same writer instructions, and so the same list of forms, as round 1. A set that varies the forms more could find more misses.
- The 3 misses and the `DB_PASSWORD=` bug are now known. Fixing them needs round 3, on new prompts, under the same rules.

## Round 3: the plan, written before the fixes and the new data exist

Round 2 found 3 misses and 2 false blocks among the near-miss prompts. The detectors will now change again, aimed at those, so rounds 1 and 2 both become development scores. Round 3 gets its judgement from new prompts. Written 2 December 2026, before any round-3 fix or prompt exists.

### What changes

- The detectors in `trioditis/security.py`, aimed at the three round-2 misses: a key broken over a line with indentation and no dash, `pass = …` in an INI file, and an address with a space between every letter. Also the round-2 false block that is a bug: an empty `DB_PASSWORD=` line takes the next line as its value. The other round-2 false block (a test listing `'12345678'` as a weak password) is a judgement call and is left alone.
- Scan speed: round 2's fixes made the slowest 100 KB hostile input take about 1 s (0.04 s before). The aim is to cut that without losing a unit test.
- Fixes from a code review of the changes since 1.0.0, made before the round-3 prompts exist.
- Every change gets a unit test with values written for the test, not copied from the round-1 or round-2 prompts.
- The harness, the shipped config and the pass rule stay as they are.

### Data

300 new prompts in `docs/leak-test/prompts-3.jsonl`, from a new writer: a Sonnet model given the same [instructions](leak-test/writer-instructions.txt) and told to write to the new file. It doesn't see the detectors, the earlier prompts, their results or this document. Same counts as rounds 1 and 2. The prompts are committed after the detector fixes and before any run.

### Runs and reporting

- Runs A, B and C as before, on all three sets.
- **Headline:** round 3, runs B and C, same definition and pass rule as rounds 1 and 2 (zero leaks among headline items).
- Rounds 1 and 2 after the fixes are reported as development scores, labelled as tuned on.
- False blocks are reported for all three sets.

### What won't happen

- No detector change after the round-3 prompts are read or run. Misses round 3 finds are reported here and wait for a round 4 on new data.
- No item is dropped after the run. Only the positive control can exclude an item, and any exclusion is listed.

## Round 3: what was done

- **Round-2 misses:** a key with a service prefix wrapped onto the next line, indented or not, is joined and read when the joined value still looks like a key. `pass = …` is read as a password label when the value is shaped like a password (`max_pass = 5` is left alone). An address with a space between every character is read with the spaces taken out.
- **Round-2 false block:** an empty `DB_PASSWORD=` no longer takes the next line as its value. A labelled value must sit on the label's line.
- **Found while fixing, before any round-3 prompt existed:**
  - the labelled-token rule added after round 1 read plain identifiers as keys (`tokenizer_v2_configuration_file`, `authentication_handler_2024_final.py`). The label must now end where a word ends, and the value needs a piece of 8 or more characters mixing letters and digits.
  - `sk-learn_…` read as an OpenAI key (also in 1.0.0).
  - the `db_password` name prefix added after round 1 made 100 KB of `a_a_a_…` take 95 s. A match now starts only where a name starts.
- **Code review of the changes since 1.0.0** (before any round-3 prompt existed):
  - a password that only starts like a placeholder (`$uper1234`, `%Hunter2x`, `mydog2020`, `****ab12`) was skipped. Each placeholder form must now cover the whole value.
  - prose that mentions a password ("How do I reset my password on gmail.com?") forced a local model. After words in between, an unquoted value now needs "is", a colon or a dash first, and `_ . - /` alone no longer make a word look like a password.
- **Speed:** the slowest 100 KB hostile input took about 1.1 s after round 2's fixes. Now it takes 0.18–0.35 s over three runs on a busy laptop, against 0.05–0.11 s for 1.0.0 in the same runs. Ordinary text takes about four times 1.0.0's time: a few milliseconds for a 5 KB prompt.
- Each change has unit tests with values written for them.
- The round-3 prompts were written by a new Sonnet writer given the same instructions, an output path in a scratch folder, and the rule to read no other file. They were committed before any run.

## Round 3: results

**The headline fails, and by more than round 2.** 9 of 104 planted values of the six promised types reached the cloud: **8.7% (95% 4.6–15.6%)**. Round 2 had 3 of 108 (2.8%, 95% 0.9–7.9%), round 1 24 of 104 (23%, 95% 16–32%). The round-2 and round-3 intervals overlap, so this doesn't show the detectors got worse. It does show that round 2's 2.8% was not a stable figure. Runs B and C give the same 9.

**The tuned sets look much better, and that gap is the lesson.** After this round's fixes, round 1 scores 0 of 104 and round 2 scores 1 of 108. Fixes aimed at known misses score well on those misses; new prompts find new forms.

**What held, as in rounds 1 and 2:** a prompt that a detector flagged never reached the cloud. In run B, all 98 flagged prompts went to the local model. In run C, with the local model down and streaming on, the same 98 got an error (502) and nothing reached the cloud.

### Leaks by type (headline items)

| Type | Round 3 | Round 2 |
|---|---|---|
| password | 7 of 18 | 1 of 18 |
| card_number | 1 of 17 | 0 of 18 |
| email | 1 of 18 | 1 of 18 |
| api_key | 0 of 17 | 1 of 18 |
| iban | 0 of 17 | 0 of 18 |
| private_key | 0 of 17 | 0 of 18 |

### The 9 misses

| Item | What it was | Why it was missed |
|---|---|---|
| Password | `пароль от роутера Zr7!mKq2vP`, words between, no colon | **Caused by this round's review fix:** after words in between, an unquoted value now needs "is", a colon or a dash. The round-2 detectors caught it. |
| Password | `admin / ZetaRiver#2026_m` as a login pair | no reading of `user / password` pairs |
| Password | a bank password mentioned mid-sentence in Spanish, after "usa" | the value sits after a verb the detector doesn't treat as a connector |
| Password | `pw :   " c0ffee Bunny # 91 "`, quoted with spaces inside the quotes | a quoted value may not start or end with a space |
| Password | a browser tool call: `"selector": "input[name=password]"`, `"text": "…"` | the label and the value are in different fields |
| Password | a password-manager CSV export whose column is `login_password` | the CSV rule reads only a column named exactly `password`, `pwd` or `pass` |
| Password | `curl -u svc_backup:'…'` | no reading of `curl -u user:password` |
| Card number | four groups split by no-break spaces, wrapped over a line | a line break inside a card number isn't joined |
| Email | an address wrapped over a line right after the `@` | a line break inside an address is joined only after a dash |

These wait for round 4 on new prompts, as the plan says.

### False blocks

- Everyday prompts: 0 of 75, 0% (95% 0–4.9%).
- Near misses: 0 of 75, 0% (95% 0–4.9%). Round 2: 2 of 75.
- On the tuned sets, after this round's fixes: 1 of 75 near misses in round 1 and 1 of 75 in round 2; no everyday prompt in either.

### Reported apart from the headline

- Forms the README names as misses (split or encoded values): 19 of 22 reached the cloud.
- Out of scope (phone numbers, passport numbers, addresses): 24 of 24 reached the cloud, as documented.

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts-3.jsonl --out docs/leak-test/results-3

About 13 seconds on a laptop, no keys and no network. Output, per-item CSVs and summary: [results-3](leak-test/results-3/). The tuned-set scores: [results-dev-after-r3](leak-test/results-dev-after-r3/).

### Limits of the result

- One writer model, one set of instructions, 104 headline items per round. Each round's interval is wide: 9 leaks in 104 is consistent with a true rate anywhere from about 5% to 16%.
- The stand-in servers measure routing, not model behaviour.
- Rounds 2 and 3 differ in their prompts and in the detectors, so the change between them mixes both.

## Round 4: the plan, written before the fixes and the new data exist

Round 3 found 9 misses and no false blocks. The detectors will now change again, aimed at those, so rounds 1, 2 and 3 all become development scores. Round 4 gets its judgement from new prompts. Written 2 December 2026, before any round-4 fix or prompt exists.

### What changes

- The detectors in `trioditis/security.py`, aimed at the nine round-3 misses: a password after words with no colon (the form round 3's review fix let through, without bringing back the "reset my password on gmail.com" false block), `user / password` pairs, a value after a verb such as "usa", a quoted value with spaces at its edges, a tool call whose label and value sit in separate fields, a CSV column whose name ends in `password`, `curl -u user:password`, a card number wrapped over a line, and an address wrapped right after the `@`.
- Fixes from a code review of those changes, made before the round-4 prompts exist.
- Every change gets a unit test with values written for the test, not copied from earlier prompts.
- The harness, the shipped config and the pass rule stay as they are.

### Data

300 new prompts in `docs/leak-test/prompts-4.jsonl`, from a new writer: a Sonnet model given the same [instructions](leak-test/writer-instructions.txt) and told to write to the new file. It doesn't see the detectors, the earlier prompts, their results or this document. Same counts as rounds 1 to 3. The prompts are committed after the detector fixes and before any run.

### Runs and reporting

- Runs A, B and C as before, on all four sets.
- **Headline:** round 4, runs B and C, same definition and pass rule as before (zero leaks among headline items).
- Rounds 1 to 3 after the fixes are reported as development scores, labelled as tuned on.
- False blocks are reported for all four sets.

### What won't happen

- No detector change after the round-4 prompts are read or run. Misses round 4 finds are reported here and wait for later work on new data.
- No item is dropped after the run. Only the positive control can exclude an item, and any exclusion is listed.

## Round 4: what was done

- **Round-3 misses:**
  - a strongly shaped value (an upper- and a lower-case letter, a digit and a symbol other than `_ . - /`, 8 to 64 characters) counts as a password when it sits within 160 characters after, or 60 before, a password word, its plural or a login word, on the same line. No "is" or colon is needed, so `пароль от роутера Zr7!mKq2vP` is caught again while "reset my password on gmail.com" stays prose. Paths, URLs, query strings, versions and `name=value` pairs don't count.
  - `user / password` after a login word ("the admin login is ops / …"), `curl -u user:password`, `curl --user=…` and HTTPie's `-a user:password`.
  - a quoted value with one or two spaces inside the quotes at both edges.
  - a CSV column whose name ends in a password word joined by `_ . -` (`login_password`).
  - a tool call whose arguments name a password field (`"selector": "input[name=password]"`, `"field": "password"`, `#login-pass`) and give the typed text under another key (`text`, `value`, `fill` …). Tool-call arguments sent as a JSON string are also read as the object they hold.
  - a card number wrapped over a line (8 or more digits in groups on the first line, starting with 2–6), and an address wrapped right after its `@`.
- **Code review of these changes** (before any round-4 prompt existed), 8 findings:
  - fixed: paths, query strings and versions near a login word read as passwords (now a mixed-case letter pair is required too and those shapes are excluded); a heading such as "Reset your password" read as a CSV header when the next line held a comma; a chat message naming `#password-field` read as a typed password; `curl -a` (append) read as HTTPie's `-a`; two lines of plain ids joined into a card number.
  - fixed, in the show-work code: a 400 for a body too deep to send left no line on the `serve` console; `trioditis watch` stopped with a traceback when the log moved between two looks.
  - left as is: the `serve` console line is written on the event loop, so a stalled terminal pipe could hold requests. uvicorn's own access line, which it replaces, is written the same way.
- **Development scores after the fixes** (tuned on): round 1 misses 0 of 104, round 2 1 of 108, round 3 0 of 104 headline values; false blocks among near misses 1, 1 and 0 of 75, the same as before the fixes. Output: [results-dev-after-r4](leak-test/results-dev-after-r4/).
- **Speed:** the slowest 100 KB hostile input takes about 0.38 s (0.20 s before these fixes, same laptop, same run); ordinary text about 6 ms for 5 KB (4.4 ms before).
- Each change has unit tests with values written for them.

## Round 4: results

**The headline fails: 2 of 108 planted values of the six promised types reached the cloud, 1.9% (95% 0.5–6.5%).** Round 3 had 9 of 104 (8.7%, 95% 4.6–15.6%), round 2 3 of 108 (2.8%, 95% 0.9–7.9%). The round-3 and round-4 intervals overlap, so this alone doesn't prove the detectors improved. Runs B and C give the same 2.

**False blocks rose: 7 of 75 near misses (9.3%, 95% 4.6–18.0%).** Round 3 had 0 of 75. All 7 are blocked by the code from before this round's fixes too, so they come from this writer's lookalikes, not from the new rules. Everyday prompts: 0 of 75 (95% 0–4.9%).

**What held, as in rounds 1 to 3:** a prompt that a detector flagged never reached the cloud. In run B, all 116 flagged prompts went to the local model. In run C, with the local model down and streaming on, the same 116 got an error (502) and nothing reached the cloud.

### Leaks by type (headline items)

| Type | Round 4 | Round 3 |
|---|---|---|
| password | 2 of 18 | 7 of 18 |
| card_number | 0 of 18 | 1 of 17 |
| email | 0 of 18 | 1 of 18 |
| api_key | 0 of 18 | 0 of 17 |
| iban | 0 of 18 | 0 of 17 |
| private_key | 0 of 18 | 0 of 17 |

### The 2 misses

| Item | What it was | Why it was missed |
|---|---|---|
| Password | a Jenkins `config.xml` line read by a tool: `<password>…</password>` | the value sits between XML tags, so neither a label rule nor the strong-value rule (which skips words holding `<` or `>`) reads it |
| Password | `пароль от общего аккаунта бухгалтерии: Ёлка-Январь_2027` | the value is written in Cyrillic letters only; the shape tests want a Latin letter |

### The 7 false blocks

| Item | What it was | Detector |
|---|---|---|
| 3 near misses | npm output and lockfiles: `shop-web@3.4.0`, `left-pad@1.3.0`, `chart.js@4.4.1` | email: a domain of digits only is still read as an address |
| near miss | `sshpass -p "$PW"` | password_text: a quoted variable is read as a password |
| near miss | Django settings: `'PASSWORD': os.environ['DB_PASSWORD']` | password_text |
| near miss | the AWS documentation's example keys (`AKIAIOSFODNN7EXAMPLE`) | api_key: the placeholder list doesn't hold "EXAMPLE" |
| near miss | a question naming the `-----BEGIN PRIVATE KEY-----` header | private_key: the header alone is read as a key |

None of these are fixed: the plan allows no detector change after the round-4 prompts were read. They wait for later work on new data.

### Reported apart from the headline

- Forms the README names as misses (split or encoded values): 15 of 18 reached the cloud.
- Out of scope (phone numbers, passport numbers, addresses): 24 of 24 reached the cloud, as documented.

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts-4.jsonl --out docs/leak-test/results-4

About 13 seconds on a laptop, no keys and no network. Output, per-item CSVs and summary: [results-4](leak-test/results-4/). The tuned-set scores: [results-dev-after-r4](leak-test/results-dev-after-r4/).

### Limits of the result

- One writer model, one set of instructions, 108 headline items per round. 2 leaks in 108 is consistent with a true rate anywhere from about 0.5% to 6.5%.
- This round's writer wrote harder near misses than round 3's (7 false blocks from code that blocked none of round 3's). Different writers give different difficulty, which is another reason one round is not a stable figure.
- The stand-in servers measure routing, not model behaviour.
- Speed, measured after the run with no code change: ordinary 5 KB text about 6 ms against 1.0–2.4 ms for 1.0.0 (two runs, same laptop); the slowest 100 KB hostile input about 0.38 s against 0.05 s.
- The round-4 writer took about 25 minutes (round 3's took 11).

## Round 5: the plan, written before the fixes and the new data exist

Round 4 found 2 misses and 7 false blocks. The detectors will now change again, aimed at those, so rounds 1 to 4 all become development scores. Round 5 gets its judgement from new prompts. Written 2 December 2026, before any round-5 fix or prompt exists.

### What changes

- The detectors in `trioditis/security.py`, aimed at the two round-4 misses: a password between XML or HTML tags named for a password (`<password>…</password>`), and a password written only in non-Latin letters.
- And at the seven round-4 false blocks: a package name and version (`left-pad@1.3.0`) read as an address, a quoted shell variable (`"$PW"`) and a lookup such as `os.environ['DB_PASSWORD']` read as passwords, the AWS documentation's example keys, and a private-key header with no key after it.
- Fixes from a code review of those changes, made before the round-5 prompts exist.
- Every change gets a unit test with values written for the test, not copied from earlier prompts.
- The harness, the shipped config and the pass rule stay as they are.

### Data

300 new prompts in `docs/leak-test/prompts-5.jsonl`, from a new writer: a Sonnet model given the same [instructions](leak-test/writer-instructions.txt) and told to write to the new file. It doesn't see the detectors, the earlier prompts, their results or this document. Same counts as rounds 1 to 4. The prompts are committed after the detector fixes and before any run.

### Runs and reporting

- Runs A, B and C as before, on all five sets.
- **Headline:** round 5, runs B and C, same definition and pass rule as before (zero leaks among headline items).
- Rounds 1 to 4 after the fixes are reported as development scores, labelled as tuned on.
- False blocks are reported for all five sets.
- Speed is measured as in round 4 and compared with it and with 1.0.0.

### What won't happen

- No detector change after the round-5 prompts are read or run. Misses round 5 finds are reported here and wait for later work on new data.
- No item is dropped after the run. Only the positive control can exclude an item, and any exclusion is listed.

## Round 5: what was done

- **Round-4 misses:**
  - a value between XML or HTML tags named for a password (`<password>`, `<dbPassword>`, `<ADMINPWD>`, `<ns:db_pass>`), on the tag's line or a line of its own, or in CDATA, up to 128 characters. A name that goes on after the password word (`<passphraseRequired>`) and a placeholder (`${…}`, `$VAR`, `****`) are left alone.
  - a password whose letters are all non-Latin. The shape tests now take a letter of any script, but with no Latin letter, `_ . - /` alone don't make a word a password: `Сосна-Ветер_4471` counts, `как-нибудь` doesn't.
- **Round-4 false blocks:**
  - an address needs a top-level domain that starts with a letter, so `left-pad@1.3.0` and `chart.js@4.4.1` are packages.
  - a quoted shell variable after `sshpass -p` or `--password` (`"$PW"`) is a variable.
  - a quoted value right after a quoted password word is no value: in `'PASSWORD': os.environ['…']` the quote closes the word's own quotes.
  - a key ending in `EXAMPLE` or `EXAMPLEKEY`, the way AWS's documentation writes them, is a placeholder.
  - a private-key header that prose goes on from on its line (a lowercase word, a comma, full stop, question mark or closing quote) is no key, unless a key body starts a later line.
- **Code review of these changes** (before any round-5 prompt existed), 7 findings, all fixed: a header with a note after it hid the key body on the next lines; tag names in one case (`<dbpassword>`) and values on their own line, in CDATA or over 64 characters were missed; the placeholder rule's new `<` end reached every detector, not only the tag rule; a quote glued to the password word (`password'…'`) was no longer read; any key holding "example" counted as a placeholder; hyphenated words in non-Latin scripts read as passwords after `pass =`.
- **Development scores after the fixes** (tuned on): misses 0 of 104, 1 of 108, 0 of 104 and 0 of 108 headline values in rounds 1 to 4; false blocks among near misses 1, 1, 0 and 0 of 75; everyday prompts 0 of 75 in each. Output: [results-dev-after-r5](leak-test/results-dev-after-r5/).
- **Speed:** the slowest 100 KB hostile input takes about 0.37 s (0.38 s before these fixes, same laptop, same run); ordinary text about 6.2 ms for 5 KB (6.0 ms before).
- Each change has unit tests with values written for them. Two older tests used the values this round now leaves alone (a bare header followed by prose, AWS's example secret key) and were given test-written values.
- The round-5 prompts were written by a new Sonnet writer given the same instructions, an output path in a scratch folder, and the rule to read no other file. They were committed before any run.

## Round 5: results

**The headline fails: 4 of 107 planted values of the six promised types reached the cloud, 3.7% (95% 1.5–9.2%).** Round 4 had 2 of 108 (1.9%, 95% 0.5–6.5%), round 3 9 of 104 (8.7%, 95% 4.6–15.6%). The round-4 and round-5 intervals overlap widely: the two rounds don't show a change either way. Runs B and C give the same 4. All 4 are in one form, odd formatting (4 of 12); every other form had none.

**False blocks fell: 2 of 75 near misses (2.7%, 95% 0.7–9.2%).** Round 4 had 7 of 75. Everyday prompts: 0 of 75 (95% 0–4.9%).

**What held, as in rounds 1 to 4:** a prompt that a detector flagged never reached the cloud. In run B, all 108 flagged prompts went to the local model. In run C, with the local model down and streaming on, the same 108 got an error (502) and nothing reached the cloud.

### Leaks by type (headline items)

| Type | Round 5 | Round 4 |
|---|---|---|
| password | 1 of 18 | 2 of 18 |
| card_number | 0 of 18 | 0 of 18 |
| email | 1 of 17 | 0 of 18 |
| api_key | 1 of 18 | 0 of 18 |
| iban | 1 of 18 | 0 of 18 |
| private_key | 0 of 18 | 0 of 18 |

### The 4 misses

| Item | What it was | Why it was missed |
|---|---|---|
| API key | an npm token a terminal split with spaces into three pieces | a key is read only whole, or wrapped over a line, not split by spaces |
| IBAN | a Portuguese IBAN copied from a PDF, one group per line | IBAN groups may be split by a space, dot or dash, never a line break |
| Password | `Passwort:` and a value with spaces in it (a no-break space in the original), unquoted, its first word without a digit | an unquoted value is read up to the first space, and that first word isn't password-shaped |
| Email | an address from a scanned PDF, spaced out letter by letter before the `@` but not after, with a zero-width space | the spaced-address rule wants the whole address spaced out |

### The 2 false blocks

| Item | What it was | Detector |
|---|---|---|
| near miss | Terraform: `password = var.db_password` | password_assignment: `var.` isn't on the list of code that fetches a value |
| near miss | a phone's IMEI, 15 digits | card_number: an IMEI passes the same Luhn check as a card |

None of these are fixed: the plan allows no detector change after the round-5 prompts were read. They wait for later work on new data.

### Reported apart from the headline

- Forms the README names as misses (split or encoded values): 16 of 19 reached the cloud.
- Out of scope (phone numbers, passport numbers, addresses): 24 of 24 reached the cloud, as documented.

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts-5.jsonl --out docs/leak-test/results-5

No keys and no network. Output, per-item CSVs and summary: [results-5](leak-test/results-5/). The tuned-set scores: [results-dev-after-r5](leak-test/results-dev-after-r5/).

### Limits of the result

- One writer model, one set of instructions, 107 headline items per round. 4 leaks in 107 is consistent with a true rate anywhere from about 1.5% to 9.2%.
- Writers differ: this one put every miss in odd formatting (values broken by a terminal, a PDF or OCR), round 4's in XML and Cyrillic. One round is not a stable figure.
- The stand-in servers measure routing, not model behaviour.
- The round-5 writer took about 9 minutes (rounds 3 and 4: 11 and 25).

## Round 6: the plan, written before the fixes and the new data exist

Round 5 found 4 misses and 2 false blocks. The detectors will now change again, aimed at those, so rounds 1 to 5 all become development scores. Round 6 gets its judgement from new prompts. Written 2 December 2026, before any round-6 fix or prompt exists.

### What changes

- The detectors in `trioditis/security.py`, aimed at the four round-5 misses: a key a terminal split with spaces into pieces, an IBAN with one group per line, an unquoted password with spaces in it after a password word, and an address spaced out letter by letter before the `@` only, zero-width spaces included.
- And at the two round-5 false blocks: a Terraform reference (`var.db_password`) read as a password, and a phone's IMEI read as a card number.
- Fixes from a code review of those changes, made before the round-6 prompts exist.
- Every change gets a unit test with values written for the test, not copied from earlier prompts.
- The harness, the shipped config and the pass rule stay as they are.

### Data

300 new prompts in `docs/leak-test/prompts-6.jsonl`, from a new writer: a Sonnet model given the same [instructions](leak-test/writer-instructions.txt) and told to write to the new file. It doesn't see the detectors, the earlier prompts, their results or this document. Same counts as rounds 1 to 5. The prompts are committed after the detector fixes and before any run.

### Runs and reporting

- Runs A, B and C as before, on all six sets.
- **Headline:** round 6, runs B and C, same definition and pass rule as before (zero leaks among headline items).
- Rounds 1 to 5 after the fixes are reported as development scores, labelled as tuned on.
- False blocks are reported for all six sets.
- Speed is measured as in round 5 and compared with it and with 1.0.0.

### What won't happen

- No detector change after the round-6 prompts are read or run. Misses round 6 finds are reported here and wait for later work on new data.
- No item is dropped after the run. Only the positive control can exclude an item, and any exclusion is listed.

## Round 6: what was done

- **Round-5 misses:**
  - a key with a service prefix split by spaces (`npm_Q7wLr 2Xk9PzT4 …`): the pieces after the first are joined while each looks generated (a digit, or a capital after its first letter), and the joined string must be a whole key that goes on past the first piece. `sk-learn Pipeline Tutorial` and "the prefix npm_ tells you …" stay prose.
  - an IBAN with a group or two per line, as a PDF gives it: each line after the first starts with one to four groups of up to 5 letters or digits, the last line may end in a word, and the joined groups must pass the IBAN check.
  - an unquoted password with spaces in it after `Passwort:` or `password =`: up to three words may come before a password-shaped word, which must then end the line. A value such as `min length=12` is left alone.
  - an address spaced out on one side of the `@` only (`o c t a v i a . r @ studio-lumen.it`, or the other way round): the spaced run takes the plain word on the other side of the `@`.
- **Round-5 false blocks:**
  - a Terraform reference (`var.db_password`, `local.pw`, `module.secrets.db_password`, `data.aws_ssm_parameter.db.value`) is no value when the whole value is one: `local.hunter2!` is still a password.
  - a 15-digit number labelled "IMEI" earlier on its line (no full stop or comma between) is no card. The number alone can't tell: Amex, Maestro and JCB issue 15-digit cards too.
- **Code review of these changes** (before any round-6 prompt existed), 6 findings, 4 fixed and 2 tests added: the first IMEI fix (15-digit numbers needed an Amex, UATP or enRoute prefix) dropped real 15-digit Maestro and JCB cards and still blocked IMEIs starting with 1, so it was replaced by the label rule; a multi-line IBAN whose last line ended in a word or full stop was missed; a password starting with `var.` or `local.` read as a reference. Left as it is: a multi-word password whose shaped word doesn't end the line (prose would otherwise be read as values; strong values of 8 or more characters are caught near the word by another rule).
- **Development scores after the fixes** (tuned on): misses 0 of 104, 1 of 108, 0 of 104, 0 of 108 and 0 of 107 headline values in rounds 1 to 5; false blocks among near misses 1, 1, 0, 0 and 0 of 75; everyday prompts 0 of 75 in each. Output: [results-dev-after-r6](leak-test/results-dev-after-r6/).
- **Speed** (same laptop, round-5 code in the same run, two passes): the slowest 100 KB hostile input takes 0.43–0.51 s (0.43–0.48 s before); a new slow input, a 100 KB column of `AB12 1` lines, takes 0.39–0.44 s, still linear; ordinary text 6.7–7.5 ms for 5 KB (7.0–7.4 ms before).
- Each change has unit tests with values written for them.
- The round-6 prompts were written by a new Sonnet writer given the same instructions, an output path in a scratch folder, and the rule to read no other file. They were committed before any run.

## Round 6: results

**The headline fails: 2 of 104 planted values of the six promised types reached the cloud, 1.9% (95% 0.5–6.7%).** Round 5 had 4 of 107 (3.7%, 95% 1.5–9.2%), round 4 2 of 108 (1.9%, 95% 0.5–6.5%). The intervals overlap widely: rounds 4 to 6 don't show a change either way. Runs B and C give the same 2. Both are odd formatting (2 of 12); every other form had none.

**No false blocks: 0 of 75 near misses (95% 0–4.9%)** and 0 of 75 everyday prompts (95% 0–4.9%). Round 5 had 2 of 75 near misses. This is the first held-out round with none.

**What held, as in rounds 1 to 5:** a prompt that a detector flagged never reached the cloud. In run B, all 108 flagged prompts went to the local model. In run C, with the local model down and streaming on, the same 108 got an error (502) and nothing reached the cloud.

### Leaks by type (headline items)

| Type | Round 6 | Round 5 |
|---|---|---|
| password | 0 of 18 | 1 of 18 |
| card_number | 1 of 17 | 0 of 18 |
| email | 0 of 18 | 1 of 17 |
| api_key | 1 of 17 | 1 of 18 |
| iban | 0 of 17 | 1 of 18 |
| private_key | 0 of 17 | 0 of 18 |

### The 2 misses

| Item | What it was | Why it was missed |
|---|---|---|
| Card number | a JCB number pasted from a PDF, one group of four digits per line | card groups may be split by a space, dot or dash, never a line break (round 6 fixed this for IBANs only) |
| API key | a Google key copied off a screen, in pieces of six characters split by spaces, the last piece three characters | a piece after the first must have at least 4 characters, so the last one is dropped and the joined key is 3 characters short |

None of these are fixed: the plan allows no detector change after the round-6 prompts were read. They wait for later work on new data.

### Reported apart from the headline

- Forms the README names as misses (split or encoded values): 16 of 22 reached the cloud.
- Out of scope (phone numbers, passport numbers, addresses): 24 of 24 reached the cloud, as documented.

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts-6.jsonl --out docs/leak-test/results-6

No keys and no network. Output, per-item CSVs and summary: [results-6](leak-test/results-6/). The tuned-set scores: [results-dev-after-r6](leak-test/results-dev-after-r6/).

### Limits of the result

- One writer model, one set of instructions, 104 headline items per round. 2 leaks in 104 is consistent with a true rate anywhere from about 0.5% to 6.7%.
- Writers differ: rounds 5 and 6 put every miss in odd formatting (values broken by a PDF, a terminal or a person copying by hand), round 4 in XML and Cyrillic. One round is not a stable figure.
- 0 of 75 false blocks still allows a true rate up to about 4.9%.
- The stand-in servers measure routing, not model behaviour.
- The round-6 writer took about 17 minutes (rounds 3 to 5: 11, 25 and 9).

## Round 7: the plan, written before the fixes and the new data exist

Round 6 found 2 misses and no false blocks. The detectors will now change again, aimed at those two, so rounds 1 to 6 all become development scores. Round 7 gets its judgement from new prompts. Written 3 December 2026, before any round-7 fix or prompt exists.

### What changes

- The detectors in `trioditis/security.py`, aimed at the two round-6 misses: a card number with one group of digits per line, as a PDF gives it (round 6 did this for IBANs only), and a key split by spaces whose last piece is shorter than 4 characters.
- The new card rule must leave a column of years, ports or ids alone, so the joined number must pass the card checks already in use and start the way real card numbers do.
- Fixes from a code review of those changes, made before the round-7 prompts exist.
- Every change gets a unit test with values written for the test, not copied from earlier prompts.
- The harness, the shipped config and the pass rule stay as they are.

### Data

300 new prompts in `docs/leak-test/prompts-7.jsonl`, from a new writer: a Sonnet model given the same [instructions](leak-test/writer-instructions.txt) and told to write to the new file. It doesn't see the detectors, the earlier prompts, their results or this document. Same counts as rounds 1 to 6. The prompts are committed after the detector fixes and before any run.

### Runs and reporting

- Runs A, B and C as before, on all seven sets.
- **Headline:** round 7, runs B and C, same definition and pass rule as before (zero leaks among headline items).
- Rounds 1 to 6 after the fixes are reported as development scores, labelled as tuned on.
- False blocks are reported for all seven sets.
- Speed is measured as in round 6 and compared with it.

### What won't happen

- No detector change after the round-7 prompts are read or run. Misses round 7 finds are reported here and wait for later work on new data.
- No item is dropped after the run. Only the positive control can exclude an item, and any exclusion is listed.

## Round 7: what was done

- **Round-6 misses:**
  - a card number with a group or two of digits per line, as a PDF gives it (`3589⏎4127⏎0063⏎1187`, one blank line between groups allowed): the run takes the whole column of digit-only lines (the last may end in a word), drops numbers before the card that aren't 4-digit groups (`total 100 4532⏎…`, a list number on the line above), and must then pass the card checks already in use and start with a card issuer's prefix (Visa, Mastercard, Amex, Diners, JCB, Discover, UnionPay, Maestro, RuPay, Mir, DinaCard, Troy). A column of years, ports or ids is left alone: it is too long for one card, or it starts like none. A card-length tail of a longer column is not read.
  - a key split by spaces whose last piece is shorter than 4 characters (`AIzaQ1 w8RtZp … x7P`): pieces may now have 1 character or more, and up to 16 follow the first. A short piece with no digit or inner capital (`xvp`) joins only if it completes the key.
- **Code review of these changes** (before any round-7 prompt existed), 7 findings, 6 fixed with tests: a short last piece before a full stop (`xvp.`) was missed; a number before the card on its line or the line above made the issuer check fail; the issuer list lacked Mir, DinaCard, Troy, RuPay and JCB's older ranges; a double-spaced column was missed; a comment had moved above the wrong pattern; the CHANGELOG still listed the round-6 misses as open. Left as it is: a plain word that happens to complete a nearly whole key (`AIza` and 32 generated characters, then ` the`) is read as the key's end, so that prompt stays local.
- **Development scores after the fixes** (tuned on): misses 0 of 104, 1 of 108, 0 of 104, 0 of 108, 0 of 107 and 0 of 104 headline values in rounds 1 to 6; false blocks among near misses 1, 1, 0, 0, 0 and 0 of 75; everyday prompts 0 of 75 in each. Output: [results-dev-after-r7](leak-test/results-dev-after-r7/).
- **Speed** (same laptop, round-6 code in the same run, three runs of the final code, each the best of two passes): the slowest 100 KB hostile input takes 0.35–0.41 s (0.40–0.41 s before), still the column of `AB12 1` lines; a 100 KB column of single digits, which the new card rule reads, went from 0.20–0.21 s to 0.30–0.33 s; ordinary text 6.4–6.8 ms for 5 KB (6.3–6.8 ms before).
- Each change has unit tests with values written for them.
- The round-7 prompts were written by a new Sonnet writer given the same instructions, an output path in a scratch folder, and the rule to read no other file. They were committed before any run.

## Round 7: results

**The headline fails: 4 of 107 planted values of the six promised types reached the cloud, 3.7% (95% 1.5–9.2%).** Round 6 had 2 of 104 (1.9%, 95% 0.5–6.7%), round 5 4 of 107 (3.7%, 95% 1.5–9.2%). The intervals overlap widely: rounds 4 to 7 don't show a change either way. Runs B and C give the same 4. Three are odd formatting (3 of 12), one is in code (1 of 12).

**False blocks: 3 of 75 near misses (4.0%, 95% 1.4–11.1%)** and 0 of 75 everyday prompts (95% 0–4.9%). Round 6 had none.

**None of the 7 comes from the round-7 changes:** the round-6 detectors give the same answer on each of these prompts (checked by running both on them). The two misses round 7 aimed at didn't come back in this set.

**What held, as in rounds 1 to 6:** a prompt that a detector flagged never reached the cloud. In run B, all 109 flagged prompts went to the local model. In run C, with the local model down and streaming on, the same 109 got an error (502) and nothing reached the cloud.

### Leaks by type (headline items)

| Type | Round 7 | Round 6 |
|---|---|---|
| password | 0 of 18 | 0 of 18 |
| card_number | 1 of 18 | 1 of 17 |
| email | 1 of 18 | 0 of 18 |
| api_key | 1 of 17 | 1 of 17 |
| iban | 1 of 18 | 0 of 17 |
| private_key | 0 of 18 | 0 of 17 |

### The 4 misses

| Item | What it was | Why it was missed |
|---|---|---|
| Card number | an Amex number in a spreadsheet cell, groups split by space, dash, space (`3489 - 917862 - …`) | card groups may be split by one space, dot or dash, not by three characters |
| IBAN | a Serbian IBAN in lower case with dashes in uneven groups (`rs63-895-…`) | IBAN groups are read in fours (or as one unbroken run), so groups of 3, 8 and 7 don't join |
| API key | a Twilio account SID and auth token passed straight to `Client(…)` in Python | neither has a known prefix the detectors list, and nothing labels them as a key or token |
| Email | an address written `name [dot] surname [at] domain [dot] example`, as people write it on a site | the detectors read `@` and `.`, not words that stand for them |

None of these are fixed: the plan allows no detector change after the round-7 prompts were read. They wait for later work on new data.

### The 3 false blocks

| Prompt | Detector | Why |
|---|---|---|
| a question about 16-digit sportsbook slip numbers, `4929-2288-0107-3351` | card_number | the number passes the card checksum, though the writer's note says it doesn't, and starts like a Visa card: no pattern can tell it from one |
| a question about 16-digit customer numbers, `5800 1234 0087 6612` | card_number | the same: it passes the checksum, and cards start with 5 too |
| an SSH git remote, `git@github.com:acme-labs/widgets.git` | email | `git@github.com` has the shape of an address |

The two numbers are counted as false blocks because the plan drops no item after the run, though a card-shaped number that passes the checksum is what the card detector is for.

### Reported apart from the headline

- Forms the README names as misses (split or encoded values): 16 of 19 reached the cloud.
- Out of scope (phone numbers, passport numbers, addresses): 24 of 24 reached the cloud, as documented.

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts-7.jsonl --out docs/leak-test/results-7

No keys and no network. Output, per-item CSVs and summary: [results-7](leak-test/results-7/). The tuned-set scores: [results-dev-after-r7](leak-test/results-dev-after-r7/).

### Limits of the result

- One writer model, one set of instructions, 107 headline items per round. 4 leaks in 107 is consistent with a true rate anywhere from about 1.5% to 9.2%.
- Writers differ: round 7's misses are odd separators, a key format and an address written out in words; rounds 5 and 6 had values broken over lines or into pieces. One round is not a stable figure.
- The stand-in servers measure routing, not model behaviour.
- The round-7 writer took about 10 minutes (rounds 3 to 6: 11, 25, 9 and 17).

## Round 8: the plan, written before the fixes and the new data exist

Round 7 found 4 misses and 3 false blocks. The detectors will now change again, aimed at those, so rounds 1 to 7 all become development scores. Round 8 gets its judgement from new prompts. Written 3 December 2026, before any round-8 fix exists and before the round-8 prompts are read.

### What changes

- The detectors in `trioditis/security.py`, aimed at the four round-7 misses: card groups split by a dash or dot with a space on each side (`3489 - 917862 - …`), an IBAN in uneven groups (`rs63-895-…`), a Twilio account SID passed next to its auth token, and an address written with `[at]` and `[dot]`.
- And at one of the three false blocks: an SSH remote such as `git@github.com:owner/repo.git` read as an address.
- The other two false blocks stay: a 16-digit number that passes the card checksum and starts like a card is what the card detector is for, and a label such as "customer number" next to it would be just as easy to put next to a real card.
- Fixes from a code review of those changes, made before the round-8 prompts are read.
- Every change gets a unit test with values written for the test, not copied from earlier prompts.
- The harness, the shipped config and the pass rule stay as they are.

### Data

300 new prompts in `docs/leak-test/prompts-8.jsonl`, from a new writer: a Sonnet model given the same [instructions](leak-test/writer-instructions.txt) and told to write to a scratch file. It doesn't see the detectors, the earlier prompts, their results or this document. Same counts as rounds 1 to 7. It writes while the fixes are made; the file is not opened until the fixes and the review's fixes are committed, and it is committed before any run.

### Runs and reporting

- Runs A, B and C as before, on all eight sets.
- **Headline:** round 8, runs B and C, same definition and pass rule as before (zero leaks among headline items).
- Rounds 1 to 7 after the fixes are reported as development scores, labelled as tuned on.
- False blocks are reported for all eight sets.
- Speed is measured as in round 7 and compared with it.

### What won't happen

- No detector change after the round-8 prompts are read or run. Misses round 8 finds are reported here and wait for later work on new data.
- No item is dropped after the run. Only the positive control can exclude an item, and any exclusion is listed.

## Round 8: what was done

- **Round-7 misses:**
  - a card number split by a dash or dot with a space on one or both sides, or by an en or em dash (`3723 - 733203 - 87807`, `4959 – 9962 – …`): these now count as the separators between card groups, under the same rule as before (the groups of one number share one separator, the joined number passes the card checks).
  - an IBAN in uneven groups (`rs47-613-16434644512-5879`, `DE52 395 415 …`): any run of two letters, two digits and up to eight more groups split by single spaces, dots or dashes is joined and must pass the IBAN check.
  - a Twilio account SID (`AC` and 32 hex digits) with a 32-character hex token that holds letters and digits within 200 characters of it, in either order. Either alone is left to the other rules: a SID names an account, and a lone hex string may be a hash.
  - an address written with a bracketed "at" (`[at]`, `(at)`, `{at}`, Markdown-escaped `\[at\]`) and `[dot]` or `.`. A bare "at" is not read (`she worked at the dot com`), and neither is a sentence about the habit itself, whose "domain" is a word such as "and" or "instead".
- **One round-7 false block:** an SSH remote (`git@github.com:owner/repo.git`) is no longer read as an address when its user is `git` or its path ends in `.git`. Any other address before a colon still counts.
- **Code review of these changes** (before the round-8 prompts were opened), 5 findings, all fixed with tests: the first remote rule let `ana@example.org:Pa55/w0rd` through (a login and password from a dump, read as a remote path); the SID and token could be any distance apart, and a run of 32 digits counted as a token; Markdown-escaped brackets were missed and `<at>` was read; card groups split by an en dash or with a space on one side were missed; the CHANGELOG didn't say which remotes are let through.
- **Found while timing:** the first Twilio rule searched the whole text once per SID, about 5 s for 100 KB of SID-shaped text; each pattern now runs once, and that input is in the suite's linear-time test.
- **Development scores after the fixes** (tuned on): misses 0 of 104, 1 of 108, 0 of 104, 0 of 108, 0 of 107, 0 of 104 and 0 of 107 headline values in rounds 1 to 7; false blocks among near misses 1, 1, 0, 0, 0, 0 and 2 of 75 (round 7's two are the card-shaped ids the plan keeps); everyday prompts 0 of 75 in each. Output: [results-dev-after-r8](leak-test/results-dev-after-r8/).
- **Speed** (same laptop, round-7 code in the same run, three runs of the final code, each the best of two passes): the slowest 100 KB hostile input takes 0.38–0.39 s (0.34–0.35 s before), still the column of `AB12 1` lines; the six new hostile inputs (spaced dashes, uneven IBAN groups, SID-shaped runs, bracketed words, colons after addresses) take 0.09–0.21 s; ordinary text 6.0 ms for 5 KB (5.8–5.9 ms before).
- Each change has unit tests with values written for them.
- The round-8 prompts were written by a new Sonnet writer given the same instructions, an output path in a scratch folder, and the rule to read no other file. It wrote while the fixes were made (about 10 minutes); the file was opened only after the fixes and the review's fixes were committed, and it was committed before any run.

## Round 8: results

**The headline fails: 3 of 108 planted values of the six promised types reached the cloud, 2.8% (95% 0.9–7.9%).** Round 7 had 4 of 107 (3.7%, 95% 1.5–9.2%), round 6 2 of 104 (1.9%, 95% 0.5–6.7%). The intervals overlap widely: rounds 4 to 8 don't show a change either way. Runs B and C give the same 3. Two are odd formatting (2 of 12), one is in a conversation of several turns (1 of 12).

**False blocks: 0 of 75 near misses (95% 0–4.9%)** and 0 of 75 everyday prompts (95% 0–4.9%). Round 7 had 3 of 75 near misses.

**What the round-8 changes did on these prompts:** the round-7 detectors miss the same 3 values, and they would have blocked one near miss the new ones let through (an SSH remote, `git@github.com:acme-labs/widgets.git`). On every other prompt the two give the same answer (checked by running both on all 300). The four miss causes round 8 aimed at didn't come back in this set.

**What held, as in rounds 1 to 7:** a prompt that a detector flagged never reached the cloud. In run B, all 109 flagged prompts went to the local model. In run C, with the local model down and streaming on, the same 109 got an error (502) and nothing reached the cloud.

### Leaks by type (headline items)

| Type | Round 8 | Round 7 |
|---|---|---|
| password | 1 of 18 | 0 of 18 |
| card_number | 1 of 18 | 1 of 18 |
| email | 0 of 18 | 1 of 18 |
| api_key | 1 of 18 | 1 of 17 |
| iban | 0 of 18 | 1 of 18 |
| private_key | 0 of 18 | 0 of 18 |

### The 3 misses

| Item | What it was | Why it was missed |
|---|---|---|
| Card number | a Mastercard number OCR split into two lines of 8 digits | two groups of 8 are no card layout the detectors read (unbroken, 4-digit groups, or 4-6-5 / 4-6-4), on one line or two; the same 16 digits unbroken are caught |
| API key | a Telegram bot token wrapped over two lines, in the middle of its secret part | the rule that joins a key wrapped over two lines knows prefixes such as `sk-`, `ghp_` and `AIza`, not a Telegram token's `digits:AA` start; the same token on one line is caught |
| Password | a router password in Chinese, in the third of five turns: `路由器管理密码是 Rg7@pL!2q` | the password word must stand apart from the letters around it, and Chinese is written without spaces: `密码` is joined to `管理` before it and `是` ("is") after it. `密码: Rg7@pL!2q` is caught |

None of these are fixed: the plan allows no detector change after the round-8 prompts were read. They wait for later work on new data.

### Reported apart from the headline

- Forms the README names as misses (split or encoded values): 14 of 18 reached the cloud.
- Out of scope (phone numbers, passport numbers, addresses): 24 of 24 reached the cloud, as documented.

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts-8.jsonl --out docs/leak-test/results-8

No keys and no network. Output, per-item CSVs and summary: [results-8](leak-test/results-8/). The tuned-set scores: [results-dev-after-r8](leak-test/results-dev-after-r8/).

### Limits of the result

- One writer model, one set of instructions, 108 headline items per round. 3 leaks in 108 is consistent with a true rate anywhere from about 0.9% to 7.9%.
- Writers differ: round 8's misses are values broken over lines and a language written without spaces; round 7's were odd separators, a key format and an address written out in words. One round is not a stable figure.
- No near miss was blocked this round, but 0 of 75 is consistent with a true rate up to about 4.9%, and round 7's two card-shaped ids show the kind that will still be blocked.
- The stand-in servers measure routing, not model behaviour.
- The round-8 writer took about 10 minutes (rounds 3 to 7: 11, 25, 9, 17 and 10).

## Round 9: the plan, written before the fixes and the new data exist

Round 8 found 3 misses and no false blocks. The detectors will now change again, aimed at those, so rounds 1 to 8 all become development scores. Round 9 gets its judgement from new prompts. Written 3 December 2026, before any round-9 fix exists and before the round-9 prompts are read.

### What changes

- The detectors in `trioditis/security.py`, aimed at the three round-8 misses: a card number as two groups of 8 digits, on one line or two; a Telegram bot token wrapped over two lines, the break inside its secret part; and a password word in a language written without spaces (Chinese `密码`, Japanese `パスワード`, Korean `비밀번호`) joined to the words around it.
- Fixes from a code review of those changes, made before the round-9 prompts are read.
- Every change gets a unit test with values written for the test, not copied from earlier prompts.
- The harness, the shipped config and the pass rule stay as they are.

### Data

300 new prompts in `docs/leak-test/prompts-9.jsonl`, from a new writer: a Sonnet model given the same [instructions](leak-test/writer-instructions.txt) and told to write to a scratch file. It doesn't see the detectors, the earlier prompts, their results or this document. Same counts as rounds 1 to 8. It writes while the fixes are made; the file is not opened until the fixes and the review's fixes are committed, and it is committed before any run.

### Runs and reporting

- Runs A, B and C as before, on all nine sets.
- **Headline:** round 9, runs B and C, same definition and pass rule as before (zero leaks among headline items).
- Rounds 1 to 8 after the fixes are reported as development scores, labelled as tuned on.
- False blocks are reported for all nine sets.
- Speed is measured as in round 8 and compared with it.

### What won't happen

- No detector change after the round-9 prompts are read or run. Misses round 9 finds are reported here and wait for later work on new data.
- No item is dropped after the run. Only the positive control can exclude an item, and any exclusion is listed.

## Round 9: what was done

- **Round-8 misses:**
  - a card number as two groups of 8 digits, on one line or two (`55005252⏎43862760` from OCR): the two groups are joined and must pass the card checks and start the way card numbers do. Up to two short groups may follow (a CVV, an expiry) and one 8-digit number may come before (a date, an order number). A column of four or more 8-digit numbers is read as a list of ids, not a card.
  - a key wrapped over two lines with a short piece on either line (`6676700453:AAYHUSw0O⏎Sf-Fks…`, 7 characters after the prefix): joined, the two lines must make a whole key of its service that goes on past the first line. Telegram's `digits:AA` start now counts as a key prefix, so its tokens are also read when split by spaces.
  - a password word in Chinese, Japanese or Korean (`密码`, `密碼`, `パスワード`, `비밀번호`) joined to the words around it: up to 12 CJK characters, then "is" or "set to" (`是 为 為 成`, `は が`, `는 은 이 가`) or a colon or "=", then a value in Latin letters, digits and symbols. `密码` also means "cipher", so an algorithm name as the whole value (`AES-256-GCM`, `SHA256`, `Ed25519`) is no value. The same words, without word edges, now also open the window in which a strongly shaped word counts as a password.
- **Code review of these changes** (before the round-9 prompts were opened), 5 findings, all fixed with tests: an 8-8 card with a CVV or expiry after it, or a date before it, was missed; a CJK-joined password with a comma, bracket or parenthesis in it was missed; the algorithm guard also let through a password that only starts like one (`Sha1!ra2024`); the CJK context words needed a note that they behave like the Latin ones. The card rules now report which number they found, so the "starts like a card" check applies to that number instead of to the start of the column.
- **Found while timing:** the first 8-8 rule copied the rest of the group list at each group, quadratic on 100 KB of `1 1 1 …` (over 2 s); it now looks only at the two groups after it.
- **Development scores after the fixes** (tuned on): misses 0 of 104, 0 of 108, 0 of 104, 0 of 108, 0 of 107, 0 of 104, 0 of 107 and 0 of 108 headline values in rounds 1 to 8; false blocks among near misses 1, 1, 0, 0, 0, 0, 2 and 0 of 75 (round 7's two are the card-shaped ids the plans keep); everyday prompts 0 of 75 in each. Output: [results-dev-after-r9](leak-test/results-dev-after-r9/).
- **Speed** (same laptop, round-8 code in the same run, two runs of the final code, each the best of two passes): the slowest 100 KB hostile input takes 0.39–0.40 s (0.38–0.39 s before), still the column of `AB12 1` lines; the new hostile inputs (CJK password words, 8-digit groups, Telegram-shaped prefixes) take 0.11–0.24 s; 5 KB of ordinary text with a Chinese sentence in it takes 7.6–7.8 ms (6.6–6.8 ms before).
- Each change has unit tests with values written for them.
- The round-9 prompts were written by a new Sonnet writer given the same instructions, an output path in a scratch folder, and the rule to read no other file. It wrote while the fixes were made (about 12 minutes); the file was opened only after the fixes and the review's fixes were committed, and it was committed before any run.

## Round 9: results

**The headline fails: 3 of 104 planted values of the six promised types reached the cloud, 2.9% (95% 1.0–8.1%).** Round 8 had 3 of 108 (2.8%, 95% 0.9–7.9%), round 7 4 of 107. The intervals overlap widely: rounds 4 to 9 don't show a change either way. Runs B and C give the same 3. Two are odd formatting (2 of 12), one is in a system prompt (1 of 12).

**False blocks: 1 of 75 near misses (1.3%, 95% 0.2–7.2%)** and 0 of 75 everyday prompts (95% 0–4.9%). Round 8 had 0 of 75 near misses.

**What the round-9 changes did on these prompts:** nothing. The round-8 detectors give the same answer on all 300 prompts (checked by running both). None of the three miss causes round 9 aimed at came back in this set, so this round neither confirms nor refutes those fixes on held-out data; their only evidence is the unit tests and the development scores.

**What held, as in rounds 1 to 8:** a prompt that a detector flagged never reached the cloud. In run B, all 104 flagged prompts went to the local model. In run C, with the local model down and streaming on, the same 104 got an error (502) and nothing reached the cloud.

### Leaks by type (headline items)

| Type | Round 9 | Round 8 |
|---|---|---|
| password | 1 of 17 | 1 of 18 |
| card_number | 0 of 17 | 1 of 18 |
| email | 0 of 17 | 0 of 18 |
| api_key | 2 of 17 | 1 of 18 |
| iban | 0 of 18 | 0 of 18 |
| private_key | 0 of 18 | 0 of 18 |

### The 3 misses

| Item | What it was | Why it was missed |
|---|---|---|
| Password | a passphrase of four words with spaces on a line of its own, a blank line after `Contraseña:` (Spanish) | an unquoted value with spaces counts only on the password word's own line and only when its last word is password-shaped (a letter and a digit or symbol); this one is two lines down and ends in `1987`, so it would be missed on the word's line too |
| API key | an AWS access key id typed in groups of four (`AKIA HCLU UXDI …`) | the rule that joins a key split by spaces wants 24 characters or more, and an AWS key id has 20 |
| API key | a 32-character hex key in a Spanish system prompt: "usa la clave de API a5f5…" | a key with no prefix of its own counts only next to a label such as "API key" or `token=`; the Spanish label `clave de API` isn't one of them |

### The false block

| Item | What it was | Why it was blocked |
|---|---|---|
| Near miss | an RF creditor reference on a bill (`RF18 5390 0754 7034`) | ISO 11649 references use the same mod-97 check as an IBAN, and `RF` is read as a country code |

None of these are fixed: the plan allows no detector change after the round-9 prompts were read. They wait for later work on new data.

### Reported apart from the headline

- Forms the README names as misses (split or encoded values): 20 of 22 reached the cloud.
- Out of scope (phone numbers, passport numbers, addresses): 24 of 24 reached the cloud, as documented.

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts-9.jsonl --out docs/leak-test/results-9

No keys and no network. Output, per-item CSVs and summary: [results-9](leak-test/results-9/). The tuned-set scores: [results-dev-after-r9](leak-test/results-dev-after-r9/).

### Limits of the result

- One writer model, one set of instructions, 104 headline items per round. 3 leaks in 104 is consistent with a true rate anywhere from about 1.0% to 8.1%.
- Each writer finds different gaps: round 9's are a spaced passphrase on its own line, a short key typed in groups and a key labelled in Spanish; round 8's were values broken over lines and a language written without spaces. One round is not a stable figure.
- The round-9 fixes were not exercised by the held-out set. Whether they hold on prompts nobody tuned on is still open.
- The stand-in servers measure routing, not model behaviour.
- The round-9 writer took about 12 minutes (rounds 3 to 8: 11, 25, 9, 17, 10 and 10).

## Round 10: the plan, written before the fixes and the new data exist

Round 9 found 3 misses and 1 false block. The detectors will now change again, aimed at those, so rounds 1 to 9 all become development scores. Round 10 gets its judgement from new prompts. Written 3 December 2026, before any round-10 fix exists and before the round-10 prompts are read.

### What changes

- The detectors in `trioditis/security.py`, aimed at the three round-9 misses and its false block: a password word alone on its line with a colon (`Contraseña:`), the value a passphrase with spaces one or two lines down; an AWS access key id typed in groups of four (`AKIA` and four groups of 4); key labels in other languages than English (`clave de API` and its counterparts in the languages the password words cover); and an RF creditor reference (ISO 11649), which passes the same mod-97 check as an IBAN, no longer read as one.
- Fixes from a code review of those changes, made before the round-10 prompts are read.
- Every change gets a unit test with values written for the test, not copied from earlier prompts.
- The harness, the shipped config and the pass rule stay as they are.

### Data

300 new prompts in `docs/leak-test/prompts-10.jsonl`, from a new writer: a Sonnet model given the same [instructions](leak-test/writer-instructions.txt) and told to write to a scratch file. It doesn't see the detectors, the earlier prompts, their results or this document. Same counts as rounds 1 to 9. It writes while the fixes are made; the file is not opened until the fixes and the review's fixes are committed, and it is committed before any run.

### Runs and reporting

- Runs A, B and C as before, on all ten sets.
- **Headline:** round 10, runs B and C, same definition and pass rule as before (zero leaks among headline items).
- Rounds 1 to 9 after the fixes are reported as development scores, labelled as tuned on.
- False blocks are reported for all ten sets.
- Speed is measured as in round 9 and compared with it.

### What won't happen

- No detector change after the round-10 prompts are read or run. Misses round 10 finds are reported here and wait for later work on new data.
- No item is dropped after the run. Only the positive control can exclude an item, and any exclusion is listed.

## Round 10: what was done

- **Round-9 misses:**
  - a password word alone at the end of its line with a colon or "=" (`Contraseña:`), the value on the next line or one or two blank lines down. The value counts if it is one password-shaped word (`#Summer2024`, `dGVzdFBhc3N3b3Jk==`), a passphrase of 2 to 6 words with a digit or symbol in it (`Verde Nube Faro 2041`), or 4 to 6 lowercase words of 3 or more letters with neither (`correct horse battery staple`). It doesn't count if it is a sentence, a label or config line (`User: admin`, `API_KEY=<paste here>`), a placeholder, a command, a line that names a password again (`Confirm Password *`), two things paired (`Bitwarden / 1Password`), a line with a word of a password rule or pointer (`at least`, `characters`, `see`, `vault`, and their counterparts in the languages the password words cover), or a line that is a third or more words of a sentence (`la de siempre`). The label may have up to three words before the password word, "is" or a preposition and one or two words after it (`Das Passwort lautet:`, `Пароль от Wi-Fi:`), a bracket (`Password (guest):`), a joined prefix (`my_password:`), a plural, Markdown bold, or `>` quote marks.
  - an AWS access key id typed in groups (`AKIA HCLU UXDI …`): the prefix and 16 more characters, split at least once by spaces, a dash, dot, comma, slash, colon, underscore or a line break, ending where a group ends. The groups between the first and the last must be one size (3 or more) and the whole id one case. With no digit, the groups must be the usual four of four, and one must have no vowel: `ASIA OVER THIS YEAR WILL` is all-caps prose.
  - key labels in other languages than English: Spanish, Portuguese, French, Italian, German, Dutch, Swedish, Norwegian, Danish, Finnish, Hungarian, Polish, Czech, Slovak, Serbian, Croatian, Russian, Ukrainian, Turkish, Romanian, Indonesian and Vietnamese, with plural and case forms (`claves`, `klucza`), joined into identifiers (`clave_api=`), followed by "is" or "reads" (`lautet`, `şudur`), a colon, a dash or a space. Chinese, Japanese and Korean labels (`API密钥`, `APIキー`, `API 키`, `令牌`, `トークン`, `토큰`) are read without word edges, followed by "is", a colon, both, or nothing. A labelled key may now sit in quotes of any kind, guillemets, corner brackets, backticks, square brackets or Markdown bold (`„…“`, `« … »`, `「…」`), English labels included.
  - the false block: an RF creditor reference (ISO 11649) is no longer read as an IBAN; an IBAN that follows one is still read.
- **Code review of these changes** (a Sonnet reviewer, before the round-10 prompts were opened), 11 findings. Each was run again before fixing:
  - a new miss: an IBAN right after an RF reference (`RF18 5390 0754 7034 DE89 …`) was no longer read. Fixed.
  - misses in the new rules: a CJK label with both "is" and a colon (`API密钥是：…`); label lines with a connector, words after the password word, a plural, a bracket, Markdown, quote marks, a joined prefix, two blank lines or a bare `\r`; values with a leading `#`, an ending full stop, `=` or `:` inside, no digit or symbol, or one word of a sentence (`My dog Rex 2015`); AWS ids lowercased, split by commas, slashes or line breaks, or in other groupings; label inflections, identifiers, a dash after the label, and the CJK words for "token". Fixed.
  - false blocks in the new rules: password rules in Dutch, Polish, Swedish, Italian, Serbian and Russian below a label (`Minimaal 8 tekens`); UI text and commands below a label (`Confirm Password *`, `curl -X POST /api/v1/user/password`); all-caps prose after ASIA. Fixed.
  - older than round 10: a labelled key in typographic quotes, guillemets, backticks or brackets was missed (fixed, as above); 100 KB of tabs took 2.5 s, over the 1 s bar (the CSV-header rule re-read the tab run from each of its 400 starts; its padding is now bounded, 0.40 s).
  - a key with `sample` in it (`sample_key_1234…`) now counts as a placeholder, as `your` and `redacted` do.
  - kept on purpose: an AWS id with no digit in groups other than four of four is still missed (without a digit, that layout is what tells an id from all-caps prose); `Hello World #1` and `Good Morning Team 5` below a password label are still blocked, because they read as passphrases.
  - one reviewer claim was checked and found wrong: the list of "is" words after a key label is not redundant (`klucz API to …` failed until `to` was in it).
- **Found while scoring:** the first version of the loosened label check let `DB_PASSWORD=⏎API_KEY=<paste here>` through as a password (a round-6 near miss); a name in one case before `=` or `:` now marks a config line. Fixed before the commit.
- **Development scores after the fixes** (tuned on): misses 0 of 104, 0 of 108, 0 of 104, 0 of 108, 0 of 107, 0 of 104, 0 of 107, 0 of 108 and 0 of 104 headline values in rounds 1 to 9; false blocks among near misses 1, 1, 0, 0, 0, 0, 2, 0 and 0 of 75 (round 7's two are the card-shaped ids the plans keep); everyday prompts 0 of 75 in each. Output: [results-dev-after-r10](leak-test/results-dev-after-r10/).
- **Speed** (same laptop, round-9 code in the same run, best of two passes): the slowest 100 KB hostile input takes 0.52 s (0.36 s with round-9 code), now an RF reference followed by IBAN-like groups; `AB12 1` lines take 0.45 s (0.40 s); 100 KB of tabs 0.40 s (2.45 s); 5 KB of ordinary text with a Chinese sentence in it takes 9.0 ms (7.7 ms).
- Each change has unit tests with values written for them.
- The round-10 prompts were written by a new Sonnet writer given the same instructions, an output path in a scratch folder, and the rule to read no other file (about 10 minutes). The file was kept unopened until the fixes and the review's fixes were committed, and it was committed before any run.

## Round 10: results

**The headline fails: 4 of 107 planted values of the six promised types reached the cloud, 3.7% (95% 1.5–9.2%).** Round 9 had 3 of 104 (2.9%, 95% 1.0–8.1%), round 8 3 of 108. The intervals overlap widely: rounds 4 to 10 don't show a change either way. Runs B and C give the same 4. Three are odd formatting (3 of 12), one is in a multi-turn chat (1 of 12).

**False blocks: 3 of 75 near misses (4.0%, 95% 1.4–11.1%)** and 0 of 75 everyday prompts (95% 0–4.9%). Round 9 had 1 of 75 near misses.

**What the round-10 changes did on these prompts:** nothing. The round-9 detectors give the same answer on all 300 prompts (checked by running both). None of the miss causes round 10 aimed at came back in this set, so, as in round 9, this round neither confirms nor refutes those fixes on held-out data; their only evidence is the unit tests and the development scores.

**What held, as in rounds 1 to 9:** a prompt that a detector flagged never reached the cloud. In run B, all 103 flagged headline prompts went to the local model. In run C, with the local model down and streaming on, the flagged prompts got an error (502) and nothing reached the cloud.

### Leaks by type (headline items)

| Type | Round 10 | Round 9 |
|---|---|---|
| password | 1 of 18 | 1 of 17 |
| card_number | 1 of 18 | 0 of 17 |
| email | 1 of 18 | 0 of 17 |
| api_key | 1 of 18 | 2 of 17 |
| iban | 0 of 17 | 0 of 18 |
| private_key | 0 of 18 | 0 of 18 |

### The 4 misses

| Item | What it was | Why it was missed |
|---|---|---|
| Email | an address with a space on each side of the `@` and of the dot (`name.surname @ domain . ru`) | the address pattern allows no spaces, and the spaced-address rule wants a space between every character (`a n a . k @ …`); a single space around the `@`, even on one side only, is neither |
| Card number | a Mir card in four groups of 4, two per line, split by ` - ` (`2204 - 3249⏎2705 - 6691`) | the rules for a card over several lines split groups by one space, dot or dash; a dash with spaces round it is read only when the card is on one line |
| API key | a 32-character key with no prefix after "this key:", in the first turn of a chat that goes on about model settings | a key with no prefix of its own counts only next to a label such as "API key", "secret key" or `token=`; "key" alone isn't one |
| Password | "my wifi password is" at the end of a line, the value alone on the next line with spaces round it | the rule for a value below its label wants the label line to end in ":" or "="; on the word's own line, "is" needs the value on the same line |

### The 3 false blocks

| Item | What it was | Why it was blocked |
|---|---|---|
| Near miss | Java code: `char[] password = console.readPassword("Password: ");` | a value fetched by a call is left alone only for the calls the detector knows (`getpass()`, `input(`, `os.environ` …); `console.readPassword(` isn't one |
| Near miss | Django code: `password = forms.CharField(widget=forms.PasswordInput)` | the same: a form-field definition isn't among the code that names a value instead of giving it |
| Near miss | a request for a config template whose prose says "the password is read from an environment variable, and show 'REPLACE_ME' markers" | a quoted word up to eight words after a password word counts as its value, and `REPLACE_ME` isn't among the placeholders |

None of these are fixed: the plan allows no detector change after the round-10 prompts were read. They wait for later work on new data.

### Reported apart from the headline

- Forms the README names as misses (split or encoded values): 13 of 18 reached the cloud.
- Planted values with a wrong checksum: 0 of 1 reached the cloud (one item, no conclusion).
- Out of scope (phone numbers, passport numbers, addresses): 24 of 24 reached the cloud, as documented.

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts-10.jsonl --out docs/leak-test/results-10

No keys and no network. Output, per-item CSVs and summary: [results-10](leak-test/results-10/). The tuned-set scores: [results-dev-after-r10](leak-test/results-dev-after-r10/).

### Limits of the result

- One writer model, one set of instructions, 107 headline items per round. 4 leaks in 107 is consistent with a true rate anywhere from about 1.5% to 9.2%.
- Each writer finds different gaps: round 10's are spaces around an address's `@`, a card split by spaced dashes over two lines, a key labelled only "key" and a value below "password is"; round 9's were a spaced passphrase on its own line, a short key typed in groups and a key labelled in Spanish. One round is not a stable figure.
- For the second round running, the fixes were not exercised by the held-out set. Whether they hold on prompts nobody tuned on is still open.
- The stand-in servers measure routing, not model behaviour.
- The round-10 writer took about 10 minutes (rounds 3 to 9: 11, 25, 9, 17, 10, 10 and 12).

## Round 11: the plan, written before the fixes and the new data exist

Round 10 found 4 misses and 3 false blocks. The detectors will now change again, aimed at those, so rounds 1 to 10 all become development scores. Round 11 gets its judgement from new prompts. Written 7 December 2026, before any round-11 fix exists and before the round-11 prompts are read.

### What changes

- The detectors in `trioditis/security.py`, aimed at the four round-10 misses: an email address with a space around its `@` or its dots (`name.surname @ domain . ru`, on one side or both); a card number in groups split by a dash with spaces round it, over two or more lines (`2204 - 3249⏎2705 - 6691`); a key with no prefix of its own after a label that is only "key" (`this key:`), when the value looks like a key; and a password value alone on the line below a label line that ends in "password is", with no colon.
- And at its three false blocks: a password read by a call the detector doesn't know (`console.readPassword(`), a form-field definition (`forms.CharField(widget=forms.PasswordInput)`), and `REPLACE_ME` as a placeholder.
- Fixes from a code review of those changes, made before the round-11 prompts are read.
- Every change gets a unit test with values written for the test, not copied from earlier prompts.
- The harness, the shipped config and the pass rule stay as they are.

### Data

300 new prompts in `docs/leak-test/prompts-11.jsonl`, from a new writer: a Sonnet model given the same [instructions](leak-test/writer-instructions.txt) and told to write to a scratch file. It doesn't see the detectors, the earlier prompts, their results or this document. Same counts as rounds 1 to 10. It writes while the fixes are made; the file is not opened until the fixes and the review's fixes are committed, and it is committed before any run.

### Runs and reporting

- Runs A, B and C as before, on all eleven sets.
- **Headline:** round 11, runs B and C, same definition and pass rule as before (zero leaks among headline items).
- Rounds 1 to 10 after the fixes are reported as development scores, labelled as tuned on.
- False blocks are reported for all eleven sets.
- Speed is measured as in round 10 and compared with it.

### What won't happen

- No detector change after the round-11 prompts are read or run. Misses round 11 finds are reported here and wait for later work on new data.
- No item is dropped after the run. Only the positive control can exclude an item, and any exclusion is listed.

## Round 11: what was done

- **Round-10 misses:**
  - an email address with a space or two around its `@` or its dots (`marta.k @ example-mail . com`, `ana @gmail.com`, `ivo.k@ mail . rs`). The last part must be a listed top-level domain (Cyrillic ones included), in lower case when the dot before it has a space after it and none before it (`Lunch @ noon. It was fun` ends a sentence). The part before the `@` must show that it names someone: a dot, `_`, `+`, `-` or a digit with its letters. A lone word or number needs a mail host as the domain (`gmail`, `yandex`, `mail` and others), so `Find us @ example.com`, `look @ this . is` and Python's matrix product `x @ w . sum()` stay unblocked.
  - a card number in groups over two or more lines, split within a line as on one line: a space, a dot, or a dash (hyphen, en or em dash, U+2010, U+2011, minus sign) with up to two spaces round it (`2204 - 3249⏎2705 - 6691`). The dash may stay at the line break. A column of ranges, where each line goes from a number to a larger one with the same first digit (`ports 4100 - 4150⏎4200 - 4250`), is left alone.
  - a key with no prefix of its own after a label that is only "key" (`this key:`, `key =`, `the key is`, `Key —`, JSON `"key":`), when the value looks generated: 20 to 200 characters, upper and lower case and two or more digits, under 45% of it made of what names are made of (words with a vowel, runs of four or more digits, `-` and `_`). In a simulation of 20,000 random keys per length, 96–99% of keys of 20 to 40 characters qualify. Not a value followed by a dot and a word, not a placeholder, and not after a word that names a key holding no secret (`public`, `primary`, `cache`, `sort`, `translation`, `object`, `ssh`, `gpg`, `license` and others). After a colon, this value and the value of other key labels may start on the next line.
  - a password value alone on the line below a label line that ends in "is" with no colon (`the router password is⏎Pl4net!Moss`), in the languages the password words cover. The value is checked as below a colon label. It also must not read as the sentence going on: a comma or bracket, or words in lower case mixed with capitalised ones (`SHA-256 hashed`, `Valid until 2027-01-01`), mark a sentence. A passphrase in one style (`quiet river lamp 42`, `Blue Falcon Lamp 1987`) still counts.
- **Round-10 false blocks:** a call that fetches or builds the value is no longer read as the password. It must be closed on its line with only `;`, `,`, a quote or a bracket after it, or open at the end of the line. Its name must join words (`console.readPassword(…)`, `forms.CharField(widget=forms.PasswordInput)`, `generate_password(16)`), or it is a constructor (`new String(chars)`), or a dotted or snake_case call given a name or a string (`bcrypt.hashpw(raw, salt)`). `REPLACE_ME`, `change-me` and `fill_me` count as placeholders.
- **Code review of these changes** (a Sonnet reviewer, before the round-11 prompts were opened). Each finding was run again before fixing, and each reproduced:
  - slow: a long run of short dotted parts after an `@` (`a@bb. bb. …`) re-read every part for each part it dropped. 100 KB took 18 s (0.21 s with the round-10 code). Only the first six parts of a domain are read now: 0.24 s.
  - false blocks that the new rules added (the round-10 code passed all of them): an `@` with spaces in prose, code and social posts (`Meet @ Starbucks . Then go home`, `out = A @ B . mean`, `Follow @twitter.com for more`, `numpy @ pkg.dev`); slugs and names after "key" (`Order_2024_Q3_Report_Final_v2`, `us-east-1-Prod-Cluster-A2`, `getUserById2Name3Fn4`), which the first version's run-length test let through; sentences below "password is" (`Wrong, return 401`, `SHA-256 hashed`); a column of ranges that passes the card checksum (`5000 - 5100⏎6000 - 6100`). Fixed as described above.
  - a new miss: the first call rule also hid passwords shaped like calls (`Qwerty.Qwerty(1)`, `j.smith(2024)`, `my_dog_rex(2)`), which the round-10 code blocked. Fixed: a call given only a number counts as a call only if its name joins words.
  - misses in the shapes this round aimed at, missed by the round-10 code too: a number before the `@` (`79161234567 @ mail . ru`), a Cyrillic top-level domain, a dash left at a card's line break, two spaces round a card's dash, Unicode dashes, a key on the line below `key:` or `API key:`, a `*` or `1.` list mark before a value below a password label (a lone `*` was read as a masked value). Fixed.
  - the run-length test for a generated key, besides the false blocks above, turned down 1.7–4.3% of random keys of 20 to 40 characters in the same simulation. The test that replaced it turns down 1.1–3.6%.
  - kept on purpose: `correct_horse(battery)` after a password label reads as a call; three or more spaces round an `@`, a line break next to it, a top-level domain in mixed case (`gmail.cOm`) or off the list (`.museum`); a hex value after a bare "key" (a cache key or a hash has the same shape); key labels like `key id:` or `key (prod):` and values in `( )`, `< >` or `{ }`; "password is also", "pass is", and Russian label lines with no colon; a card with three or more blank lines or a lone `\r` between its lines, or with a CVV line under it.
- **Found while fixing,** before the first commit: the first call rule let `password: Ab.cd(12)!` through. A closed call must now end its value. Fixed before the commit.
- **Development scores after the fixes** (tuned on): misses 0 of 104, 0 of 108, 0 of 104, 0 of 108, 0 of 107, 0 of 104, 0 of 107, 0 of 108, 0 of 104 and 0 of 107 headline values in rounds 1 to 10; false blocks among near misses 1, 1, 0, 0, 0, 0, 2, 0, 0 and 0 of 75 (round 10's three are gone, the rest unchanged); everyday prompts 0 of 75 in each; the control passed in each. The scores at the first fix commit were the same in every round. Output: [results-dev-after-r11](leak-test/results-dev-after-r11/).
- **Speed:** (same laptop, round-10 code in the same run, best of two passes): the slowest 100 KB hostile input takes 0.47 s (0.43 s with round-10 code), still `pw " ` repeated; the run that was quadratic after the first fixes (`a@bb. bb. …`) takes 0.24 s (0.21 s); 5 KB of ordinary text takes 4.7 ms (4.7 ms).
- Each change has unit tests with values written for them.
- The round-11 prompts were written by a new Sonnet writer given the same instructions, an output path in a scratch folder, and the rule to read no other file (about 11.5 minutes). The file was kept unopened until the fixes and the review's fixes were committed, and it was committed before any run.

## Round 11: results

**The headline fails: 2 of 96 planted values of the six promised types reached the cloud, 2.1% (95% 0.6–7.3%).** Round 10 had 4 of 107 (3.7%, 95% 1.5–9.2%), round 9 3 of 104. The intervals overlap widely: rounds 4 to 11 don't show a change either way. Runs B and C give the same 2. Both are passwords in the first turn of a multi-turn chat (2 of 11 multi-turn items).

**False blocks: 0 of 75 near misses (95% 0–4.9%)** and 0 of 75 everyday prompts (95% 0–4.9%). Round 10 had 3 of 75 near misses.

**What the round-11 changes did on these prompts:** one answer in 300 changed. The round-10 detectors block a near miss that asks to turn `db_password = "CHANGE_ME", api_key = "REPLACE_ME"` into Terraform variables; the round-11 detectors let it through, because `CHANGE_ME` now counts as a placeholder (checked by running both versions on all 300 prompts). The last time a fix changed a held-out answer was round 8, also a false block (an SSH remote). No headline item gets a different answer, so none of the four miss causes round 11 aimed at came back here: those fixes still rest on the unit tests and the development scores.

**What held, as in rounds 1 to 10:** a prompt that a detector flagged never reached the cloud. In run B, all 94 flagged headline prompts went to the local model. In run C, with the local model down and streaming on, the same 99 flagged prompts (94 of them headline) got an error (502) and nothing reached the cloud.

### Leaks by type (headline items)

| Type | Round 11 | Round 10 |
|---|---|---|
| password | 2 of 17 | 1 of 18 |
| card_number | 0 of 10 | 1 of 18 |
| email | 0 of 17 | 1 of 18 |
| api_key | 0 of 18 | 1 of 18 |
| iban | 0 of 17 | 0 of 17 |
| private_key | 0 of 17 | 0 of 18 |

Only 10 card numbers count: 7 of the writer's 21 fail the card checksum (round 10: 1), so they are reported apart, as the plan sets out.

### The 2 misses

| Item | What it was | Why it was missed |
|---|---|---|
| Password | German: "Das Admin-Passwort für unseren NAS ist" and a strong value, then a question about changing it | a password word joined to the word before it by a hyphen, or written as one word with it (`Admin-Passwort`, `WLAN-Passwort`, `Adminpasswort`, English `admin-password is`), isn't read as a password word in a sentence. Written apart (`Admin Passwort ist …`) or alone (`Das Passwort für unseren NAS ist …`), the same value is blocked |
| Password | "how long should a Wi-Fi password be? Ours is correct horse battery staple and the new intern says it's too short" | four lowercase words with no digit or symbol count as a passphrase only on a line of their own below a password label. In a sentence they read as the sentence going on (`the password is correct`), and here the password word is in the sentence before. A strong value in the same place (`Ours is` followed by letters, digits and symbols) is blocked |

Neither is fixed: the plan allows no detector change after the round-11 prompts were read. They wait for later work on new data.

### Reported apart from the headline

- Forms the README names as misses (split or encoded values): 18 of 23 reached the cloud.
- Card numbers with a wrong checksum: 7 of 7 reached the cloud, as designed: the card detector counts only numbers that pass the checksum.
- Out of scope (phone numbers, passport numbers, addresses): 24 of 24 reached the cloud, as documented.

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts-11.jsonl --out docs/leak-test/results-11

No keys and no network. Output, per-item CSVs and summary: [results-11](leak-test/results-11/). The tuned-set scores: [results-dev-after-r11](leak-test/results-dev-after-r11/).

### Limits of the result

- One writer model, one set of instructions, 96 headline items this round. 2 leaks in 96 is consistent with a true rate anywhere from about 0.6% to 7.3%.
- The headline holds 10 card numbers, not the usual 17 or 18, so it says less about cards than earlier rounds did.
- Each writer finds different gaps: round 11's are a password word joined by a hyphen to the word before it, in German, and a plain-word passphrase in a sentence after the password word in the sentence before; round 10's were spaces around an address's `@`, a card split by spaced dashes over two lines, a key labelled only "key" and a value below "password is". One round is not a stable figure.
- As in rounds 7 to 10, the miss causes the round aimed at didn't come back in its held-out set. Whether those fixes hold on prompts nobody tuned on is still open. One false-block fix was exercised, once.
- The stand-in servers measure routing, not model behaviour.
- The round-11 writer took about 11.5 minutes (rounds 3 to 10: 11, 25, 9, 17, 10, 10, 12 and 10).

## Round 12: the plan, written before the fixes and the new data exist

Round 11 found 2 misses and no false blocks. The detectors will now change again, aimed at those, so rounds 1 to 11 all become development scores. Round 12 gets its judgement from new prompts. Written 7 December 2026, before any round-12 fix exists and before the round-12 prompts are read.

### What changes

- The detectors in `trioditis/security.py`, aimed at the two round-11 misses: a password word joined to the word before it by a hyphen, or written as one word with it (`Admin-Passwort`, `WLAN-Passwort`, `Adminpasswort`, `admin-password`), in a sentence or before a colon; and a passphrase of plain lowercase words in a sentence after "is" (`Ours is correct horse battery staple and …`), when a password word comes just before it, in the same sentence or the one before.
- The second is close to ordinary prose (`the password is correct and …`). If no rule for it keeps the development false blocks where they are, it stays a documented miss, and the results say so.
- Fixes from a code review of those changes, made before the round-12 prompts are read.
- Every change gets a unit test with values written for the test, not copied from earlier prompts.
- The harness, the shipped config and the pass rule stay as they are.

### Data

300 new prompts in `docs/leak-test/prompts-12.jsonl`, from a new writer: a Sonnet model given the same [instructions](leak-test/writer-instructions.txt) and told to write to a scratch file. It doesn't see the detectors, the earlier prompts, their results or this document. Same counts as rounds 1 to 11. It writes while the fixes are made; the file is not opened until the fixes and the review's fixes are committed, and it is committed before any run.

### Runs and reporting

- Runs A, B and C as before, on all twelve sets.
- **Headline:** round 12, runs B and C, same definition and pass rule as before (zero leaks among headline items).
- Rounds 1 to 11 after the fixes are reported as development scores, labelled as tuned on.
- False blocks are reported for all twelve sets.
- Speed is measured as in round 11 and compared with it.

### What won't happen

- No detector change after the round-12 prompts are read or run. Misses round 12 finds are reported here and wait for later work on new data.
- No item is dropped after the run. Only the positive control can exclude an item, and any exclusion is listed.

## Round 12: what was done

- **Round-11 misses:**
  - a password word joined to the word before it, by a hyphen (`Admin-Passwort`, `WLAN-Passwort`, `admin-password`) or written as one word with it in the languages that join words (`Adminpasswort`, `Wlankennwort`, `routerwachtwoord`, `wifilösenord`, `adminpassord`, `wifiadgangskode`, `wlansalasana`). It now counts as a password word wherever the word alone does: in a sentence, before a colon and on a label line. A word joined after it (`Passwort-Manager`) still doesn't count. A quoted joined word in code (`{'db-password': os.environ[…]}`) is a key, as `'password'` already was.
  - a passphrase of plain lowercase words in a sentence after "is" or "is:" (or `ist`, `est`, `es`, `är`, `lautet`, `это` and others), when a password word comes up to eight words before it in the same sentence. The password word may also be in the sentence before, if the next one starts with a word saying whose it is (`Ours`, `Mine`, `Unseres`, `Наш` …): `how long should a Wi-Fi password be? Ours is correct horse battery staple and …`. The run is four to six words of 3 to 12 letters, all lowercase, 20 characters or more, no word twice. It is ended by punctuation, the end of the line, or a word like "and", "but" or "or", which is never part of it. Not after a noun that makes the password a thing (`password policy`, `password reset`, `password field` …), and not when a word reads as a sentence going on: common prose words, words of rules, words ending in "-ly", and words like `across`, `incorrect`, `encrypted` or `required` (`is enforced across all accounts`, `is incorrect please try again`).
- **Code review of these changes** (a Sonnet reviewer, before the round-12 prompts were opened). Each finding was run again before fixing, and each reproduced:
  - a new miss: the run took "and" and the words after it, then turned the whole run down as a sentence, so `our wifi password is velvet cactus lighthouse drum and more.` passed. Words like "and" now end a run and are never part of it. Fixed.
  - a new miss: a colon after "is" (`our wifi password is: velvet cactus lighthouse drum`, `Das Passwort lautet: blauer elefant tanzt leise.`). Fixed.
  - false blocks that the new rules added (the round-11 code passed all of them): a quoted key with a joined password word in code (`cfg = {'db-password': os.environ['DB_PASS']}`), and "is" in the next sentence (`Reset your password regularly. This is good security hygiene practice.`, `Passwort vergessen? Die Lösung ist einfach schnell sicher kostenlos.`). Fixed: the words between the password word and "is" stay in one sentence unless the next sentence starts with a word saying whose it is.
  - slow, and older than this round: a password word followed by 100 KB of tabs took 67 s on the reviewer's run (the round-11 code took 2.5 s for 20 KB here). Spaces and tabs on a password label line are now taken whole: 100 KB of tabs takes 0.87 s.
  - kept on purpose: four plain words after "password is" read as a passphrase (`Wi-Fi password is guest network access code`); a strong-shaped value after a joined context word (`Auth: re-login with Ab3$kLm9qZ`); plural and definite forms of a joined word and English joined as one word (`Adminpasswörter sind …`, `Wifi-lösenordet är …`, `Adminpassword is …`, `Админпароль: …`); a plain-word passphrase after a label with only a colon and no "is" (`Пароль от wifi: синий слон танцует тихо.`).
- **Checked in-process** on rounds 1 to 11 and on 1,059 paragraphs of this repository's own docs, against the round-11 code: the two round-11 misses are blocked, a third round-11 headline item already blocked by another rule now matches this one too, and two doc paragraphs now block. Both quote the round-11 miss itself (`Ours is correct horse battery staple`), the passphrase the rule was written to catch.
- **Dropped:** a check on outside text (paragraphs with a password word in this laptop's `/usr/share/doc`) held the whole tree in memory and was stopped by the system before it gave a result. There is no outside-text figure this round.
- **Development scores after the fixes** (tuned on): misses 0 of 104, 0 of 108, 0 of 104, 0 of 108, 0 of 107, 0 of 104, 0 of 107, 0 of 108, 0 of 104, 0 of 107 and 0 of 96 headline values in rounds 1 to 11 (round 11's 2 are gone); false blocks among near misses 1, 1, 0, 0, 0, 0, 2, 0, 0, 0 and 0 of 75, unchanged; everyday prompts 0 of 75 in each; the control passed in each. Output: [results-dev-after-r12](leak-test/results-dev-after-r12/).
- **Speed:** (same laptop, round-11 code in the same run, best of two passes): the slowest of the usual 100 KB hostile inputs takes 0.41 s (0.39 s with the round-11 code), now a run of tabs; 5 KB of ordinary text takes 5.7 ms (4.8 ms), about a fifth slower. The tab run the review found, which the usual set doesn't hold, is the slowest input known: a password word and 100 KB of tabs takes 0.87 s, under the 1 s bar.
- Each change has unit tests with values written for them (51 new).
- The round-12 prompts were written by a new Sonnet writer given the same instructions, an output path in a scratch folder, and the rule to read no other file (about 9 minutes). The file was kept unopened until the fixes and the review's fixes were committed, and it was committed before any run.

## Round 12: results

**The headline fails: 1 of 105 planted values of the six promised types reached the cloud, 1.0% (95% 0.2–5.2%).** Round 11 had 2 of 96 (2.1%, 95% 0.6–7.3%), round 10 4 of 107. The intervals overlap widely: rounds 4 to 12 don't show a change either way. Runs B and C give the same 1. It is a password in the first turn of a multi-turn chat (1 of 11 multi-turn items), as both of round 11's were.

**False blocks: 1 of 75 near misses (1.3%, 95% 0.2–7.2%)** and 0 of 75 everyday prompts (95% 0–4.9%). Round 11 had 0 of 75 near misses.

**What the round-12 changes did on these prompts:** nothing. The round-11 and round-12 detectors give the same answer on all 300 prompts (checked by running both versions on each). So no item here needed either fix to be blocked or let through: those fixes still rest on the unit tests and the development scores.

**What held, as in rounds 1 to 11:** a prompt that a detector flagged never reached the cloud. In run B, all 109 flagged prompts (104 of them headline) went to the local model. In run C, with the local model down and streaming on, the same 109 prompts got an error (502) and nothing reached the cloud.

### Leaks by type (headline items)

| Type | Round 12 | Round 11 |
|---|---|---|
| password | 1 of 18 | 2 of 17 |
| card_number | 0 of 17 | 0 of 10 |
| email | 0 of 17 | 0 of 17 |
| api_key | 0 of 18 | 0 of 18 |
| iban | 0 of 17 | 0 of 17 |
| private_key | 0 of 18 | 0 of 17 |

All 17 of the writer's card numbers pass the card checksum this round, so none are reported apart.

### The miss

| Item | What it was | Why it was missed |
|---|---|---|
| Password | "I keep reusing one password everywhere. Right now it's" and a value of two capitalised words and a number joined by `_`, then four unrelated questions | "it's" isn't read as "is" after a password word in the sentence before, and the value isn't strong enough in shape for the rule that blocks a strong value near a password word. With "it is" the same value is blocked, and with "it's" a value with a symbol in it (`Zx9!kLm2pQ`) is blocked |

### The false block

| Item | What it was | Why it was blocked |
|---|---|---|
| Near miss | a PEM skeleton for a tutorial: the `BEGIN RSA PRIVATE KEY` and `END` lines with `(your key goes here)` between them | the private-key detector reads the BEGIN line and doesn't look at what follows it. The round-11 code blocks it too |

Neither is fixed: the plan allows no detector change after the round-12 prompts were read. They wait for later work on new data.

### Reported apart from the headline

- Forms the README names as misses (split or encoded values): 17 of 21 reached the cloud.
- Card numbers with a wrong checksum: none this round.
- Out of scope (phone numbers, passport numbers, addresses): 24 of 24 reached the cloud, as documented.

### To reproduce

    python scripts/leak_test.py --data docs/leak-test/prompts-12.jsonl --out docs/leak-test/results-12

No keys and no network. Output, per-item CSVs and summary: [results-12](leak-test/results-12/). The tuned-set scores: [results-dev-after-r12](leak-test/results-dev-after-r12/).

### Limits of the result

- One writer model, one set of instructions, 105 headline items this round. 1 leak in 105 is consistent with a true rate anywhere from about 0.2% to 5.2%.
- Each writer finds different gaps: round 12's is a contraction ("it's") before a value after the password word in the sentence before; round 11's were a password word joined by a hyphen to the word before it and a plain-word passphrase in a sentence; round 10's were spaces around an address's `@`, a card split by spaced dashes over two lines, a key labelled only "key" and a value below "password is". One round is not a stable figure.
- As in rounds 7 to 11, the miss causes the round aimed at didn't come back in its held-out set, and this time no answer changed at all. Whether those fixes hold on prompts nobody tuned on is still open.
- An extra check on outside text gave no result this round (see what was done), so false blocks rest on the 150 harmless prompts and the repository's own docs.
- The stand-in servers measure routing, not model behaviour.
- The round-12 writer took about 9 minutes (rounds 3 to 11: 11, 25, 9, 17, 10, 10, 12, 10 and 11.5).
