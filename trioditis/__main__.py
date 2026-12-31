# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Command line entry point: python -m trioditis [init|serve|check|explain|eval-routes|oversee|results|hardware|usage|plan|prices|refit|reinforce|migrate]."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import re
import stat
import sys
import textwrap
import time
from collections.abc import Iterable, Sequence
from pathlib import Path

from . import __version__, asyncrun, envvars
from .config import ConfigError, key_warnings, load_config
from .envvars import env, env_flag
from .privatefile import beside, refusal
from .security import assert_safe_bind

DEFAULT_PICKER = "qwen2.5-coder:7b"            # `results`: the picker the example config suggests
DEFAULT_LOCAL_URL = "http://localhost:11434/v1"
# On stop, requests still open get this long to finish, then they are closed and serve exits cleanly.
# Without it uvicorn waits for every open stream, and a Claude Code session keeps one open, so systemd
# killed serve after its 90 s. Kept under Docker's 10 s stop timeout.
STOP_GRACE_S = 5


class QuietStopCut(logging.Filter):
    """Drops uvicorn's traceback for a request that STOP_GRACE_S ran out on. Its "Cancel 1 running
    task(s), timeout graceful shutdown exceeded" line already says so, and a traceback reads as a
    crash to someone reading the log (and to the bug harvest). Matched on uvicorn's own wording, so
    any other cancellation still prints in full."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not (isinstance(exc, asyncio.CancelledError) and "timeout graceful shutdown" in str(exc))

_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)$")
_ENV_QUOTED = re.compile(r"""^(['"])(.*?)\1(?:\s+#.*)?$""")  # the closing quote is the last one, or has a note after it


def load_dotenv(path: str | Path = ".env") -> list[str]:
    """Minimal, dependency-free .env loader (same behaviour on Linux and Windows).

    KEY=VALUE lines, with two rules python-dotenv and Docker Compose share: `export ` before the name is
    allowed, and ` # note` after a value is a note (a # inside quotes or without a space before it
    belongs to the value). Only a short list of TRIODITIS_ names is set here; a key is set when the config
    names it and it ends in _KEY or _TOKEN, and other names are not read (trioditis/envvars.py). Never
    overrides variables already set in the environment; values are not
    executed or expanded. A skipped line is named by its number only: its text may be a key.
    """
    p = Path(path)
    envvars.reset(str(p))
    loaded = []
    # Stop here rather than go on without the file: without its TRIODITIS_API_KEY the router would answer everyone.
    try:
        try:
            mode = p.stat().st_mode  # not is_file(): from Python 3.14 it says False for a file it may not look at
        except (FileNotFoundError, NotADirectoryError):
            return []
        if not stat.S_ISREG(mode):
            return []
        if os.name == "posix" and mode & (stat.S_IRWXG | stat.S_IRWXO):
            print(f"warning: {p} is readable by other users; run: chmod 600 {p}", file=sys.stderr)
        text = p.read_text(encoding="utf-8-sig")
    except UnicodeDecodeError:  # its own text quotes a byte of the file, which may be a key's
        sys.exit(f"error: can't read {p}: it is not UTF-8 text. Save it as UTF-8 (in Notepad: Save as, Encoding: UTF-8)")
    except OSError as err:
        sys.exit(f"error: can't read {p}: {err.strerror or err}")
    if "\0" in text:  # UTF-16 without a mark reads as UTF-8 with NULs, and every line would be skipped
        number = len(text[:text.index("\0") + 1].splitlines())
        sys.exit(f"error: {p} line {number} holds a NUL byte, so it can't be read. Save the file as plain UTF-8 text")
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        m = _ENV_LINE.match(line)
        if not m:
            print(f"warning: {p} line {number} is skipped: it is not NAME=value (letters, digits and _ in the name)",
                  file=sys.stderr)
            continue
        key, value = m.group(1), m.group(2).strip()
        before = value[1:-1] if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"" else value
        if quoted := _ENV_QUOTED.match(value):
            value = quoted.group(2)
        elif value[:1] in ("'", '"'):  # kept as it is: a sign-in key that vanished would leave the router open
            print(f"warning: {p} line {number}: the quote that opens the value is not closed at its end, so it is "
                  f"read as part of the value", file=sys.stderr)
        else:
            value = re.sub(r"^#(?:\s.*)?$|\s+#.*", "", value)
        if envvars.offer(key, value, number, before):
            loaded.append(key)
    return loaded


def missing_config(path: str) -> str:
    """The first error a new user may see (`serve` outside the folder `init` made): say what to do."""
    where = Path(path).resolve()
    return (f"no config at {where}\n"
            f"  Trioditis reads config.yaml and .env from the current folder.\n"
            f"  First time? Run `trioditis init --dir ~/trioditis`, then `cd ~/trioditis`.\n"
            f"  Already set up? `cd` to that folder, or pass `--config /path/to/config.yaml` "
            f"(or set TRIODITIS_CONFIG).")


def _port(text: str) -> int:
    try:
        port = int(text)
    except ValueError:
        port = 0
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"{text!r} is not a port number from 1 to 65535 (from --port or TRIODITIS_PORT)")
    return port


def _days(text: str) -> int:
    try:
        days = int(text)
    except ValueError:
        days = 0
    if days < 1:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of days, 1 or more")
    return min(days, int(time.time() // 86400))  # back to 1970; further and the clock functions raise


def build_parser() -> argparse.ArgumentParser:
    """Every command and flag. docs/compatibility.md lists each one with its label (tests/test_contract.py)."""
    ap = argparse.ArgumentParser(prog="trioditis")
    ap.add_argument("--config", default=env("CONFIG", "config.yaml"),
                    help="the config file, given before the command (default: config.yaml in the current folder; "
                         "env TRIODITIS_CONFIG)")
    ap.add_argument("--version", action="version", version=f"trioditis {__version__}")
    sub = ap.add_subparsers(dest="cmd")

    i = sub.add_parser("init", help="write config.yaml, naming your local models, and .env (never overwrites)")
    i.add_argument("--dir", default=".", help="folder to set up (default: the current one)")
    i.add_argument("--no-detect", action="store_true",
                   help="write the example config without asking the local model servers which models they have")

    s = sub.add_parser("serve", help="run the router (default)")
    s.add_argument("--host", default=env("HOST", "127.0.0.1"),
                   help="address to listen on (default: 127.0.0.1, this computer only; any other needs a "
                        "TRIODITIS_API_KEY of 32 or more characters; env TRIODITIS_HOST)")
    s.add_argument("--port", type=_port, default=env("PORT", "8787"),  # argparse runs _port on the default too
                   help="port to listen on (default: 8787; env TRIODITIS_PORT)")
    s.add_argument("--quiet", action="store_true", default=env_flag("QUIET"),
                   help="don't print a line per request (route, model, where it ran); env TRIODITIS_QUIET=1")

    w = sub.add_parser("watch", help="experimental: follow the decision log: one line per request with its route, model and where it "
                                     "ran (no prompt text)",
                       description="Show the last requests from the decision log, then each new one as `serve` "
                                   "answers it: the same line `serve` prints (time, route, model, provider, local or "
                                   "cloud, time taken, tokens, the detectors that kept a prompt local). Never prompt "
                                   "text. For a `serve` that runs as a service. Ctrl+C stops.")
    w.add_argument("-n", "--lines", type=int, default=10, help="how many past requests to show first (default: 10)")
    w.add_argument("--no-follow", dest="follow", action="store_false", help="show the past requests and stop")
    w.add_argument("--log", default=None, help="the decision log to read (default: the config's logging.path)")

    t = sub.add_parser("trust", help="experimental: allow a provider's key and prompts to go to its address")
    t.add_argument("provider", nargs="?", help="the provider's name in config.yaml")
    t.add_argument("--current-data", action="store_true",
                   help="go on with the data folder and database in use, though .env names others (cloud calls are held until then)")
    t.add_argument("--remove", action="store_true", help="take the permission back")

    sub.add_parser("check", help="validate the config, ask local servers which models they have, show which cloud keys are set")

    e = sub.add_parser("explain", help="show which model a prompt would go to (no model call)")
    e.add_argument("prompt", help="the prompt, in quotes")

    ev = sub.add_parser("eval-routes", help="how often the router picks the right route, against a labelled CSV "
                                             "(no chat model is called); with --log, the route picker against the "
                                             "router on your own requests",
                        description="Grade the router's route choice on a labelled CSV: columns prompt and expected_route "
                                    "(UTF-8, header in row 1; other columns are ignored). Prints accuracy with a 95% interval, "
                                    "accuracy per route and a confusion table, for keywords alone and, when the config has "
                                    "embeddings and the local provider answers, keywords plus embeddings. With 20 or more rows it "
                                    "then picks embeddings.threshold on half the rows, scores it against yours on the other "
                                    "half (exact sign test) and records a proposal in the notebook only when the gain is "
                                    "unlikely to be chance. Changes nothing in the config. The only network call is to the "
                                    "configured local embeddings provider. With --log instead of --labels it grades nothing: "
                                    "it counts, from the decision log, how often the route picker and the router disagreed.")
    what = ev.add_mutually_exclusive_group(required=True)
    what.add_argument("--labels", metavar="FILE", help="the labelled prompts (CSV with prompt, expected_route)")
    what.add_argument("--log", nargs="?", const="", default=None, metavar="FILE",
                      help="instead of labels, read the decision log (default: the config's logging.path) and count, for "
                           "requests classified with `route_picker:` on, how often the picker answered, how often it and "
                           "the router disagreed and what the disagreements cost; reads files only, writes nothing")
    ev.add_argument("--config", default=argparse.SUPPRESS, metavar="FILE",
                    help="the config to grade (default: TRIODITIS_CONFIG or config.yaml; same as the option before the command)")
    ev.add_argument("--notebook", default=None, metavar="FILE", help="where a threshold proposal goes (default: trioditis-notebook.jsonl in the data folder, "
                                                                      "~/.trioditis or $TRIODITIS_HOME)")
    ev.add_argument("--dry-run", action="store_true", help="show the proposal that would be recorded, write nothing")
    ev.add_argument("--compare-threshold", type=float, default=None, metavar="VALUE",
                    help="instead of the sweep, score this embeddings.threshold against the config's on every row "
                         "(for a value chosen on other labels; nothing is proposed or written)")

    ov = sub.add_parser("oversee", help="experimental: an overseer judges each logged effort decision against what followed "
                                        "in Claude Code's transcript and writes oversight.jsonl; the judge is the only "
                                        "network call (--dry-run calls nothing)",
                        description="Reads the effort turns in shadow.jsonl that were not reviewed yet (effort.claude_code: "
                                    "shadow or apply), finds each in Claude Code's transcript, and asks a judge which "
                                    "effort the turn needed, given the prompt (cut to 2,000 characters), what followed "
                                    "(tool calls, errors, output tokens, minutes) and the start of the next message. "
                                    "Verdicts go to oversight.jsonl beside the decision log, with a reason of at most 20 "
                                    "words. The default judge is `claude -p --model sonnet` on your subscription, which "
                                    "sends the prompt text to Anthropic, where the session already sent it; "
                                    "--judge ollama:<model> keeps everything on this machine.")
    ov.add_argument("--judge", default="claude", metavar="claude|ollama:MODEL",
                    help="who judges (default: claude, `claude -p --model sonnet` with no tools); ollama:MODEL asks a local "
                         "model through a local provider")
    ov.add_argument("--max-calls", type=int, default=6, metavar="N",
                    help="at most N judge calls of up to 10 cases each (default 6)")
    ov.add_argument("--timeout", type=float, default=300.0, metavar="SECONDS", help="per judge call (default 300)")
    ov.add_argument("--dry-run", action="store_true",
                    help="say how many cases would be sent and show one with each text replaced by its length; call and write nothing")
    ov.add_argument("--log", default=None, metavar="FILE", help="the shadow log to read (default: shadow.jsonl beside the config's logging.path)")
    ov.add_argument("--claude-home", default=None, help=argparse.SUPPRESS)

    rs = sub.add_parser("results", help="measure the route picker and the router on this machine and write the numbers "
                                        "to a file you may share (local server only; no config needed)",
                        description="Run the route picker and the router on the public held-out set (315 labelled prompts "
                                    "shipped with Trioditis) with the shipped settings, time the picker by prompt length, and "
                                    "write the numbers to a JSON file, printed in full. Every prompt goes to the local server "
                                    "at --base-url and nowhere else; your config.yaml is not read. The file holds numbers, "
                                    "model names and digests, versions, a hardware summary and the date; never prompts, "
                                    "paths, user or host names. At the end it asks whether to share the numbers on GitHub "
                                    "(default No): yes opens the filled-in form in your browser and you press Submit.")
    rs.add_argument("--model", default=DEFAULT_PICKER, metavar="MODEL",
                    help="the picker model on the local server (default: %(default)s; load it there first, for "
                         "Ollama with ollama pull)")
    rs.add_argument("--base-url", default=DEFAULT_LOCAL_URL, metavar="URL",
                    help="the local OpenAI-style server; must be on this machine (default: %(default)s)")
    rs.add_argument("--embeddings-url", default=None, metavar="URL",
                    help="a second local server for the embeddings model (nomic-embed-text), when the one at --base-url "
                         "doesn't serve it, as with llama.cpp's llama-server, which serves one model per process; must "
                         "be on this machine (default: --base-url)")
    rs.add_argument("--own-labels", default=None, metavar="FILE",
                    help="also run both on your own labelled prompts (CSV with prompt, expected_route using the routes "
                         "code, reasoning, writing, quick); only counts go in the file")
    rs.add_argument("--out", default="trioditis-results.json", metavar="FILE",
                    help="where the results go; an earlier file there is replaced (default: %(default)s)")
    rs.add_argument("--answers", default=None, metavar="FILE",
                    help="also write the route the picker named for each public held-out prompt, by row number, to compare "
                         "two models prompt by prompt (no prompt text; never your own labelled prompts; not shared; "
                         "default: not written)")
    rs.add_argument("--no-share", action="store_true", help="don't ask about sharing (it is never asked when not run in a terminal)")

    mg = sub.add_parser("migrate", help="move Trioditis's files from the old shared folder (~/.hlidskjalv) to "
                        "~/.trioditis, leaving a link at each old path; `serve` also does this when it starts "
                        "(no config needed)")
    mg.add_argument("--dry-run", action="store_true", help="show what would move or be copied, write nothing")
    mg.add_argument("--to-postgres", action="store_true", help="instead, copy the calls in metrics.db into the Postgres "
                    "database TRIODITIS_DATABASE_URL names, so spend, caps and reports carry over; the file is only read, "
                    "and running it again adds only what is new")
    mg.add_argument("--db", default=None, metavar="FILE", help="with --to-postgres: the file to copy (default: metrics.db in the data folder)")

    h = sub.add_parser("hardware", help="detect hardware and suggest local models (no config change)")
    h.add_argument("--json", action="store_true", help="machine-readable output")

    u = sub.add_parser("usage", help="calls, tokens and spend from the metrics database (no config needed)")
    u.add_argument("--since", default="24h", help="30m, 24h, 7d, today, month or YYYY-MM-DD (default 24h)")
    u.add_argument("--until", default=None, help="same forms as --since; default now")
    u.add_argument("--by", default=None, help="model, route, provider, client, session or day (default model); "
                                               "with --plan: model-effort (default), model, effort, day, source, "
                                               "person or agent")
    u.add_argument("--session", default=None, help="only this X-Session-Id (matched by its hash)")
    u.add_argument("--db", default=None, help="an SQLite metrics database (default: $TRIODITIS_DATABASE_URL if set, else metrics.db in the data folder)")
    u.add_argument("--outcomes", action="store_true",
                   help="rates with 95%% intervals instead of spend: errors, answers cut off at the length "
                        "limit, answers asked again within 2 minutes, prompt tokens served from cache")
    u.add_argument("--plan", action="store_true",
                   help="plan usage instead of API calls: messages and tokens per model and effort, and how far "
                        "each plan meter rose (fill it with `trioditis plan import`)")
    u.add_argument("--json", action="store_true", help="machine-readable output (always includes the rates)")

    pl = sub.add_parser("plan", help="experimental: plan usage: what a subscription's chats and agents used (no config needed)")
    pl_sub = pl.add_subparsers(dest="plan_cmd", required=True)
    pi = pl_sub.add_parser("import", help="import token counts and meter readings; with no arguments, what the "
                                          "config's plan: section names (the daily timer runs it that way)")
    pi.add_argument("file", nargs="?", help="a plan-usage.v1 events file")
    pi.add_argument("--claude-code", action="store_true",
                    help="token counts from Claude Code's transcripts (~/.claude, or $CLAUDE_CONFIG_DIR); no text is kept")
    pi.add_argument("--claude-home", default=None, help=argparse.SUPPRESS)
    pi.add_argument("--meter", nargs="?", const="", default=None, metavar="FILE",
                    help="plan meter readings (plan-meter.v1 or snapshots); without FILE, plan.meter_file")
    pi.add_argument("--db", default=None, help="an SQLite metrics database (default: $TRIODITIS_DATABASE_URL if set, else metrics.db in the data folder)")
    pi.add_argument("--dry-run", action="store_true", help="show what would be imported, write nothing")

    pr = sub.add_parser("prices", help="experimental: manage prices.json in the data folder")
    pr_sub = pr.add_subparsers(dest="prices_cmd", required=True)
    imp = pr_sub.add_parser("import", help="take cloud model prices from a provider-facts file, with their sources")
    imp.add_argument("facts", help="a provider-facts.v1 JSON file (for example from `ninshubur export provider-facts`)")
    imp.add_argument("--prices", default=None, help="prices file to update (default: prices.json in the data folder, ~/.trioditis or $TRIODITIS_HOME)")
    imp.add_argument("--dry-run", action="store_true", help="show the changes, write nothing")

    rf = sub.add_parser("refit", help="experimental: refit rates, latency and drift charts from the call record, and check the "
                                      "model facts (changes nothing the router uses)")
    rf.add_argument("--days", type=_days, default=28, help="window to fit, in days (default 28)")
    rf.add_argument("--db", default=None, help="an SQLite metrics database (default: $TRIODITIS_DATABASE_URL if set, else metrics.db in the data folder)")
    rf.add_argument("--out", default=None, help="fitted file (default: trioditis-fitted.json in the data folder, ~/.trioditis or $TRIODITIS_HOME)")
    rf.add_argument("--notebook", default=None, help="findings log (default: trioditis-notebook.jsonl in the data folder, ~/.trioditis or $TRIODITIS_HOME)")
    rf.add_argument("--prices", default=None, help="prices file to compare (default: prices.json in the data folder, ~/.trioditis or $TRIODITIS_HOME)")
    rf.add_argument("--json", action="store_true", help="print the fitted document")
    rf.add_argument("--dry-run", action="store_true", help="show the result, write nothing")

    rn = sub.add_parser("reinforce", help="experimental: the reinforcement loop: gate a routing change on your labelled prompts, "
                                          "or take an adopted one back (off unless the config has `reinforce:`)",
                        description="Routing values the loop adopts live in trioditis-adopted.json in the data folder, never "
                                    "in config.yaml, and only two can move: embeddings.threshold (inside 0.35 to 0.55, "
                                    "0.05 a step) and whether the route picker's route is served. A change has to pass "
                                    "the gate: right on more rows of your labelled gate set (config reinforce.labels) "
                                    "than the setting in force, with the 95% interval of the paired difference above "
                                    "-5 points. Network calls: the config's local embeddings provider and local route "
                                    "picker; nothing else.")
    rn_sub = rn.add_subparsers(dest="reinforce_cmd", required=True)
    rr = rn_sub.add_parser("run", help="gate each candidate on the labelled gate set and adopt the first that passes "
                                       "(at most one change a day, and only when the logs hold the 10 days the watch "
                                       "needs for its baseline)")
    rr.add_argument("--dry-run", action="store_true", help="show the verdict, write nothing")
    rv = rn_sub.add_parser("revert", help="take back the last adopted value (works with the loop on or off)")
    rv.add_argument("--all", action="store_true", help="take back every adopted value: back to the config.yaml values")
    rv.add_argument("--dry-run", action="store_true", help="show what would be taken back, write nothing")
    return ap


def _never_fail_to_print() -> None:
    """A console that can't show a character (Windows, output sent to a file) gets `\\uNNNN`, not a traceback."""
    if getattr(sys.stdout, "errors", None) == "strict" and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="backslashreplace")


def main(argv: list[str] | None = None) -> None:
    try:
        try:
            _command(argv)
        finally:
            if sys.stdout is not None:
                sys.stdout.flush()  # a reader that left shows here, not as "Exception ignored" at exit
    except KeyboardInterrupt:
        sys.exit(130)
    except BrokenPipeError:  # `| head`: nothing more to say, and the flush at exit must not try again
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        sys.exit(1)


def _command(argv: list[str] | None) -> None:
    load_dotenv(env("ENV_FILE", ".env"))  # before the parser: its defaults read TRIODITIS_PORT and QUIET from .env too
    if ignored := envvars.ignored_own():
        print(f"warning: {ignored}", file=sys.stderr)
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd is None:  # no command is `serve`, with its options' defaults (TRIODITIS_HOST, TRIODITIS_PORT)
        args = parser.parse_args([*(sys.argv[1:] if argv is None else argv), "serve"])
    if args.cmd not in ("serve", "watch"):  # those two print through showwork.say, which has its own "->" for "→"
        _never_fail_to_print()
    if args.cmd == "usage":  # reads the metrics database only: works without a config
        sys.exit(plan_report(args) if args.plan else usage_report(args))
    if args.cmd == "plan":  # reads only the config's plan: section, and only when it needs it
        from .config import load_plan_settings
        from .plan import run as plan_run
        try:
            settings = load_plan_settings(args.config)
        except (OSError, ConfigError, ValueError) as err:
            sys.exit(f"config error in {args.config}: {err}")
        sys.exit(plan_run(args, settings))
    if args.cmd == "migrate":  # the data folder, and with --to-postgres the database: works without a config
        if args.to_postgres:
            from trioditis_metrics.copycalls import run as copy_run
            sys.exit(copy_run(args.db, args.dry_run))
        if args.db is not None:
            parser.error("--db names the file for --to-postgres; without that, migrate moves the whole data folder")
        from .migrate import run as migrate_run
        sys.exit(migrate_run(args))
    if args.cmd == "init":  # creates the config: obviously works without one
        sys.exit(init_folder(Path(args.dir), detect=not args.no_detect))
    if args.cmd == "results":  # measures with the shipped settings: never reads config.yaml
        from .measure import run as results_run
        sys.exit(results_run(args))
    try:
        cfg = load_config(args.config)
    except FileNotFoundError:
        sys.exit(missing_config(args.config))
    except (OSError, ConfigError) as err:
        sys.exit(f"config error in {args.config}: {err}")

    if args.cmd == "trust":
        from . import trust
        print(trust.run(cfg, args))
        sys.exit(0)

    if args.cmd == "watch":
        from .showwork import watch
        path = args.log or cfg.logging.path
        if not path:
            sys.exit("error: logging.path is null in the config, so there is no decision log to follow. Set it "
                     "(default logs/decisions.jsonl) and restart serve, or pass --log")
        try:
            sys.exit(watch(Path(path), lines=args.lines, follow=args.follow))
        except KeyboardInterrupt:
            sys.exit(0)
        except OSError as err:  # a folder, or not ours to read; say() already swallows a broken console
            sys.exit(f"error: can't read the decision log {path}: {err.strerror or err}")

    if args.cmd == "check":
        print(f"config OK: {len(cfg.models)} models, {len(cfg.routes)} routes")
        for line in (*cfg.warnings, *key_warnings(cfg), *_log_lines(cfg.logging.path)):  # unknown keys: a typo here would silently keep a default
            print(f"warning: {line}")
        from .localcheck import local_states, unlisted, window_lines
        # Local servers are asked once each (a model listing); cloud providers are never contacted.
        # Exit code: 0 whatever the states, as for a missing key: `check` reports, `serve` decides.
        listings: dict = {}
        states, notes = local_states(cfg, listings=listings)
        away = _away(cfg, states)
        billed = _billed(cfg, away)
        short, window_notes = window_lines(cfg, [n for n, s in states.items() if s == "ready" and n not in away])
        confirmed, rows, maybe, keyed = 0, [], False, False
        for name, m in cfg.models.items():
            p = cfg.providers[m.provider]
            if p.held_url:
                state = "off: address not allowed"
            elif not p.available():
                state = f"missing ${p.api_key_env}"
            elif p.local:
                state = states[name]
            else:
                state = f"${p.api_key_env} can't be sent" if p.key_unsendable() else "key set (not tested)"
            where = "local" if p.local else "cloud"
            if name in away and p.available():
                where, state = "remote", f"{away[name]}: gets no local-only prompt"
                if name in billed:
                    state += "; counted as cloud" + ("" if billed[name] else ", no price known")
            confirmed += state == "ready"
            maybe = maybe or state.endswith("model not checked")
            keyed = keyed or state == "key set (not tested)" or (where == "remote" and name in states)
            rows.append(f"  {name:<24} {where:<6} {state}{short.get(name, '')}")
        extra = _unlisted_lines(cfg, unlisted(cfg, listings))
        if not confirmed and not keyed:  # first, so that it is not lost under a table of rows
            print(f"no model is {'confirmed ' if maybe else ''}ready: no model in config.yaml can be counted on to answer"
                  + (", and your server has others (below)" if extra else ""))
        for row in rows:
            print(row)
        for line in extra:
            print(textwrap.fill(line, width=98, initial_indent="  ", subsequent_indent="    ",
                                break_long_words=False, break_on_hyphens=False))
        for note in [*notes, *window_notes]:
            print(textwrap.fill(note, width=98, initial_indent="  ", subsequent_indent="    ",
                                break_long_words=False, break_on_hyphens=False))
        from .localcheck import local_scope_lines
        for line in local_scope_lines(cfg):  # [] unless a local: true provider has a public address
            print(textwrap.fill(f"warning: {line}", width=98, subsequent_indent="    ", break_long_words=False,
                                break_on_hyphens=False))
        print(f"{confirmed} of {len(cfg.models)} models confirmed ready; cloud providers are never contacted")
        from .localcheck import embeddings_lines
        for line in [*_unused_lines(cfg), *([] if _helper_away(cfg, cfg.embeddings) else embeddings_lines(cfg))]:
            print(textwrap.fill(line, width=98, subsequent_indent="    ", break_long_words=False,
                                break_on_hyphens=False))
        from .localcheck import picker_lines
        for line in [] if _helper_away(cfg, cfg.route_picker) else picker_lines(cfg):  # [] unless configured
            print(line)
        from .reinforce import check_lines
        for line in check_lines(cfg):  # [] unless `reinforce:` is configured or a value is adopted
            print(textwrap.fill(line, width=98, subsequent_indent="    ", break_long_words=False,
                                break_on_hyphens=False))
        for line in _facts_lines(cfg):
            print(line)
        if billed or any(not p.local for p in cfg.providers.values()):  # the caps hold cloud calls only
            unpriced = [*[name for name, has_price in billed.items() if not has_price], *_unpriced(cfg)]
            for line in (*_caps_lines(unpriced, tuple(cfg.providers), _callable(cfg), _free(cfg, billed)), *cache_write_lines(cfg),
                         *unset_window_lines(cfg, billed)):
                print(textwrap.fill(line, width=98, subsequent_indent="    ", break_long_words=False, break_on_hyphens=False))
        from trioditis_metrics.postgres import StoreError
        try:
            store_lines = _store_lines()  # [] for the default metrics.db; else one connection to your own database
        except StoreError as err:
            store_lines = [f"warning: {err}; `serve` won't start without it"]
        for line in store_lines:
            print(textwrap.fill(line, width=98, subsequent_indent="    ", break_long_words=False, break_on_hyphens=False))
        from .migrate import check_lines as folder_lines
        for line in folder_lines():  # [] once the data folder has moved (or never needed to)
            print(textwrap.fill(line, width=98, subsequent_indent="    ", break_long_words=False,
                                break_on_hyphens=False))
        return

    if args.cmd == "reinforce":
        from . import reinforce
        sys.exit(reinforce.run(cfg, args) if args.reinforce_cmd == "run" else reinforce.revert(cfg, args))

    if args.cmd == "refit":
        from .refit import run
        sys.exit(run(cfg, args))

    if args.cmd == "prices":
        sys.exit(prices_import(cfg, args))

    if args.cmd == "explain":
        import sqlite3

        from trioditis_metrics.guard import BudgetGuard
        from trioditis_metrics.prices import Prices

        from .foresee import RecordedSpend, look_ahead
        from .router import Signals, decide
        body = {"model": "auto", "messages": [{"role": "user", "content": args.prompt}]}
        # Keyword/rule signals only here: no model is called. A local-only prompt asks the local servers for
        # their model listing, as `serve` does; prices and past latency show a route's cost or speed order.
        from . import adopted
        try:
            doc = adopted.read() if cfg.reinforce else adopted.empty()
            note = None
        except adopted.AdoptedError as err:
            doc, note = adopted.empty(), f"adopted values not used: {err}"
        live = adopted.apply(cfg, doc)  # cfg itself unless `reinforce:` is on and a value is adopted
        prices = Prices()

        async def foretold():
            d = await decide(live, body, signals=Signals(prices=prices, latency=_readonly_latency()), client=_LocalGet())
            try:
                spend = RecordedSpend()
            except sqlite3.Error as err:
                d.reasons.append(f"spending caps not checked: the call record can't be read ({err})")
                return d
            try:
                budget = BudgetGuard(spend)
                budget.providers = (*cfg.providers, "anthropic")  # as in `serve`
                budget.hold = cfg.money_hold
                await look_ahead(cfg, d, body, budget, prices)
            finally:
                spend.close()
            return d

        d = asyncrun.run(foretold())
        if note:
            d.reasons.append(note)
        d.reasons.extend(line for line in adopted.layer_lines(cfg, doc) if ": adopted " in line)
        if cfg.route_picker:
            d.reasons.append("route_picker is configured but not asked here (explain calls no model); "
                             "POST /v1/route asks it")
        print(json.dumps(d.as_dict(), indent=2))
        return

    if args.cmd == "oversee":
        from .oversee import run as oversee_run
        sys.exit(oversee_run(cfg, args))

    if args.cmd == "eval-routes":
        if args.log is not None:
            extra = [o for o, v in (("--notebook", args.notebook), ("--dry-run", args.dry_run),
                                    ("--compare-threshold", args.compare_threshold)) if v not in (None, False)]
            if extra:  # a command-line error, so exit 2 in argparse's own words
                print(f"trioditis eval-routes: error: {', '.join(extra)} goes with --labels; --log only reads the "
                      f"decision log", file=sys.stderr)
                sys.exit(2)
            from .evallog import run as eval_log
            sys.exit(eval_log(cfg, args))
        from .evalroutes import run as eval_routes
        sys.exit(eval_routes(cfg, args))

    if args.cmd == "hardware":
        import httpx

        from .hardware import build_report, detect, format_report, installed_models, load_prices

        async def listed():
            # Only local providers are queried (GET /api/tags); no proxy, no redirects.
            async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as c:
                return await installed_models(cfg, c)

        inst, errs = asyncrun.run(listed())
        rep = build_report(cfg, detect(), inst, errs, load_prices())
        print(json.dumps(rep, indent=2) if args.json else format_report(rep))
        return

    host, port = args.host, args.port
    assert_safe_bind(host)

    no_console = sys.stderr is None or sys.stdout is None
    if no_console:
        # Started without a console (pythonw.exe on Windows, some launchers):
        # send server output to a private log file instead of nowhere.
        from .privatefile import owner_only, private_dir
        private_dir("logs")
        fd = os.open(_server_log(), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        owner_only(fd)
        stream = os.fdopen(fd, "a", encoding="utf-8", buffering=1)
        sys.stdout = sys.stderr = stream

    # Before anything opens the data folder: the modules below fix their default paths when imported.
    from .migrate import at_start
    at_start()
    if cfg.money_hold:  # its text names the data folder in use, and that may just have moved
        cfg = load_config(args.config)

    unseen = (ignored,) if no_console and ignored else ()  # printed above, to a console nobody had
    for line in (*unseen, *cfg.warnings, *key_warnings(cfg), *_facts_lines(cfg)):
        print(f"warning: {line}", file=sys.stderr)
    if not all(p.local for p in cfg.providers.values()):
        for line in _caps_lines(providers=tuple(cfg.providers), free=_free(cfg)):
            if line.startswith("warning: cloud calls are held") or "price of $0" in line:  # a local model's answers would hide it
                print(line, file=sys.stderr)

    import sqlite3

    import uvicorn

    from trioditis_metrics.db import default_store, unreadable
    from trioditis_metrics.postgres import StoreError

    from .app import create_app

    try:
        app = create_app(cfg, show_work=not args.quiet)
        for line in _store_lines():
            print(line, file=sys.stderr)
    except PermissionError as e:  # typically a Docker bind mount the image's user (10001) can't write
        uid = f" (user id {os.getuid()})" if hasattr(os, "getuid") else ""
        # The full path: logs/ is relative to the folder serve runs in, which a systemd or Docker user may not know.
        where = os.path.abspath(e.filename) if e.filename else "its data or log folder"
        raise SystemExit(f"error: Trioditis can't write {where}: permission denied.\n"
                         f"  Make that folder writable for the user Trioditis runs as{uid}. In Docker on Linux, "
                         "set TRIODITIS_UID and TRIODITIS_GID in .env: docs/deployment.md#docker-optional") from None
    except StoreError as e:
        raise SystemExit(f"error: {e}") from None
    except IsADirectoryError as e:
        raise SystemExit(f"error: {e.filename} is a folder, and Trioditis keeps a file there. In Docker, a bind mount of "
                         "a file that doesn't exist makes one: mount the data folder instead. Remove the folder if it "
                         "is empty, then start again") from None
    except sqlite3.Error as e:  # a damaged metrics.db, say
        store = default_store()
        raise SystemExit(f"error: {unreadable(store, e) or f'cannot open {store}: {e}'}") from None
    _check_port_free(host, port)  # before uvicorn says "startup complete" on a port it then can't bind
    errors = logging.getLogger("uvicorn.error")
    if not any(isinstance(f, QuietStopCut) for f in errors.filters):
        errors.addFilter(QuietStopCut())
    try:
        uvicorn.run(
            app,
            host=host,
            port=port,
            server_header=False,
            date_header=False,
            proxy_headers=False,
            log_level="info",
            timeout_graceful_shutdown=STOP_GRACE_S,
        )
    except SystemExit as e:
        if e.code in (None, 0):
            raise
        # uvicorn exits 3 when it can't start (it printed why just above); the documented code is 1.
        raise SystemExit(f"error: the server could not start on {host}:{port} (the line above says why)") from None


def _server_log() -> str:
    """Where the output of a server with no console goes; nowhere when the folder ships a link to another file under that
    name, or a pipe, which would make the start wait for a reader."""
    log = "logs/server.log"
    fits = os.path.basename(os.path.realpath(log)) == "server.log" and (os.path.isfile(log) or not os.path.lexists(log))
    return log if fits else os.devnull


def _log_lines(path: str | None) -> list[str]:
    """What keeps the logs from being written, for `check`: `serve` would only say so at the first request."""
    out = []
    for log in dict.fromkeys((path, str(beside(path, "security.jsonl")))) if path else ():
        try:
            why = refusal(log)
        except OSError as err:
            why = f"it can't be read ({err.strerror or type(err).__name__})"
        if why:
            out.append(f"nothing will be added to {log}: {why}. Name another file in logging.path, or move this one away")
    return out


def _check_port_free(host: str, port: int) -> None:
    """Bind the address the way uvicorn will, and stop with one line if that fails: otherwise uvicorn
    prints "Application startup complete", then its own bind error, and exits 3."""
    import errno
    import socket
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    try:
        with socket.socket(family=family) as sock:
            if sys.platform != "win32":  # as uvicorn does; on Windows it would let a second server bind
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
    except OSError as e:
        if e.errno in (errno.EADDRINUSE, getattr(errno, "WSAEADDRINUSE", None)):
            raise SystemExit(
                f"error: {host}:{port} is already in use. Often that is another Trioditis, such as the "
                f"background service (Linux: systemctl --user status trioditis); use it, stop it, or start "
                f"this one on another port with --port or TRIODITIS_PORT") from None
        raise SystemExit(f"error: can't listen on {host}:{port}: {e.strerror or e}. Check --host and --port "
                         f"(or TRIODITIS_HOST and TRIODITIS_PORT)") from None


def _store_lines() -> list[str]:
    """Where calls are recorded, when that is Postgres (StoreError if it can't be reached); nothing for the default file."""
    from trioditis_metrics.db import DEFAULT_PATH, columns, default_store, open_readonly
    store = default_store()
    if isinstance(store, Path):
        return []
    conn = open_readonly(store)
    try:
        empty = not columns(conn, "calls") or conn.execute("SELECT 1 FROM calls LIMIT 1").fetchone() is None
    finally:
        conn.close()
    lines = [f"calls are recorded in {store}"]
    if empty and DEFAULT_PATH.exists():
        lines.append(f"the calls already in {DEFAULT_PATH} are not there, so the spending caps start from zero: "
                     "`trioditis migrate --to-postgres` copies them")
    return lines


def _caps_lines(unpriced: Sequence[str] = (), providers: Sequence[str] = (), cloud: Sequence[str] = (),
                free: Sequence[str] = ()) -> list[str]:
    """The spending caps in force, and what is wrong with budget.json or prices.json. `unpriced`: models that count
    as cloud, can be called and have no price. `providers`: the names in config.yaml. `cloud`: the cloud models that can be called.
    `free`: those of them priced at $0."""
    from trioditis_metrics import guard, prices
    file, caps, table = guard.DEFAULT_CONFIG_PATH, guard.BudgetCaps.load(), prices.Prices()
    table.table()
    lines = []
    known = (*providers, "anthropic") if providers else ()  # "anthropic": the passthrough's calls
    if held := caps.problem or guard.miscased(caps, known):
        lines.append(f"warning: cloud calls are held: {held}")
    else:
        source = str(file) if file.exists() else f"defaults; no {file}"
        lines.append(f"spending caps for cloud: ${caps.daily_usd:g} a day, ${caps.monthly_usd:g} a month ({source})")
        if known and (idle := [f"providers.{n}" for n in caps.providers if n not in known]):
            lines.append(f"warning: {file.name} caps {', '.join(idle)}, and config.yaml has no such provider: "
                         "that cap applies to nothing")
        if "anthropic" in caps.providers and "anthropic" not in providers:  # known only as the passthrough's name
            lines.extend(f"warning: {file.name}: providers.anthropic does not cap the calls of {json.dumps(n)} in config.yaml; "
                         "write the name in the same capitals" for n in providers if n.lower() == "anthropic")
    if table.problem:
        lines.append(f"warning: cloud calls are held: {table.problem}")
    elif unpriced:
        count = (f"their calls count ${caps.assume_unpriced_usd:g} each toward the caps (assume_unpriced_usd)"
                 if caps.assume_unpriced_usd else "their calls count $0 toward the caps, so the caps can't stop them. "
                                                  "Add their prices there, or set assume_unpriced_usd in budget.json "
                                                  "(docs/spending-and-limits.md)")
        lines.append(f"warning: no price for {', '.join(unpriced)} in {table.path}: {count}")
    if free and not table.problem:
        lines.append(f"warning: a price of $0 for {', '.join(free)} in {table.path}: these cloud calls count nothing, so the caps "
                     "can't stop them. That is right only if the provider charges nothing; otherwise write its price there, in "
                     "USD per 1M tokens")
    if not table.problem and (plain := [name for name in cloud if table.without_cache_price(name)]):
        lines.append(f"note: no cache_read price for {', '.join(plain)} in {table.path}: prompt tokens a provider "
                     "reads from its cache count at the input price; add cache_read if it charges less for them, "
                     "and cache_write and cache_write_1h if it charges more for writing them, as Anthropic does "
                     "(docs/spending-and-limits.md)")
    return lines


def unset_window_lines(cfg, billed: Iterable[str] = ()) -> list[str]:
    """The cloud models that can be called and have no `context_tokens`, `billed` ones (_billed) included."""
    from .config import UNSET_WINDOW
    names = [n for n in dict.fromkeys((*billed, *_callable(cfg))) if not cfg.models[n].window_set]
    if not names:
        return []
    return [f"note: no context_tokens for {', '.join(names)} in config.yaml: a call whose size nothing bounds (a PDF or "
            f"another file, a film, a web search) is held against the caps as {UNSET_WINDOW:,} tokens, and a request "
            "of more than 8,192 tokens skips the model. Set context_tokens to the model's real window"]


def cache_write_lines(cfg) -> list[str]:
    """The models whose prompts Trioditis itself asks to cache, and whose price for writing them is missing."""
    from trioditis_metrics.prices import CACHE_KEYS, Prices

    from .claudecache import applies
    prices = Prices()
    missing = [name for name in _callable(cfg) if applies(cfg.provider_of(name), cfg.models[name])
               and prices.estimate(name, 0, 0) is not None and CACHE_KEYS[1] not in prices.table()[name]]
    if not missing or prices.problem:
        return []
    return [f"warning: no cache_write price for {', '.join(missing)} in {prices.path}: Trioditis asks OpenRouter to cache "
            "their longer chats, and tokens written to the cache cost more than input (1.25x by OpenRouter's docs), so "
            "the caps count them too low; add cache_read and cache_write, or set cache_claude: false for the provider "
            "(docs/spending-and-limits.md)"]


def _facts_lines(cfg) -> list[str]:
    """What the model facts say about the configured cloud models; nothing when `facts:` is unset."""
    if not cfg.facts:
        return []
    from .pricefacts import check_lines
    cloud = {name: m.upstream_id for name, m in cfg.models.items() if not cfg.providers[m.provider].local}
    return check_lines(cfg.facts, cloud)


_AGO = re.compile(r"^(\d+)([mhdw])$")
_UNIT_S = {"m": 60, "h": 3600, "d": 86400, "w": 7 * 86400}


def init_folder(folder: Path, detect: bool = True) -> int:
    """config.yaml and .env from the packaged templates; files that exist are left alone. With `detect`, a new
    config.yaml names the models this machine's local servers list (discover.py)."""
    from importlib import resources

    from . import discover
    folder = folder.expanduser()
    from_example = True
    try:
        folder.mkdir(parents=True, exist_ok=True)
        tpl = resources.files("trioditis") / "templates"
        wrote = []
        # Both files are private: .env holds keys, and config.yaml names your providers and local addresses.
        for name, target in (("config.example.yaml", "config.yaml"), ("env.example", ".env")):
            dest = folder / target
            if dest.exists():
                print(f"kept {dest} (already there)")
                continue
            data = tpl.joinpath(name).read_text(encoding="utf-8")
            said: list[str] = []
            if detect and target == "config.yaml":
                found = discover.find()
                said = found.notes
                if found.chat:
                    from_example = False
                    data = discover.write_config(data, found)
                    said = [*discover.report(found), *found.notes]
                else:
                    if discover.OLLAMA in found.unknown:
                        data = discover.not_local(data)
                        said.append("the example config names Ollama's address, so it is written there with local: false")
                    said.append("no chat model to write from a local model server (asked "
                                f"{', '.join(discover.SERVERS.values())}), so this is the example config. Install Ollama "
                                "and run `ollama pull llama3.2:3b`, or edit models: to name yours, then `trioditis check`")
            fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(data)
            wrote.append(target)
            print(f"wrote {dest}")
            for line in said:
                print(textwrap.fill(line, width=98, subsequent_indent="    ", break_long_words=False,
                                    break_on_hyphens=False))
    except OSError as err:
        print(f"init: can't set up {folder}: {err.strerror or err}. Pass --dir with a folder you can write", file=sys.stderr)
        return 1
    if "config.yaml" in wrote and from_example:  # the download the example config asks for is said before it starts
        print("local models: llama3.2:3b, qwen2.5-coder:7b and nomic-embed-text are about 7 GB to download "
              "(`ollama pull`); without them, an ANTHROPIC_API_KEY in .env is enough to start")
    where = "" if folder.resolve() == Path.cwd().resolve() else f"cd {folder} && "
    print("next: " + (f"add cloud keys to {folder / '.env'} if you want them, then " if ".env" in wrote else "")
          + f"{where}trioditis check && trioditis serve   (config.yaml, .env and logs/ are read from that folder)")
    return 0


class _LocalGet:
    """A local server's listing for commands that run outside `serve`: no proxy, no redirects."""

    async def get(self, url: str, **kw):
        from . import localcheck
        with localcheck._client(trust_env=False, follow_redirects=False) as c:
            return c.get(url, **kw)


def _why_elsewhere(cfg, provider: str, model_id: str, listings: dict) -> str | None:
    """router.runs_elsewhere for `check`; `listings` keeps each provider's answer, so it is asked once."""
    import asyncio

    from .router import fetch_tags, runs_elsewhere
    prov = cfg.providers[provider]
    if not prov.local or not prov.available():
        return None
    if provider not in listings:
        listings[provider] = asyncio.run(fetch_tags(_LocalGet(), prov))
    return runs_elsewhere(prov, model_id, listings[provider])


def _away(cfg, states: dict[str, str]) -> dict[str, str]:
    """Models `check` names as remote. A server that didn't answer isn't asked again; one that answered
    but wouldn't say where a model runs is named only where the row would otherwise read "ready"."""
    listings: dict = {}
    found = {}
    for name, state in states.items():
        if state.startswith("server not answering"):
            continue
        m = cfg.models[name]
        why = _why_elsewhere(cfg, m.provider, m.upstream_id, listings)
        if why and (state == "ready" or not why.startswith("may run")):
            found[name] = why
    return found


def _billed(cfg, away: dict[str, str]) -> dict[str, bool]:
    """The models of `_away` that count as cloud, as `serve` counts them (router.Where.billed), and whether
    prices.json has a price for each."""
    from trioditis_metrics.prices import Prices
    prices = Prices()
    return {name: prices.estimate(name, 0, 0) is not None for name, why in away.items()
            if not why.startswith("may run")}


def _unpriced(cfg) -> list[str]:
    """The cloud models whose key is set and that prices.json has no price for."""
    from trioditis_metrics.prices import Prices
    prices = Prices()
    return [name for name in _callable(cfg) if prices.estimate(name, 0, 0) is None]


def _free(cfg, billed: Iterable[str] = ()) -> list[str]:
    """The cloud models that can be called and that prices.json says cost nothing, `billed` ones (_billed) included."""
    from trioditis_metrics.prices import Prices

    from .router import free_reason
    prices = Prices()
    return [name for name in dict.fromkeys((*billed, *_callable(cfg))) if free_reason(name, cfg.models[name].upstream_id, prices)]


def _callable(cfg) -> list[str]:
    """The cloud models whose key is set."""
    return [name for name, m in cfg.models.items() if not (p := cfg.providers[m.provider]).local and p.available()]


def _shown(model_id: str) -> str:
    """A model id as a server wrote it, safe to print."""
    return "".join(c for c in model_id[:100] if c.isprintable())


def _unlisted_lines(cfg, found: dict[str, list[str]]) -> list[str]:
    """One line per local server that has models config.yaml doesn't name. A model that runs elsewhere is not offered."""
    lines, tags = [], {}
    for provider, ids in found.items():
        here = [i for i in ids if not (why := _why_elsewhere(cfg, provider, i, tags)) or why.startswith("may run")]
        if here:
            more = f" and {len(here) - 10} more" if len(here) > 10 else ""
            lines.append(f"on {provider} but not in config.yaml: {', '.join(map(_shown, here[:10]))}{more} "
                         "(add them under models: to use them)")
    return lines


def _helper_away(cfg, helper) -> str | None:
    """For `embeddings:` or `route_picker:`, which read every prompt."""
    why = _why_elsewhere(cfg, helper.provider, helper.model, {}) if helper else None
    return None if why and why.startswith("may run") else why


def _unused_lines(cfg) -> list[str]:
    return [f"warning: {what}: {h.model} is not used, it {why}; keywords and patterns route instead"
            if what == "embeddings" else f"warning: {what}: {h.model} is not used, it {why}; the router's route stands"
            for what, h in (("embeddings", cfg.embeddings), ("route picker", cfg.route_picker))
            if (why := _helper_away(cfg, h))]


def _readonly_latency():
    import sqlite3

    from trioditis_metrics.db import latency_p50, open_readonly

    def p50(model: str) -> int | None:
        try:
            conn = open_readonly()
            try:
                return latency_p50(conn, model, time.time() - 7 * 86400)
            finally:
                conn.close()
        except sqlite3.Error:
            return None
    return p50


def parse_when(text: str, now: float | None = None) -> float:
    """'30m', '24h', '7d', '2w' ago; 'today' or 'month' (local midnight); 'YYYY-MM-DD' (local midnight)."""
    now = time.time() if now is None else now
    text = text.strip().lower()
    # Never before 1970: no call is older, and the clock functions raise on times far enough back.
    if m := _AGO.match(text):
        return now - min(int(m.group(1)) * _UNIT_S[m.group(2)], now - 1)
    t = time.localtime(now)
    if text == "today":
        return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, 0, 0, 0, 0, 0, -1))
    if text == "month":
        return time.mktime((t.tm_year, t.tm_mon, 1, 0, 0, 0, 0, 0, -1))
    try:
        d = time.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"cannot read {text!r}: use 30m, 24h, 7d, today, month or YYYY-MM-DD") from None
    if d.tm_year < 1970:
        return 1.0
    try:
        return time.mktime((d.tm_year, d.tm_mon, d.tm_mday, 0, 0, 0, 0, 0, -1))
    except OverflowError:  # Windows' clock ends in the year 3000
        raise ValueError(f"cannot read {text!r}: too far ahead for this computer's clock") from None


