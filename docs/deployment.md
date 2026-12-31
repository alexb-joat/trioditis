# Running in the background and in Docker

Autostart per user on Linux, macOS and Windows, an optional hardened container, and Kubernetes manifests.

[← Back to the README](../README.md)

---

## Run in the background

Each script installs a per-user autostart (no admin/root), bound to localhost, and has a `--remove` / `-Remove` option. The scripts live in the repository and run Trioditis from its folder, so they need the clone install ([README, step 2](../README.md#quick-start)), not `pipx`.

| OS | Command | Logs |
|---|---|---|
| Linux | `./deploy/linux/install-service.sh` | `journalctl --user -u trioditis -f` |
| macOS | `./deploy/macos/install-service.sh` | `logs/server.log` |
| Windows | `powershell -ExecutionPolicy Bypass -File deploy\windows\install-task.ps1` | `logs\server.log` |

## Docker (optional)

Running natively is simpler and keeps Ollama on localhost. If you want the container:

```bash
cp config.example.yaml config.yaml   # set the ollama base_url to http://host.docker.internal:11434/v1
cp .env.example .env                 # TRIODITIS_API_KEY is required inside a container
mkdir -p logs                        # otherwise Docker creates it, owned by root
docker compose up -d --build
```

To skip the build, run the published image instead. Each release from 1.3.0 on pushes one, built from the release tag and checked by the same smoke test as CI's image (`scripts/docker_smoke.py`). Same three setup lines, then:

```bash
docker compose -f docker-compose.yml -f deploy/image/compose.yml pull
docker compose -f docker-compose.yml -f deploy/image/compose.yml up -d
```

[`deploy/image/compose.yml`](../deploy/image/compose.yml) swaps the build for `ghcr.io/alexb-joat/trioditis:1.5.0` and keeps every other setting of `docker-compose.yml`: the same limits, user and volumes. Change the number in it to run another version. The image is built for x86-64 (`linux/amd64`) only; on an ARM machine, such as a Mac with Apple silicon, build it as above. The override drops the build with Compose's `!reset` tag, checked with Docker Compose 2.40 (`docker compose version` prints yours).

- **Data:** `metrics.db`, `budget.json`, `prices.json` and the rest are in `logs/trioditis/` (`TRIODITIS_HOME=/app/logs/trioditis` in the image). A volume from an image before 0.9.1 has them in `logs/hlidskjalv/`: the first start moves them and leaves a relative link at each old path, which also works from the host.
- **Permissions:** `./logs` belongs to the project's folder, so a `trusted.json` in it is not used, and `trioditis trust` says so in the container. To allow a gateway or a server on your network, set the `TRIODITIS_TRUST` line that `docker compose exec trioditis trioditis check` prints in `.env`. That works here because Compose hands the container the whole file as its environment; without Docker, Trioditis never takes that line from `.env`.
- **Somebody else's project:** its `logs/trioditis/` can hold `budget.json` and `prices.json`, and those caps and prices count. Its `.env` can hold permissions, since the container gets all of it. Start with an empty `logs/`, a `.env` you wrote and this repository's own `docker-compose.yml`, not the project's: a Compose file can give a container any folder of yours.
- **macOS / Windows (Docker Desktop):** `host.docker.internal` reaches Ollama on the host; nothing else to change.
- **Linux:** set `TRIODITIS_UID` and `TRIODITIS_GID` in `.env` to the numbers `id -u` and `id -g` print. The container then writes `logs/` as you, and you can read everything in it from the host. Without them it runs as the image's user 10001, which can't write a folder you own, and the start stops with `can't write /app/logs/decisions.jsonl: permission denied`.
- **Linux, Ollama:** Ollama listens on `127.0.0.1` by default, which the container can't reach: the router then answers `502` and `trioditis check` says the server isn't answering, although Ollama runs. Set `OLLAMA_HOST=172.17.0.1:11434` (the Docker bridge) in the Ollama service's environment, **not** `0.0.0.0`, which would expose your models to the whole network. `ollama serve --help` (Ollama 0.40) describes `OLLAMA_HOST` as one address ("IP Address for the ollama server"), so expect Ollama to stop answering on `localhost:11434` (not tested here). The `ollama` command then needs the same `OLLAMA_HOST` in your shell, and a Trioditis run natively on this machine can't follow, because it accepts plain `http` only for `localhost`, `127.0.0.1`, `::1` and `host.docker.internal`. Check `curl -s localhost:11434/api/version` after the change if you use Ollama natively too.

The container runs as a non-root user on a read-only filesystem with all capabilities dropped, and is published on `127.0.0.1` only.

## Postgres, for more than one copy

One Trioditis keeps its call record in `metrics.db`, a SQLite file, and needs nothing else. Two copies can't share that file safely: each container has its own disk, and SQLite's write-ahead log doesn't work over a network one. To run several, point each at the same Postgres database:

```bash
TRIODITIS_DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DATABASE   # in the environment or Compose's .env, never in config.yaml
```

- **Setup.** The driver is an optional extra: `pip install 'trioditis[postgres]'` (in a clone, `pip install --require-hashes --no-deps -r requirements-postgres.txt`; the container image from the version after 1.3.0 has it). Trioditis makes its tables when it starts, so the user must be allowed to create tables. Characters such as `@ : / #` in the password go in as codes (`%40 %3A %2F %23`). For a database on another machine add `?sslmode=verify-full`, or at least `?sslmode=require`, so the connection is encrypted.
- **What it changes.** `serve` and `plan import` read and write there; `refit`, `usage`, `usage --plan` and `explain` only read; `--db FILE` still reads a SQLite file. `trioditis check` says which database is in use and whether it answers. Calls already in `metrics.db` don't move by themselves: until you copy them, the reports and the spending caps start from zero.
- **Bringing the old calls along.** `trioditis migrate --to-postgres --dry-run` says what would be copied from `metrics.db` (calls, their cloud spend, rate limits, plan usage), and without `--dry-run` it copies them, all or nothing. The file is only read. Running it again adds only what isn't there yet, so the order is: set the address, copy, restart `serve`, copy once more for the calls answered in between. `--db FILE` names a file elsewhere, such as another machine's.
- **What the copies share.** The spending caps add up the calls of all copies. A call still being answered is held against the cap only in its own copy, so together they can pass a cap by the calls in flight. `budget.json`, `prices.json` and the salt behind the session hashes (`plan-salt`) stay in each copy's data folder: give every copy the same three files, or caps, prices and `usage --session` will differ between them.
- **When it doesn't answer.** `serve` won't start without it. If it goes away later, cloud calls are held as they are when `metrics.db` can't be written ([spending and limits](spending-and-limits.md#spending-caps-and-call-history)) and local calls keep answering, though requests can be held up for a few seconds at a time: a query is given up after 4 seconds and a connection attempt after 3, and after either there is no new attempt for 5. It reconnects by itself.
- **Dashboards.** Lunete reads the `metrics.db` file, so it doesn't see calls recorded in Postgres.

To try it with Docker, put a `POSTGRES_PASSWORD` of letters and digits in `.env` (`openssl rand -hex 24` prints one) next to the three setup lines above, then:

```bash
docker compose -f docker-compose.yml -f deploy/postgres/compose.yml up -d --build
```

[`deploy/postgres/compose.yml`](../deploy/postgres/compose.yml) adds a Postgres 17 container that only Trioditis can reach, with its data in a Docker volume. `docker compose ... down` keeps the volume; `down -v` deletes the record with it.

## Kubernetes

[`deploy/kubernetes/`](../deploy/kubernetes) runs two copies of the image behind one address inside a cluster, sharing one Postgres. You need a cluster, `kubectl` pointed at it, and a clone of this repository. Put the keys in `.env` (`cp .env.example .env`): `TRIODITIS_API_KEY`, `ANTHROPIC_API_KEY`, and a line of your own, `POSTGRES_PASSWORD`, for the database (`openssl rand -hex 24` prints one). Then:

```bash
kubectl create namespace trioditis
kubectl config set-context --current --namespace=trioditis
kubectl create secret generic trioditis --from-env-file=.env
kubectl apply -f deploy/kubernetes/postgres.yaml
kubectl rollout status statefulset/trioditis-postgres --timeout=180s
kubectl apply -f deploy/kubernetes/trioditis.yaml
kubectl rollout status deployment/trioditis --timeout=120s
```

`kubectl` reads `.env` more literally than Trioditis does: quotes and a ` # note` after a value become part of the value. Leave both out of this file.

The last command ends with `deployment "trioditis" successfully rolled out`. A copy that can't reach Postgres when it starts stops, and the cluster starts it again; the first `rollout status` avoids that wait. Other pods in the namespace reach the router at `http://trioditis:8787/v1`. From your computer, open a tunnel and use `http://127.0.0.1:8787/v1`:

```bash
kubectl port-forward service/trioditis 8787:8787
```

- **Settings.** `config.yaml` and `budget.json` (the spending caps, $1 a day and $15 a month as shipped) are in the ConfigMap at the top of [`trioditis.yaml`](../deploy/kubernetes/trioditis.yaml). Edit, apply, then `kubectl rollout restart deployment/trioditis`: the copies are replaced one at a time and requests keep being answered. A new key goes into the Secret, and needs the same restart.
- **Models.** Cloud models only as shipped. Trioditis takes plain `http` only for its own machine, so a model server elsewhere in the cluster needs `https`. Without a local model, a prompt the privacy filter keeps local is refused.
- **Database.** [`postgres.yaml`](../deploy/kubernetes/postgres.yaml) is one Postgres on one disk, without backups: enough to try it. For a record you want to keep, leave that file out, put your database's address in `TRIODITIS_DATABASE_URL` in `trioditis.yaml` with `?sslmode=verify-full`, and its password in the Secret as `POSTGRES_PASSWORD`.
- **What each copy keeps to itself.** The decision log and the salt behind the session hashes are on the pod's own disk and go with it, so `usage --session` doesn't match a session's calls across copies or restarts. `usage` itself counts all copies: `kubectl exec deployment/trioditis -- python -m trioditis usage`.
- **Limits.** Those of the compose file: user 10001, a read-only disk, no capabilities, 512 MB. The pods pass Kubernetes' `restricted` pod security level and get no cluster token. The compose file's cap of 128 processes has no equivalent in a manifest; a cluster sets it per node. Only Trioditis's pods may connect to `postgres.yaml`'s database, if your cluster's network plugin enforces NetworkPolicy.
- **Not included.** An address outside the cluster, autoscaling and a Helm chart.

To remove it all, the record included: `kubectl delete namespace trioditis`.

CI applies these files to a [k3s](https://k3s.io) 1.37 cluster on every pull request and push to main ([`scripts/kubernetes_smoke.py`](../scripts/kubernetes_smoke.py)), with a made-up model server in place of the provider. Not tried on a managed cluster (EKS, AKS, GKE).

## Upgrading from 0.9.0 or earlier

Up to 0.9.0, Trioditis kept its files in `~/.hlidskjalv`, a folder it shared with the dashboard now called Lunete. From 0.9.1 it has its own folder, `~/.trioditis` (`TRIODITIS_HOME` moves it). Until the files move, Trioditis keeps reading the old folder, so the upgrade never starts from an empty one.

1. Upgrade: `pipx upgrade trioditis`, or in a clone `git pull` and the `pip install --require-hashes` line from the README.
2. See what moves: `trioditis migrate --dry-run`. Only Trioditis's own files move: `metrics.db`, `budget.json`, `prices.json` (and its `.bak` copies), `hardware.json`, `accounts.json`, `plan-salt`, the refit files, the reinforcement loop's `trioditis-adopted.json`, `trusted.json` (from a full path only) and `trials/`. Lunete's files stay where they are.
3. Restart the service (Linux: `systemctl --user restart trioditis`): `serve` makes the move when it starts. To move by hand, stop Trioditis first, then run `trioditis migrate`. On Linux it refuses while another process still has `metrics.db` open for writing; on macOS it cannot tell, so stopping first matters there. Two that start together take turns: the second finds the files moved and changes nothing.
4. Each old path is now a link to the new file, so Lunete and anything else that reads the old paths keep working. Edit `budget.json` and `prices.json` in `~/.trioditis` from now on: an editor that saves by replacing the file would cut the link at the old path, and `trioditis check` would report both copies.

- **`HLIDSKJALV_HOME` set:** it is still read, with a one-line warning. Rename it to `TRIODITIS_HOME` and keep the folder. To move to a new folder instead, set `TRIODITIS_HOME` to it while `HLIDSKJALV_HOME` is still set, and `migrate` (or the next `serve`) moves the files between the two.
- **Docker:** nothing to do; the first start moves `logs/hlidskjalv/` into `logs/trioditis/`.
- **Windows:** nothing moves yet, because links there need extra rights. Trioditis keeps reading `%USERPROFILE%\.hlidskjalv`, and `trioditis check` says so.

### Going back to an older version

0.9.0 and earlier still work after the move: they read and write the old folder, and its links lead them to the same `metrics.db`, `budget.json` and `prices.json`. Two files part ways, though. Such a version saves `hardware.json` (when `serve` starts) and `accounts.json` (when it refreshes balances) by replacing the file, which turns the link at the old path back into a file, so Lunete then shows that version's copy. When you upgrade again, `serve` links both again when it starts, keeping the newer copy, and `trioditis migrate` does the same by hand. Run one version at a time: two routers writing the same folder keep cutting those links.
