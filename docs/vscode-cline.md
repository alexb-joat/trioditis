# VS Code with Cline

Use Trioditis as the model provider of [Cline](https://marketplace.visualstudio.com/items?itemName=saoudrizwan.claude-dev), a free, open-source coding agent for VS Code: your provider keys stay in Trioditis, and every step is routed, checked against your spending caps and logged (give your cloud models [a price](spending-and-limits.md#spending-caps-and-call-history), or their calls count $0).

[← Back to the README](../README.md)

---

1. Start Trioditis (`trioditis serve`, or the background service).
2. In VS Code: Extensions → **Cline** → Install. In Cline's settings choose:
   - **API Provider:** OpenAI Compatible
   - **Base URL:** `http://127.0.0.1:8787/v1`
   - **API Key:** your `TRIODITIS_API_KEY` from `.env` (any text if you haven't set one)
   - **Model ID:** `auto` or `route/code`

**Cline edits files without asking by default** (it does ask before commands, unless you once turned on its old YOLO or approve-all setting). To be asked before each edit, turn off **Edit files** under Auto-approve in Cline; **Fetch web content** and **Use MCP servers** are on by default too. Read in [the source of Cline 4.1.30](https://github.com/cline/cline/blob/v4.1.30/apps/vscode/src/shared/AutoApprovalSettings.ts) on 30 December 2026, not tried in VS Code.

**`auto` or `route/code`:** Cline's task text is short ("create hello.txt with one line"), so the words alone rarely say "code". The tools it offers do: a route's `tool_keywords` (the example config gives the `code` route `editor`, `read_file`, `run_command` and others) are matched against the request's tool names, so `auto` sends Cline to `code`, and later turns of the same task stay there even when they say only "proceed". `route/code` skips the guess entirely and still falls back down the route's list. Cline uses native tool calling, so only models with `capabilities: [tools]` are eligible; the others are skipped with a reason you can see in `trioditis explain` or in Lunete.

**Local models and context.** Cline sends 3–4k tokens before you type anything, and every tool result adds to it. Ollama's default context window depends on the GPU memory it finds: 4k, 32k or 256k tokens (`ollama serve --help`, Ollama 0.40), and `ollama ps` shows the window each loaded model got. A longer prompt is cut *silently*: Ollama drops the oldest messages first (it keeps the system prompt) and, if the rest still doesn't fit, keeps its first few tokens and the newest ones, so a local model "forgets" the task. Measured with Ollama 0.40 and `llama3.2:3b` on a machine without a usable GPU (27 November 2026, 3 requests, default window 4,096): a 3,918-token prompt went through whole; a 7,248-token one came back HTTP 200 with 2,050 prompt tokens, about half the window, and the wrong answer. Only Ollama's own log said `truncating input prompt`. Raise it once, for example to 16384: on Linux run `sudo systemctl edit ollama`, add `Environment="OLLAMA_CONTEXT_LENGTH=16384"` under `[Service]`, then `sudo systemctl restart ollama`; on macOS and Windows use the context length setting in the Ollama app. The example config's `context_tokens: 16384` assumes that value, so keep the two equal. In Cline, under Model Configuration, set **Context Window Size** to the same number, so that it plans for the window a local model really has. 16384 is a modest start: Ollama advises [at least 64000 tokens for coding tools](https://docs.ollama.com/context-length) (read 30 December 2026), which takes more memory; if you raise it, raise `context_tokens` with it. `trioditis check` compares them for each model Ollama has loaded, and says so when Ollama's window is the smaller one. Trioditis compares the tokens a provider reports with what it sent and marks a decision `prompt_truncated` when they differ a lot; Lunete shows that reason. A 3B model answers Cline in 10–20 s on a laptop CPU; a 7B model takes longer and may hit the 120 s `upstream_timeout_s` on the first, uncached call. Keep a strong cloud model first in the `code` route when you have a key; local models shine on the quick and writing routes.

`python scripts/vscode_replay.py` sends the request shapes Cline really uses (`tests/fixtures/cline_request.json`) to a running router and checks the stream, usage and routing, with no VS Code involved.

See every routing decision live: [Lunete](https://github.com/alexb-joat/lunete) reads the decision log (route, model, tokens; never prompts) and shows it as a game-like map of your work.
