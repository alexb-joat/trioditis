# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
"""deploy/kubernetes: the promises the manifests make, read from the files (no cluster needed).

scripts/kubernetes_smoke.py applies the same files to a real cluster in a container."""
import json
import re
from pathlib import Path

import pytest
import yaml

from trioditis.config import parse_config

ROOT = Path(__file__).resolve().parent.parent
FOLDER = ROOT / "deploy" / "kubernetes"


def objects(name: str) -> dict:
    """{kind: object} of one manifest; each kind appears once per file."""
    docs = [d for d in yaml.safe_load_all((FOLDER / name).read_text(encoding="utf-8")) if d]
    by_kind = {d["kind"]: d for d in docs}
    assert len(by_kind) == len(docs)
    return by_kind


@pytest.fixture(scope="module")
def router() -> dict:
    return objects("trioditis.yaml")


@pytest.fixture(scope="module")
def database() -> dict:
    return objects("postgres.yaml")


def pod(workload: dict) -> dict:
    return workload["spec"]["template"]["spec"]


def container(workload: dict) -> dict:
    [only] = pod(workload)["containers"]
    return only


def env(workload: dict) -> dict:
    return {e["name"]: e for e in container(workload).get("env", [])}


def test_the_config_is_valid_and_cloud_only(router):
    config = parse_config(yaml.safe_load(router["ConfigMap"]["data"]["config.yaml"]))
    assert not config.warnings
    assert config.providers and not any(p.local for p in config.providers.values())
    assert config.privacy.enabled and not config.logging.log_prompts


def test_the_caps_are_files_the_router_reads(router):
    caps = json.loads(router["ConfigMap"]["data"]["budget.json"])
    assert set(caps) == {"daily_usd", "monthly_usd"}
    home = env(router["Deployment"])["TRIODITIS_HOME"]["value"]
    mounts = {m["mountPath"]: m for m in container(router["Deployment"])["volumeMounts"]}
    assert mounts[f"{home}/budget.json"]["subPath"] == "budget.json"
    assert not mounts[home].get("readOnly")  # the router writes its salt and the decision log there
    log = yaml.safe_load(router["ConfigMap"]["data"]["config.yaml"])["logging"]["path"]
    assert log.startswith(home + "/")


def test_two_copies_share_one_record(router):
    assert router["Deployment"]["spec"]["replicas"] == 2
    assert env(router["Deployment"])["TRIODITIS_DATABASE_URL"]["value"].startswith("postgresql://")


def test_no_secret_is_written_in_the_manifests(router, database):
    assert "Secret" not in router and "Secret" not in database
    assert [s["secretRef"]["name"] for s in container(router["Deployment"])["envFrom"]] == ["trioditis"]
    for workload, name in ((router["Deployment"], "PGPASSWORD"), (database["StatefulSet"], "POSTGRES_PASSWORD")):
        assert env(workload)[name]["valueFrom"]["secretKeyRef"] == {"name": "trioditis", "key": "POSTGRES_PASSWORD"}
    assert re.match(r"postgresql://trioditis@", env(router["Deployment"])["TRIODITIS_DATABASE_URL"]["value"])


def test_the_container_keeps_the_compose_files_limits(router):
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text(encoding="utf-8"))["services"]["trioditis"]
    main = container(router["Deployment"])
    assert compose["read_only"] is main["securityContext"]["readOnlyRootFilesystem"] is True
    assert compose["cap_drop"] == main["securityContext"]["capabilities"]["drop"] == ["ALL"]
    assert main["securityContext"]["allowPrivilegeEscalation"] is False  # compose: no-new-privileges
    assert compose["mem_limit"] == "512m" and main["resources"]["limits"]["memory"] == "512Mi"
    assert pod(router["Deployment"])["securityContext"]["runAsUser"] == 10001


def test_neither_pod_gets_a_cluster_token(router, database):
    for workload in (router["Deployment"], database["StatefulSet"]):
        assert pod(workload)["automountServiceAccountToken"] is False


def test_the_service_name_cannot_become_a_setting(router):
    """Kubernetes puts TRIODITIS_PORT=tcp://… into every pod next to a Service called trioditis, in this program's
    own TRIODITIS_ namespace, unless service links are off."""
    assert pod(router["Deployment"])["enableServiceLinks"] is False


def test_probes_and_service_reach_the_served_port(router):
    main = container(router["Deployment"])
    [port] = main["ports"]
    for probe in ("readinessProbe", "livenessProbe"):
        assert main[probe]["httpGet"] == {"path": "/health", "port": port["name"]}
    [exposed] = router["Service"]["spec"]["ports"]
    assert port["containerPort"] == 8787 and exposed["targetPort"] == port["name"]
    assert router["Service"]["spec"].get("type", "ClusterIP") == "ClusterIP"  # inside the cluster only
    assert router["Service"]["spec"]["selector"].items() <= router["Deployment"]["spec"]["template"]["metadata"]["labels"].items()


def test_the_image_is_one_that_has_the_postgres_driver(router):
    name, version = container(router["Deployment"])["image"].rsplit(":", 1)
    assert name == "ghcr.io/alexb-joat/trioditis"
    assert tuple(map(int, version.split("."))) > (1, 3, 0)


def test_the_database_is_the_compose_files_and_only_the_router_reaches_it(router, database):
    compose = (ROOT / "deploy/postgres/compose.yml").read_text(encoding="utf-8")
    assert f"image: {container(database['StatefulSet'])['image']}\n" in compose
    policy = database["NetworkPolicy"]["spec"]
    assert policy["podSelector"]["matchLabels"].items() <= database["StatefulSet"]["spec"]["template"]["metadata"]["labels"].items()
    [rule] = policy["ingress"]
    [source] = rule["from"]
    assert source["podSelector"]["matchLabels"].items() <= router["Deployment"]["spec"]["template"]["metadata"]["labels"].items()
