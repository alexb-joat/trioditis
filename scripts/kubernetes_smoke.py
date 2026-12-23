# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""Kubernetes smoke test: build the image, start a one-node cluster and apply deploy/kubernetes/ to it.

The cluster is k3s in a container (one pinned image, with kubectl inside), so this needs only Docker. The namespace
enforces Kubernetes' "restricted" pod security level, which refuses a pod that drops one of its limits. Checked:

- the commands of docs/deployment.md, as written there, bring up both copies;
- /health and one chat through the Service answer 200, a chat without the key 401, and the chat's row is in Postgres;
- both copies answer, and record in the same table;
- a pod that isn't Trioditis can't reach the database;
- `kubectl rollout restart` under a stream of chats loses none of them;
- after the Postgres pod is deleted, the record is still there and the next chat is added to it.

Changed for the test: the image is the one built here, and a made-up model server stands in for the provider.
Calls no real model. Run by hand on Linux: python scripts/kubernetes_smoke.py [--keep]
"""

from __future__ import annotations

import json
import re
import secrets
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from docker_smoke import FAKE_MODEL, IMAGE, ROOT, check, docker

# k3s 1.37.0, checked 2026-12-22.
K3S = "rancher/k3s:v1.37.0-k3s1@sha256:d33b1973401a60410681d66c007f5c3a51d565a7c03608904764aef3321fee4d"
NODE = "trioditis-smoke-k8s"
MODEL_IP = "10.43.0.50"  # in k3s's range for Services (10.43.0.0/16)
STUB = f"""
apiVersion: v1
kind: Service
metadata: {{name: fakemodel}}
spec:
  clusterIP: {MODEL_IP}
  selector: {{app: fakemodel}}
  ports: [{{port: 9000}}]
---
apiVersion: v1
kind: Pod
metadata: {{name: fakemodel, labels: {{app: fakemodel}}}}
spec:
  terminationGracePeriodSeconds: 1
  securityContext: {{runAsNonRoot: true, runAsUser: 10001, seccompProfile: {{type: RuntimeDefault}}}}
  containers:
    - name: fakemodel
      image: IMAGE
      command: [python, -c, {json.dumps(FAKE_MODEL)}]
      securityContext: {{allowPrivilegeEscalation: false, capabilities: {{drop: [ALL]}}}}
"""
# Run in the stub's pod: N chats through the Service (0: until /tmp/stop is there), each on a connection of its own;
# prints the status codes.
CHATS = """
import json, os, sys, time, urllib.error, urllib.request
key, n = sys.argv[1], int(sys.argv[2])
out = []
while len(out) < n or not n and not os.path.exists("/tmp/stop"):
    req = urllib.request.Request("http://trioditis:8787/v1/chat/completions", headers={"Content-Type": "application/json",
        "Authorization": "Bearer " + key}, data=json.dumps({"model": "auto", "messages": [{"role": "user", "content": "hi"}]}).encode())
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            out.append(r.status if "hello" in r.read().decode() else "no hello")
    except urllib.error.HTTPError as e:
        out.append(e.code)
    except OSError as e:
        out.append(repr(e))
    time.sleep(0 if n else 0.1)