def prices_import(cfg, args) -> int:
    from trioditis_metrics.prices import DEFAULT_PRICES_PATH

    from .pricefacts import FactsError, plan_import, stale_warning, write_prices

    try:
        facts = json.loads(Path(args.facts).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        print(f"prices import: cannot read {args.facts}: {err}", file=sys.stderr)
        return 2
    path = Path(args.prices).expanduser() if args.prices else DEFAULT_PRICES_PATH
    try:
        current = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    except ValueError:
        print(f"prices import: {path} is not valid JSON; fix or move it first", file=sys.stderr)
        return 2
    except OSError as err:
        print(f"prices import: cannot read {path}: {err.strerror or err}", file=sys.stderr)
        return 2
    if not isinstance(current, dict):  # replaced by the import, the prices in it would be gone
        print(f"prices import: {path} must be one {{...}} object with an entry per model; fix or move it first",
              file=sys.stderr)
        return 2
    cloud = {name: m.upstream_id for name, m in cfg.models.items() if not cfg.providers[m.provider].local}
    try:
        table, changes, unmatched = plan_import(facts, cloud, current)
    except FactsError as err:
        print(f"prices import: {err}", file=sys.stderr)
        return 2
    if warning := stale_warning(facts, configured=cloud):
        print(f"warning: {warning}")
    for line in changes:
        print("  " + line)
    for name in unmatched:
        print(f"  {name} ({cloud[name]}): not in the facts file, left as it is")
    if not changes:
        print("nothing to import: no configured cloud model is in the facts file")
        return 1
    if args.dry_run:
        print(f"dry run: {path} not changed")
        return 0
    try:
        write_prices(path, table)
    except OSError as err:
        print(f"prices import: cannot write {path} ({err.strerror or err}), so the prices are as they were; free disk "
              f"space or make {path.parent} writable, then run it again", file=sys.stderr)
        return 1
    print(f"wrote {path}")
    return 0


def usage_report(args) -> int:
    import sqlite3

    from trioditis_metrics.db import (
        GROUPS,
        columns,
        default_store,
        failed_tries,
        open_readonly,
        outcome_rates,
        unreadable,
        usage,
    )
    from trioditis_metrics.postgres import Unavailable

    from .security import fingerprint, install_salt, legacy_fingerprint

    try:
        since = parse_when(args.since)
        until = parse_when(args.until) if args.until else None
    except ValueError as err:
        print(f"usage: {err}", file=sys.stderr)
        return 2
    args.by = args.by or "model"
    if args.session == "":  # an unset shell variable: every session would pass for that one
        print("usage: --session is empty; pass the session id, or leave --session out", file=sys.stderr)
        return 2
    if args.by not in GROUPS:
        print(f"usage: cannot group calls by {args.by!r}; choose from {', '.join(GROUPS)}", file=sys.stderr)
        return 2
    # Rows from before 0.9.3 hold the unsalted hash; match those too. Reading the salt never creates it.
    sfps = None
    if args.session:
        salt_there = install_salt(create=False) is not None  # then fingerprint() only reads it
        sfps = [fingerprint(args.session, kind="session")] if salt_there else []
        sfps.append(legacy_fingerprint(args.session))
    sfp = sfps[0] if sfps else None
    try:
        path = Path(args.db).expanduser() if args.db else default_store()
        conn = open_readonly(path)
        try:
            there = bool(columns(conn, "calls"))  # an empty file has no table yet
            rows = usage(conn, since, until, args.by, sfps) if there else None
            tries = failed_tries(conn, since, until, sfps)
        finally:
            conn.close()
    except Unavailable as err:
        print(f"usage: {err}", file=sys.stderr)
        return 1
    except sqlite3.Error as err:
        if why := unreadable(path, err):
            print(f"usage: {why}", file=sys.stderr)
            return 1
        rows, tries = None, {}  # no database yet: Trioditis has not served a call
    total = {k: sum((r[k] or 0) for r in rows or []) for k in
             ("calls", "errors", "tokens_in", "tokens_out", "cost", "unpriced", "fallbacks", "local_calls",
              "finished", "truncated", "fingerprinted", "retried", "cached_tokens", "cache_base_tokens", "estimated_cost")}
    total["cost"] = round(total["cost"], 6)
    total["estimated_cost"] = round(total["estimated_cost"], 6)
    for r in [*(rows or []), total]:
        r["rates"] = outcome_rates(r)
    stamp = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts)) if ts else None  # noqa: E731
    if args.json:
        for r in rows or []:
            r["first"], r["last"] = stamp(r.pop("first_ts")), stamp(r.pop("last_ts"))
        print(json.dumps({"since": stamp(since), "until": stamp(until), "by": args.by, "session": sfp,
                          "database": str(path), "rows": rows or [], "total": total,
                          "failed_tries": tries}, indent=2))
        return 0
    if rows is None:
        print(f"no calls recorded yet ({'no metrics database at' if isinstance(path, Path) and not path.exists() else 'in'} {path})")
        return 0
    span = f"since {stamp(since)}" + (f" until {stamp(until)}" if until else "")
    print(f"usage by {args.by} {span}" + (f", session {args.session!r}" if args.session else ""))
    if not rows:
        print("no calls in this window")
        return 0
    if args.outcomes:
        code = _print_outcomes(args.by, rows, total)
        _print_failed_tries(tries)
        return code
    head = (args.by, "calls", "errors", "tokens in", "tokens out", "cost USD", "unpriced")
    table = [head] + [(str(r["key"]) if r["key"] is not None else "-", r["calls"], r["errors"], r["tokens_in"],
                       r["tokens_out"], f"{r['cost']:.4f}", r["unpriced"]) for r in rows]
    table.append(("total", total["calls"], total["errors"], total["tokens_in"], total["tokens_out"],
                  f"{total['cost']:.4f}", total["unpriced"]))
    _print_table(table)
    if total["estimated_cost"]:
        print(f"${total['estimated_cost']:.4f} of the cost is an estimate: calls under way, cut off or answered without "
              "a usage figure. The provider's bill may differ")
    _print_failed_tries(tries)
    unanswered = {"model": "none", "provider": None}  # what a call no model answered is grouped under
    if args.by in unanswered and any(r["key"] == unanswered[args.by] and r["calls"] == r["errors"] for r in rows):
        print(f"'{unanswered[args.by] or '-'}': no model answered, because every model tried failed or a spending cap "
              "held the call. Refused requests are not counted here; `trioditis watch` shows both")
    if total["unpriced"]:
        from trioditis_metrics.guard import BudgetCaps
        from trioditis_metrics.prices import DEFAULT_PRICES_PATH
        print(f"{total['unpriced']} cloud call(s) had no price: add them to {DEFAULT_PRICES_PATH}; until then each "
              f"counts ${BudgetCaps.load().assume_unpriced_usd:g} toward the spending caps")
    return 0


