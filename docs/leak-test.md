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

## Results

Not run yet.
