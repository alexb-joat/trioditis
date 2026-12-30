# OpenCode

Use Trioditis as the model provider of [OpenCode](https://github.com/anomalyco/opencode), an open-source coding agent for the terminal: your provider keys stay in Trioditis, and every step is routed, checked against your spending caps and logged (give your cloud models [a price](spending-and-limits.md#spending-caps-and-call-history), or their calls count $0).

[← Back to the README](../README.md)

---

1. Start Trioditis (`trioditis serve`, or the background service).
2. Put this in `~/.config/opencode/opencode.jsonc`, or in `opencode.jsonc` in one project's folder. If the file exists, add the `trioditis` block under its `providers`:

   ```jsonc
   {
     "$schema": "https://opencode.ai/config.json",
     "model": "trioditis/auto",
     "providers": {
       "trioditis": {
         "name": "Trioditis",
         "package": "@opencode/ai/providers/openai-compatible",
         "settings": { "baseURL": "http://127.0.0.1:8787/v1", "apiKey": "any-text" },
         "models": {
           "auto": { "name": "Trioditis auto", "capabilities": { "tools": true }, "limit": { "context": 16384, "output": 4096 } },
           "route/code": { "name": "Trioditis code", "capabilities": { "tools": true }, "limit": { "context": 16384, "output": 4096 } }
         }
       }
     }
   }
   ```

   If you set a `TRIODITIS_API_KEY`, write `"apiKey": "{env:TRIODITIS_API_KEY}"` and set that variable in the shell that starts OpenCode.
3. Run `opencode` in your project. To check the connection first: `opencode run "say hi"`, then `trioditis usage --by client` lists `opencode`.

This is the config format of OpenCode 2. The older `opencode-ai` package on npm is version 1 and is not tested here.

**`auto` or `route/code`:** OpenCode's tools are named `edit`, `write`, `shell` and so on, which the example config's `code` route lists in `tool_keywords`, so `auto` usually sends a task to `code`; a task full of another route's keywords can still go there, and `route/code` makes it sure. Beside the first turn OpenCode also asks for a session title, without tools, and `auto` routes that small request on its own. In Trioditis 1.4.0 and earlier the title request could move the whole task to its own route: use `route/code` there.

**Use a strong model for `code`.** OpenCode's first turn was about 5,500 tokens for a one-line task, nearly all of it instructions and tool descriptions. In one run on a laptop CPU (24 December 2026, `qwen2.5-coder:7b`, Ollama, a 16,384-token window), reading that took longer than the 120 s `upstream_timeout_s` twice; the third try answered after 78 s, but wrote the tool call as plain text, so no file was made. Smaller local models and cloud models were not tried with OpenCode. `limit.context` tells OpenCode the model's window: 16384 matches the example config's local models (see [Local models and context](vscode-cline.md)); raise it, and `output`, if your `code` route has only larger ones.

**OpenCode edits without asking by default.** To be asked before every edit and command, add this next to `providers`:

```jsonc
"permissions": [
  { "action": "edit", "resource": "*", "effect": "ask" },
  { "action": "shell", "resource": "*", "effect": "ask" }
]
```

**What does not go through Trioditis.** Only model calls do. OpenCode's `websearch` tool and its web fetching (a `webfetch` tool in 2.6, `fetch()` inside Code Mode from 2.7) reach the web directly, and its model list also offers OpenCode's own hosted models: a session switched to one of those skips your caps, your log and the local-only rule for private prompts.

**Tested** on Linux with OpenCode 2.6.7: this config, `auto`, `route/code`, the API key from the environment, the two permission rules, and a prompt with a card number staying on local models. Those checks used a scripted stand-in for the model, so they show the connection and the routing, not how well a model codes.