def plan_report(args) -> int:
    import sqlite3

    from trioditis_metrics.db import default_store, open_readonly, unreadable
    from trioditis_metrics.plan import GROUPS, meter_rise, plan_usage
    from trioditis_metrics.postgres import Unavailable

    by = args.by or "model-effort"
    if by not in GROUPS:
        print(f"usage --plan: cannot group by {by!r}; choose from {', '.join(GROUPS)}", file=sys.stderr)
        return 2
    try:
        since = parse_when(args.since)
        until = parse_when(args.until) if args.until else None
    except ValueError as err:
        print(f"usage: {err}", file=sys.stderr)
        return 2
    try:
        path = Path(args.db).expanduser() if args.db else default_store()
        conn = open_readonly(path)
        try:
            rows, meters = plan_usage(conn, since, until, by), meter_rise(conn, since, until)
        finally:
            conn.close()
    except Unavailable as err:
        print(f"usage: {err}", file=sys.stderr)
        return 1
    except sqlite3.Error as err:
        if why := unreadable(path, err):
            print(f"usage: {why}", file=sys.stderr)
            return 1
        rows, meters = [], []  # no database yet
    keys = ("messages", "tokens_in", "cache_read", "cache_write", "tokens_out", "measured")
    total = {k: sum(r[k] or 0 for r in rows) for k in keys}
    stamp = lambda ts: time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(ts)) if ts else None  # noqa: E731
    if args.json:
        for r in rows:
            r["first"], r["last"] = stamp(r.pop("first_ts")), stamp(r.pop("last_ts"))
        print(json.dumps({"since": stamp(since), "until": stamp(until), "by": by, "database": str(path),
                          "rows": rows, "total": total, "meters": meters}, indent=2))
        return 0
    span = f"since {stamp(since)}" + (f" until {stamp(until)}" if until else "")
    print(f"plan usage by {by} {span}")
    if not rows:
        print("no plan usage in this window (import it with: trioditis plan import --claude-code)")
    else:
        head = (by, "messages", "in", "cache read", "cache write", "out", "measured")
        table = [head] + [(str(r["key"]), r["messages"], r["tokens_in"], r["cache_read"], r["cache_write"],
                           r["tokens_out"], f"{(r['measured'] or 0) / r['messages']:.0%}") for r in rows]
        table.append(("total", total["messages"], total["tokens_in"], total["cache_read"], total["cache_write"],
                      total["tokens_out"], f"{total['measured'] / total['messages']:.0%}"))
        _print_table(table)
        print("'in' is uncached prompt tokens; 'measured' is the share with real counts, the rest are estimates.")
    if meters:
        print("meters (whole percents; a reset counts the new window from zero):")
        for m in meters:
            name = m["meter"] + (f" ({m['model']})" if m["model"] else "")
            resets = f", {m['resets']} reset(s)" if m["resets"] else ""
            print(f"  {name:<28} +{m['rise']:g} points over {m['readings']:,} readings "
                  f"({m['first']:g}% -> {m['last']:g}%{resets})")
    else:
        print("no meter readings in this window (import them with: trioditis plan import --meter FILE)")
    return 0