print(json.dumps(out))
"""


def kubectl(*args: str, text: str | None = None, ok: bool = True, timeout: float = 200) -> str:
    done = subprocess.run(["docker", "exec", "-i", NODE, "kubectl", *args], input=text, capture_output=True, text=True,
                          timeout=timeout)
    if ok and done.returncode:
        check(False, "kubectl " + " ".join(args)[:120], (done.stdout + done.stderr)[-2000:])
    return (done.stdout + (done.stderr if not ok else "")).strip()


def load(ref: str, name: str) -> None:
    """Copy an image from Docker into the node, under the name the manifest gives it."""
    tag = "trioditis-smoke-load:" + re.sub(r"\W", "-", name)[-60:].strip("-")
    docker("tag", ref, tag)
    try:
        with subprocess.Popen(["docker", "save", tag], stdout=subprocess.PIPE) as save:
            subprocess.run(["docker", "exec", "-i", NODE, "ctr", "-n", "k8s.io", "images", "import", "-"], stdin=save.stdout,
                           check=True, capture_output=True, timeout=300)
        docker("exec", NODE, "ctr", "-n", "k8s.io", "images", "tag", "docker.io/library/" + tag, name)
    finally:
        docker("rmi", tag, check=False)


def swap(text: str, old: str, new: str) -> str:
    check(text.count(old) == 1, f"the manifest has one {old.strip()!r} for this test to change", str(text.count(old)))
    return text.replace(old, new)


def chats(key: str, n: int = 1) -> list:
    return json.loads(kubectl("exec", "fakemodel", "--", "python", "-c", CHATS, key, str(n)))


def recorded() -> int:
    return int(kubectl("exec", "trioditis-postgres-0", "--", "psql", "-U", "trioditis", "-Atc",
                       "SELECT count(*) FROM calls WHERE tokens_in = 7"))


def start_cluster() -> None:
    docker("run", "-d", "--name", NODE, "--privileged", "--tmpfs", "/run", "--tmpfs", "/var/run", K3S, "server",
           "--disable", "traefik,servicelb,metrics-server")
    # No `docker exec` until k3s says it is up. At its start it moves every process out of the container's root cgroup
    # and turns the controllers on there. The kernel refuses that (EBUSY) if a new process, such as kubectl from here,
    # came in between, and from then on each one lands in the root cgroup. The kubelet tries again some seconds later;
    # with another kubectl inside at that moment it stops: "cgroup [kubepods] has some missing controllers".
    up = False
    for _ in range(240):
        log = docker("logs", NODE, check=False).stderr
        up = up or "k3s is up and running" in log
        if up and " Ready " in kubectl("get", "nodes", "--no-headers", ok=False):
            return
        if docker("inspect", "-f", "{{.State.Running}}", NODE).stdout.strip() != "true":
            break
        time.sleep(0.5)
    why = [line for line in log.splitlines() if "Failed to start" in line or "level=fatal" in line]
    check(False, "the cluster starts", "\n".join(why[-3:]) or log[-2000:])


def run() -> None:
    print(f"building {IMAGE} and starting the cluster ...", flush=True)
    with ThreadPoolExecutor() as both:
        for job in (both.submit(docker, "build", "-q", "-t", IMAGE, str(ROOT)), both.submit(start_cluster)):
            job.result()
    print("ok    the cluster is up: " + kubectl("version").replace("\n", ", "), flush=True)

    router = (ROOT / "deploy/kubernetes/trioditis.yaml").read_text(encoding="utf-8")
    postgres = (ROOT / "deploy/kubernetes/postgres.yaml").read_text(encoding="utf-8")
    image = re.search(r"image: (ghcr\.io/\S+)", router)[1]
    database = re.search(r"image: (postgres:\S+)", postgres)[1]
    with ThreadPoolExecutor() as both:
        jobs = [both.submit(load, IMAGE, image)]
        if docker("image", "inspect", database, check=False).returncode == 0:  # here already: saves the node a download
            jobs.append(both.submit(load, database, "docker.io/library/postgres@" + database.split("@")[1]))
        for job in jobs:
            job.result()
    router = swap(router, "https://api.anthropic.com/v1", "http://host.docker.internal:9000/v1\n        local: true")
    # The one name besides localhost that may be plain http.
    router = swap(router, "      enableServiceLinks: false\n", "      enableServiceLinks: false\n      hostAliases: "
                  f"[{{ip: {MODEL_IP}, hostnames: [host.docker.internal]}}]\n")

    key = secrets.token_hex(24)
    kubectl("create", "namespace", "trioditis")
    kubectl("label", "namespace", "trioditis", "pod-security.kubernetes.io/enforce=restricted")
    kubectl("config", "set-context", "--current", "--namespace=trioditis")
    # The cluster makes this account a moment after the namespace, and refuses a pod that comes first.
    kubectl("wait", "--for=create", "serviceaccount/default", "--timeout=60s")
    kubectl("create", "secret", "generic", "trioditis", "--from-env-file=/dev/stdin",
            text=f"# as .env.example\nTRIODITIS_API_KEY={key}\nANTHROPIC_API_KEY=made-up\nOPENAI_API_KEY=\n"
                 f"POSTGRES_PASSWORD={secrets.token_hex(24)}\n")
    kubectl("apply", "-f", "-", text=STUB.replace("IMAGE", image))
    kubectl("apply", "-f", "-", text=postgres)
    kubectl("rollout", "status", "statefulset/trioditis-postgres", "--timeout=180s")
    kubectl("apply", "-f", "-", text=router)
    said = kubectl("rollout", "status", "deployment/trioditis", "--timeout=120s", ok=False)
    check('deployment "trioditis" successfully rolled out' in said, "kubectl rollout status: both copies are up",
          said + "\n" + kubectl("get", "pods,events", ok=False) + "\n" + kubectl("logs", "deployment/trioditis", ok=False))
    print("      " + said.splitlines()[-1])

    health = kubectl("exec", "fakemodel", "--", "python", "-c",
                     "import urllib.request as u; r = u.urlopen('http://trioditis:8787/health', timeout=5); print(r.status)")
    check(health == "200", "/health through the Service answers 200", health)
    tunnel = docker("exec", NODE, "sh", "-c", "kubectl port-forward service/trioditis 8787:8787 >/dev/null & "
                    "for i in 1 2 3 4 5; do sleep 1; wget -qO- http://127.0.0.1:8787/health && break; done; kill $!", check=False)
    check('"ok"' in tunnel.stdout, "/health answers through kubectl port-forward", tunnel.stdout + tunnel.stderr)
    check(chats("wrong-key") == [401], "a chat with a wrong key gets 401")
    answers = chats(key)
    check(answers == [200], "a routed chat through the Service answers 200", str(answers))
    check(recorded() == 1, "its row is in Postgres", str(recorded()))

    answers = chats(key, 30)
    pods = kubectl("get", "pods", "-l", "app=trioditis", "-o", "name").split()
    each = [int(kubectl("exec", p, "--", "sh", "-c", "cat /data/decisions.jsonl 2>/dev/null | wc -l")) for p in pods]
    check(answers == [200] * 30 and len(pods) == 2 and all(each) and sum(each) == recorded() == 31,
          f"both copies answer ({' and '.join(map(str, each))} chats) and record in one table", f"{answers} {pods} {recorded()}")

    report = json.loads(kubectl("exec", "deployment/trioditis", "--", "python", "-m", "trioditis", "usage", "--json"))
    check(report["total"]["calls"] == 31, "`trioditis usage` in one copy counts the calls of both", str(report["total"]))

    probe = "import socket; print(socket.socket().connect_ex((socket.gethostbyname('trioditis-postgres'), 5432)))"
    inside = kubectl("exec", "deployment/trioditis", "--", "python", "-c", probe, ok=False)
    outside = kubectl("exec", "fakemodel", "--", "python", "-c", probe, ok=False)
    check(inside == "0" and outside.isdigit() and outside != "0", "another pod can't reach the database, Trioditis can",
          f"{inside}\n{outside}"[-1500:])

    with ThreadPoolExecutor() as side:
        stream = side.submit(chats, key, 0)
        try:
            kubectl("rollout", "restart", "deployment/trioditis")
            kubectl("rollout", "status", "deployment/trioditis", "--timeout=120s")
            kubectl("wait", "--for=delete", *pods, "--timeout=60s")  # the old copies stop after the rollout is done
        finally:
            kubectl("exec", "fakemodel", "--", "touch", "/tmp/stop")  # noqa: S108  (in the pod)
        answers = stream.result()
    check(len(answers) > 50 and set(answers) == {200}, f"a rolling restart under a stream of {len(answers)} chats loses none",
          str([a for a in answers if a != 200] or len(answers)))

    before = recorded()
    kubectl("delete", "pod", "trioditis-postgres-0")
    kubectl("rollout", "status", "statefulset/trioditis-postgres", "--timeout=120s")
    time.sleep(6)  # longer than the pause between connection attempts (postgres.py RETRY_AFTER_S)
    answers = chats(key, 6)
    check(answers == [200] * 6 and recorded() == before + 6, "a new Postgres pod keeps the record, and new chats join it",
          f"{answers} {before} {recorded()}")


def main() -> int:
    try:
        run()
    finally:
        if "--keep" not in sys.argv:
            docker("rm", "-f", "-v", NODE, check=False)
    print("kubernetes smoke test passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
