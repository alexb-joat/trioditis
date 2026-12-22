# Testing

How Trioditis is checked before it ships, cheapest check first.

## Before every push

```bash
python scripts/check.py            # tests, smoke test on a real server, example-config check, Ruff
python scripts/check.py --full     # also smoke-tests the Docker image and the Kubernetes manifests (needs Docker)
python scripts/check.py --online   # also audits the dependencies for known vulnerabilities (needs the network)
python scripts/check.py --dry-run  # lists the steps, runs nothing
```

These are the steps CI runs, on your machine, with one line per step and the end of the output for any that fails. The exit code is the number of failed steps. On a laptop the default run takes about two minutes (104 s on 4 December 2026), almost all of it the test suite. `tests/test_check_matches_ci.py` keeps the script in step with `.github/workflows/ci.yml`.

The metrics tests can run on Postgres too, as CI's `postgres` job does. With `pip install --require-hashes --no-deps -r requirements-postgres.txt` and a throwaway server:

```text
docker run -d --rm --name trioditis-pgtest -p 127.0.0.1:55432:5432 -e POSTGRES_USER=trioditis -e POSTGRES_PASSWORD=test-only postgres:17-alpine
TRIODITIS_TEST_DATABASE_URL=postgresql://trioditis:test-only@127.0.0.1:55432/trioditis python -m pytest -q tests/test_postgres.py tests/test_postgres_copy.py tests/test_store_parity.py tests/test_metrics.py tests/test_plan.py tests/test_planfit.py tests/test_refit.py tests/test_gate.py tests/test_trioditis.py
```

Each `metrics.db` a test names becomes a schema of its own there, dropped at the end. Tests about the SQLite file itself carry `@pytest.mark.sqlite` and are skipped.

To run it on every push: `git config core.hooksPath .githooks` once per clone. `git push --no-verify` skips it for one push.

CI then repeats these steps on Linux, macOS and Windows with Python 3.11 to 3.15, plus a run on the lowest dependency versions allowed, CodeQL and dependency review. Once a week a separate job runs the suite on the newest versions.

## Between releases

- **Daily use.** The maintainer runs `main` as their everyday router. Errors in its logs are collected every day, and each new one is tracked until it is fixed.
- **Bug hunts.** A hunt covers one area from the list below. Its plan is written before its tests: which inputs to try, and what counts as a bug. Each bug found gets a regression test in the commit that fixes it. The privacy detectors have their own published rounds ([docs/leak-test.md](docs/leak-test.md)).

Severity, for issues and hunts: **high** means a crash, data loss, a privacy or security failure, or a silently wrong answer. **Medium** means an error that has a workaround, or a 5xx response. **Low** means a warning or a cosmetic problem.

## Hunt areas

- **routing**: `router.py`, `config.py`. Route choice for unusual prompts (empty, very long, mixed languages, code only), fallbacks when a model is missing, invalid configs.
- **passthrough**: `gate.py`, `app.py`, `aftersend.py`, `httpcycle.py`. Anthropic Messages streaming, clients that disconnect mid-stream, upstream 4xx, 5xx and 429 responses, large bodies, headers.
- **privacy**: `security.py`. Detector misses and false alarms; rounds as in [docs/leak-test.md](docs/leak-test.md).
- **picker**: `RoutePickerClient` in `router.py`, `shadow.py`, `evallog.py`. Timeouts, a local model that is slow or absent, one call at a time.
- **cli**: `__main__.py`, `asyncrun.py`, `envvars.py`. Every command's exit code and message, Windows consoles, environment-variable overrides.
- **files**: `migrate.py`, `privatefile.py`, `adopted.py`. First run, old layouts, file permissions, read-only folders.
- **metrics**: `trioditis_metrics/`, `measure.py`, `refit.py`, `plan.py`, `planfit.py`. Empty or corrupt databases, clock edges, malformed imported events.
- **local models**: `localcheck.py`, `hardware.py`. No server, a missing model, unusual hardware reports.
- **accounts and prices**: `accounts.py`, `pricefacts.py`. Provider errors, missing facts, unknown models.
- **reinforcement**: `reinforce.py`, `evalroutes.py`. Edge cases of the labelled gate, and the undo.

## Before a release

Nothing waits for a soak, a release included: the released version runs in daily use for three days alongside the work. See "Soak" in [RELEASING.md](RELEASING.md).