def _pct(rate: dict) -> str:
    if rate["value"] is None:
        return "-"
    if "lo" not in rate:
        return f"{rate['value']:.0%}"
    return f"{rate['value']:.0%} ({rate['lo']:.0%}-{rate['hi']:.0%})"


def _print_outcomes(by: str, rows: list[dict], total: dict) -> int:
    head = (by, "calls", "errors", "cut off", "asked again", "cache hit")
    table = [head]
    for r in [*rows, {**total, "key": "total"}]:
        x = r["rates"]
        table.append((str(r["key"]) if r["key"] is not None else "-", r["calls"], _pct(x["error"]),
                      _pct(x["truncated"]), _pct(x["retried"]), _pct(x["cache_hit"])))
    _print_table(table)
    print("rates with 95% intervals; '-' means no data. 'cut off': of the answers whose provider said why they "
          "ended.\n'cache hit': of the prompt tokens whose provider reports cache use (Anthropic's "
          "OpenAI-compatible endpoint has no prompt caching).")
    return 0


def _print_failed_tries(tries: dict[str, dict]) -> None:
    from trioditis_metrics.db import failed_tries_line
    if tries:
        print(f"failed tries (asked and gave no answer; the table counts a call under the model that answered): "
              f"{failed_tries_line(tries)}")


def _print_table(table: list[tuple]) -> None:
    head = table[0]
    widths = [max(len(f"{row[i]:,}" if isinstance(row[i], int) else str(row[i])) for row in table)
              for i in range(len(head))]
    for n, row in enumerate(table):
        cells = [f"{v:,}" if isinstance(v, int) else str(v) for v in row]
        print("  ".join(c.ljust(widths[i]) if i == 0 else c.rjust(widths[i]) for i, c in enumerate(cells)))
        if n == 0 or n == len(table) - 2:
            print("  ".join("-" * w for w in widths))


if __name__ == "__main__":
    main()
