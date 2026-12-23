# SPDX-License-Identifier: Apache-2.0
# SPDX-FileCopyrightText: 2026 Alex Bubnov
import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest

from tests.test_trioditis import cfg, make_client
from trioditis import hardware as hwm
from trioditis.config import parse_config
from trioditis.hardware import GB, GPU, Hardware, Installed, build_report, installed_models, load_prices, memory_budget, route_kind, suggest

GiB = 2**30


def ram_box(total_gb=16, free_gb=12, igpu=True):
    gpus = [GPU("Radeon 680M", "amd", 512 * 2**20, shared=True)] if igpu else []
    return Hardware("Linux", "x86_64", "Ryzen", 16, int(total_gb * GB), int(free_gb * GB), gpus)


def gpu_box(vram_gib=24):
    return Hardware("Linux", "x86_64", "Ryzen", 16, 64 * GB, 60 * GB,
                    [GPU("RTX 4090", "nvidia", vram_gib * GiB)])


def inst(name, gb, prov="local"):
    return Installed(prov, name, int(gb * GB))


@pytest.mark.skipif(sys.platform == "win32", reason="sysfs and its links are Linux's")
def test_an_intel_card_off_the_integrated_slot_is_discrete(tmp_path):
    # sysfs as the kernel lays it out: cardN/device links to the PCI device. Intel's integrated GPU is 00:02.0.
    drm = tmp_path / "drm"
    for card, slot, devid in (("card0", "pci0000:00/0000:00:02.0", "0x46a6"),
                              ("card1", "pci0000:00/0000:00:01.0/0000:03:00.0", "0x56a0")):  # Arc A770
        pci = tmp_path / "devices" / slot
        pci.mkdir(parents=True)
        (pci / "vendor").write_text("0x8086\n")
        (pci / "device").write_text(devid + "\n")
        (drm / card).mkdir(parents=True)
        (drm / card / "device").symlink_to(pci, target_is_directory=True)
    igpu, arc = hwm._linux_drm(str(drm))
    assert igpu.shared and igpu.name.endswith("(integrated)")
    assert not arc.shared and arc.name == "INTEL GPU [0x56a0] (discrete, VRAM unknown)"
    b = memory_budget(Hardware("Linux", "x86_64", "Core", 16, 32 * GB, 24 * GB, [arc]))
    assert b.shared and "VRAM of INTEL GPU [0x56a0] (discrete, VRAM unknown) not read" in b.rule
    assert "integrated" not in b.rule


@pytest.fixture(autouse=True)
def _private_home(tmp_path, monkeypatch):
    monkeypatch.setenv("TRIODITIS_HOME", str(tmp_path))  # never read the real data folder


# ------------------------------------------------------------------ budget rule

def test_budget_shared_ram_keeps_headroom():
    b = memory_budget(ram_box(16))
    assert b.bytes == int(16 * GB * 0.7) and b.shared
    assert "integrated GPU shares it" in b.rule and "4 GB" in b.rule
    assert memory_budget(ram_box(8)).bytes == 4 * GB  # small box: the 4 GB reserve wins


def test_budget_discrete_vram_and_unified_and_unknown():
    b = memory_budget(gpu_box(24))
    assert b.bytes == int(24 * GiB * 0.9) and not b.shared and "RTX 4090" in b.rule
    mac = Hardware("Darwin", "arm64", "Apple M2", 8, 32 * GiB, None,
                   [GPU("Apple M2 GPU", "apple", None, True)], unified_memory=True)
    assert memory_budget(mac).bytes == int(32 * GiB * 0.65)
    mac.ram_total = 64 * GiB
    assert memory_budget(mac).bytes == int(64 * GiB * 0.75)
    assert memory_budget(Hardware("Plan9", "?")).bytes == 4 * GB


def test_igpu_carveout_not_counted_as_vram():
    # A 512 MB APU carve-out must not become the budget (it is system RAM).
    assert memory_budget(ram_box(16)).bytes > 10 * GB


# ------------------------------------------------------------------ suggestions

def test_cloud_first_route_with_installed_local_suggests_reorder():
    s = {x.route: x for x in suggest(cfg(), ram_box(), [inst("qwen-coder", 4.7), inst("llama3.2:3b", 2.0)])}
    code = s["code"]
    assert code.action == "use-installed" and code.model_tag == "qwen-coder"
    assert "models: [coder, big]" in code.yaml and "models:\n" not in code.yaml.split("routes:")[0]
    assert any("starts at big (paid per token)" in r for r in code.reasons)
    assert any("-> fits" in r for r in code.reasons)
    assert "$0" in code.est_savings
    assert "quick" not in s  # already local-first and installed: nothing to say


def test_prices_are_quoted_when_known():
    [code] = [x for x in suggest(cfg(), ram_box(), [inst("qwen-coder", 4.7), inst("llama3.2:3b", 2)],
                                 prices={"big": (3.0, 15.0)}) if x.route == "code"]
    assert any("$3 in / $15 out per Mtok" in r for r in code.reasons)
    assert "$0.0105" in code.est_savings  # 1k in + 500 out


def test_route_without_local_model_gets_best_fitting_pull():
    c = cfg(routes={"code": {"models": ["big"]}, "quick": {"models": ["small"]}})
    [code] = [x for x in suggest(c, ram_box(16), [inst("llama3.2:3b", 2)]) if x.route == "code"]
    # 16 GB shared RAM: 14b would fit memory but is capped for speed -> 7b
    assert code.action == "pull" and code.model_tag == "qwen2.5-coder:7b"
    assert code.commands == ["ollama pull qwen2.5-coder:7b"]
    assert "id: qwen2.5-coder:7b" in code.yaml and "models: [local-qwen2.5-coder-7b, big]" in code.yaml
    assert any("RAM bandwidth" in r for r in code.reasons)
    # With a big discrete GPU the larger model is chosen.
    [code] = [x for x in suggest(c, gpu_box(24), []) if x.route == "code"]
    assert code.model_tag == "qwen2.5-coder:14b"


def test_installed_model_preferred_over_download():
    c = cfg(routes={"code": {"models": ["big"]}, "quick": {"models": ["small"]}})
    [code] = [x for x in suggest(c, ram_box(), [inst("qwen2.5-coder:1.5b", 1.0), inst("llama3.2:3b", 2)])
              if x.route == "code"]
    assert code.action == "use-installed" and code.model_tag == "qwen2.5-coder:1.5b"
    assert code.commands == [] and code.alternative == "qwen2.5-coder:7b"  # optional upgrade


def test_too_big_local_model_flagged_with_smaller_alternative():
    c = cfg(models={"coder": {"provider": "local", "id": "qwen2.5-coder:14b"},
                    "small": {"provider": "local", "id": "llama3.2:3b"}},
            routes={"code": {"models": ["coder"]}, "quick": {"models": ["small"]}})
    [s] = [x for x in suggest(c, ram_box(8), [inst("llama3.2:3b", 2)]) if x.route == "code"]
    assert s.action == "too-big" and s.model_tag == "qwen2.5-coder:14b"
    assert s.alternative == "qwen2.5-coder:1.5b"  # largest coder under the 4 GB budget
    assert any("does NOT fit" in r for r in s.reasons) and any("swap" in r for r in s.reasons)
    assert "models: [local-qwen2.5-coder-1.5b]" in s.yaml


def test_configured_but_not_installed_is_pull_only_when_listed():
    c = cfg(models={"r1": {"provider": "local", "id": "deepseek-r1:8b"},
                    "big": {"provider": "cloud", "id": "big-1"},
                    "small": {"provider": "local", "id": "llama3.2:3b"}},
            routes={"reasoning": {"models": ["big", "r1"]}, "quick": {"models": ["small"]}})
    [s] = [x for x in suggest(c, ram_box(free_gb=3), [inst("llama3.2:3b", 2)]) if x.route == "reasoning"]
    assert s.action == "pull" and s.commands == ["ollama pull deepseek-r1:8b"]
    assert "models: [r1, big]" in s.yaml
    assert any("only ~3.0 GB RAM is free" in r for r in s.reasons)
    # Ollama unreachable: don't claim it's missing.
    assert not [x for x in suggest(c, ram_box(), [], listed=set()) if x.route == "reasoning"]


def test_route_kind_inference():
    c = cfg(routes={
        "writing": {"models": ["small"], "keywords": ["proofread", "email"]},
        "plan-stuff": {"models": ["small"]},
        "misc": {"models": ["small"], "description": "Describe an image"},
        "quick": {"models": ["small"]},
    })
    kinds = {n: route_kind(r) for n, r in c.routes.items()}
    assert kinds == {"writing": "general", "plan-stuff": "reasoning", "misc": "vision", "quick": "quick"}
    names = ("decode", "breakfast-menu", "aftermath", "codegen", "planner", "myCode", "quickchat", "fast_chat")
    c = cfg(routes={n: {"models": ["small"]} for n in names}, default_route="decode")
    assert [route_kind(c.routes[n]) for n in names] == [  # a stem inside a word is not that word
        "general", "general", "general", "code", "reasoning", "code", "quick", "quick"]


def test_report_shape_and_prices_file(tmp_path):
    (tmp_path / "prices.json").write_text(json.dumps(
        {"_note": "x", "big": {"input": 3, "output": 15}, "bad": {"input": "?"}}))
    assert load_prices() == {"big": (3.0, 15.0)}
    rep = build_report(cfg(), ram_box(), [inst("llama3.2:3b", 2)], {}, load_prices())
    assert rep["budget"]["gb"] == 11.2
    assert {c["model"]: c["installed"] for c in rep["configured_local"]} == {"small": True, "coder": False}
    json.dumps(rep)  # JSON-serialisable


def test_a_model_listed_without_a_size_says_size_unknown_not_none():
    """Found in step 5: a server that lists models without sizes (scripts/fake_ollama.py) gave need ~None GB."""
    from trioditis.hardware import format_report
    rep = build_report(cfg(), ram_box(), [Installed("local", "tiny:1b", None)], {}, {})
    row = next(ln for ln in format_report(rep).splitlines() if "tiny:1b" in ln)
    assert "None" not in row and "size unknown" in row


# ------------------------------------------------------------------ probes fail soft

def test_run_fails_soft(monkeypatch):
    monkeypatch.setattr(hwm, "_find_tool", lambda name, dirs: "/usr/bin/" + name)

    def boom(*a, **k):
        raise subprocess.TimeoutExpired("x", 3)

    monkeypatch.setattr(hwm.subprocess, "run", boom)
    assert hwm._run("nvidia-smi") is None and hwm._nvidia() == []
    monkeypatch.setattr(hwm, "_find_tool", lambda name, dirs: None)
    assert hwm._run("nvidia-smi") is None


def test_probe_tools_never_run_from_the_current_folder(tmp_path, monkeypatch):
    # Audit C12/S15: on Windows shutil.which looks in the current folder first, even with an
    # explicit path, so a planted nvidia-smi.exe next to the config would run.
    for name in ("nvidia-smi", "nvidia-smi.exe", "sysctl", "sysctl.exe"):
        (tmp_path / name).write_text("planted")
        (tmp_path / name).chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))
    ran = []
    monkeypatch.setattr(hwm.subprocess, "run",
                        lambda cmd, **k: ran.append(cmd[0]) or subprocess.CompletedProcess(cmd, 1, "", ""))
    hwm._run("nvidia-smi")
    hwm._run("sysctl", "-n", "hw.memsize")
    assert not [exe for exe in ran if Path(exe).resolve().parent == tmp_path.resolve()]
    assert hwm._find_tool("nvidia-smi", [".", "", str(tmp_path.name)]) is None


@pytest.mark.parametrize("machine, arm64_flag, apple", [
    ("arm64", None, True),       # native arm64 Python
    ("x86_64", "1\n", True),    # x86_64 Python under Rosetta on an M-series Mac (audit C14)
    ("x86_64", "0\n", False),   # Intel Mac
    ("x86_64", None, False),     # Intel Mac on an older macOS without the key
])
def test_apple_silicon_is_found_under_rosetta(monkeypatch, machine, arm64_flag, apple):
    answers = {"machdep.cpu.brand_string": "Apple M2" if apple else "Intel Core i7",
               "hw.memsize": str(16 * GiB), "hw.optional.arm64": arm64_flag}
    monkeypatch.setattr(hwm, "_run", lambda *a, **k: answers.get(a[-1]))
    monkeypatch.setattr(hwm.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(hwm.platform, "machine", lambda: machine)
    hw = hwm.detect()
    assert hw.unified_memory is apple
    assert ("Intel Mac" in " ".join(hw.notes)) is not apple
    assert hw.arch == ("arm64" if apple else "x86_64")
    assert ("Rosetta" in " ".join(hw.notes)) is (apple and machine == "x86_64")
    if apple:
        assert memory_budget(hw).bytes == int(16 * GiB * 0.65)  # unified memory, not 70% of RAM


def test_probe_tool_folders_are_fixed_and_absolute():
    import ntpath
    win = hwm._tool_dirs(windows=True, env={"SystemRoot": r"D:\Win", "ProgramFiles": r"D:\PF"})
    assert win == [r"D:\Win\System32", r"D:\PF\NVIDIA Corporation\NVSMI"]
    # A relative or empty value never brings in the current folder.
    odd = hwm._tool_dirs(windows=True, env={"SystemRoot": ".", "ProgramFiles": ""})
    assert odd == [r"C:\Windows\System32", r"C:\Program Files\NVIDIA Corporation\NVSMI"]
    assert all(ntpath.isabs(d) for d in win + odd)
    posix = hwm._tool_dirs(windows=False)
    assert all(d.startswith("/") for d in posix) and "/usr/bin" in posix


def test_nvidia_parsing(monkeypatch):
    monkeypatch.setattr(hwm, "_run", lambda *a, **k: "NVIDIA GeForce RTX 3060, 12288\ngarbage\n")
    [g] = hwm._nvidia()
    assert g.name == "NVIDIA GeForce RTX 3060" and g.vram_bytes == 12 * GiB and not g.shared


def test_linux_sysfs_probes(tmp_path):
    for card, dev, vram in (("card0", "0x1681", "536870912"), ("card1", "0x744c", str(24 * GiB))):
        d = tmp_path / card / "device"
        d.mkdir(parents=True)
        (d / "vendor").write_text("0x1002\n")
        (d / "device").write_text(dev + "\n")
        (d / "mem_info_vram_total").write_text(vram + "\n")
    (tmp_path / "card0-eDP-1").mkdir()  # connector: ignored
    apu, dgpu = hwm._linux_drm(str(tmp_path))
    assert apu.shared and "680M" in apu.name
    assert not dgpu.shared and dgpu.vram_bytes == 24 * GiB
    assert hwm._linux_drm(str(tmp_path / "missing")) == []
    assert hwm._linux_mem(str(tmp_path / "missing")) == (None, None)
    (tmp_path / "meminfo").write_text("MemTotal:  16000000 kB\nMemAvailable: 8000000 kB\n")
    assert hwm._linux_mem(str(tmp_path / "meminfo")) == (16000000 * 1024, 8000000 * 1024)


def test_detect_never_raises(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(hwm.platform, "system", lambda: "Linux")
    for fn in ("_linux_mem", "_linux_cpu", "_nvidia", "_linux_drm"):
        monkeypatch.setattr(hwm, fn, boom)
    hw = hwm.detect()
    assert hw.ram_total is None and hw.gpus == [] and len(hw.notes) == 4
    assert memory_budget(hw).bytes == 4 * GB


def test_windows_probe_struct_and_registry(monkeypatch):
    """Runs anywhere: fakes kernel32 and winreg to exercise the Windows probe end to end."""
    import ctypes
    import sys
    import types

    seen = {}

    def global_memory_status_ex(ref):
        st = ref._obj
        # MEMORYSTATUSEX is 64 bytes on Windows (DWORD = 4 bytes there, 8 on Linux).
        seen["dwLength"] = st.dwLength
        st.ullTotalPhys, st.ullAvailPhys = 32 * GiB, 20 * GiB
        return 1

    kernel32 = types.SimpleNamespace(GlobalMemoryStatusEx=global_memory_status_ex)
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(kernel32=kernel32), raising=False)

    class Key:
        def __enter__(self): return self
        def __exit__(self, *a): return False

    winreg = types.ModuleType("winreg")
    winreg.HKEY_LOCAL_MACHINE = object()
    winreg.OpenKey = lambda root, path: seen.setdefault("path", path) and Key()
    winreg.QueryValueEx = lambda k, name: ("  AMD Ryzen 7 7840U w/ Radeon 780M Graphics  ", 1)
    monkeypatch.setitem(sys.modules, "winreg", winreg)

    cpu, total, avail = hwm._windows()
    assert (cpu, total, avail) == ("AMD Ryzen 7 7840U w/ Radeon 780M Graphics", 32 * GiB, 20 * GiB)
    assert seen["path"] == r"HARDWARE\DESCRIPTION\System\CentralProcessor\0"
    assert seen["dwLength"] == 8 + 7 * 8 + (8 if ctypes.sizeof(ctypes.c_ulong) == 8 else 0)

    # No registry access: falls back to platform.processor(), memory still reported.
    winreg.OpenKey = lambda root, path: (_ for _ in ()).throw(OSError("denied"))
    monkeypatch.setattr(hwm.platform, "processor", lambda: "Intel64 Family 6")
    assert hwm._windows() == ("Intel64 Family 6", 32 * GiB, 20 * GiB)


def test_detect_windows_branch(monkeypatch):
    monkeypatch.setattr(hwm.platform, "system", lambda: "Windows")
    monkeypatch.setattr(hwm.platform, "machine", lambda: "AMD64")
    monkeypatch.setattr(hwm, "_windows", lambda: ("Ryzen", 16 * GB, 8 * GB))
    monkeypatch.setattr(hwm, "_nvidia", lambda: [])
    hw = hwm.detect()
    assert (hw.os, hw.cpu, hw.ram_total, hw.ram_available) == ("Windows", "Ryzen", 16 * GB, 8 * GB)
    assert hw.gpus == [] and any("only NVIDIA" in n for n in hw.notes)
    assert memory_budget(hw).shared  # no discrete GPU found: budget comes from RAM

    def boom():
        raise OSError("no kernel32")

    monkeypatch.setattr(hwm, "_windows", boom)
    hw = hwm.detect()
    assert hw.ram_total is None and any("windows probe failed" in n for n in hw.notes)


# ------------------------------------------------------------------ installed models + HTTP

TAGS = {"models": [
    {"name": "llama3.2:3b", "size": 2_019_393_189,
     "details": {"parameter_size": "3.2B", "quantization_level": "Q4_K_M", "family": "llama"}},
    {"name": "nomic-embed-text:latest", "size": 274_302_450, "capabilities": ["embedding"]},
    "junk",
]}


def test_installed_models_queries_only_local_providers():
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(200, json=TAGS)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await installed_models(cfg(), c)

    models, errors = asyncio.run(go())
    assert seen == ["http://localhost:11434/api/tags"] and errors == {}
    assert [m.name for m in models] == ["llama3.2:3b", "nomic-embed-text:latest"]
    assert models[0].parameter_size == "3.2B" and hwm.installed_kinds(models[1]) == ("embeddings",)


def test_installed_models_fail_soft():
    def handler(req):
        raise httpx.ConnectError("down")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await installed_models(cfg(), c)

    assert asyncio.run(go()) == ([], {"local": "ConnectError"})


def test_hardware_endpoint(monkeypatch):
    monkeypatch.setattr(hwm, "detect", lambda: ram_box())
    calls = []

    def handler(req):
        calls.append(req.url.path)
        assert req.url.host == "localhost"  # hardware info never goes to the cloud
        return httpx.Response(200, json=TAGS)

    c = make_client(handler)
    r = c.get("/v1/hardware")
    assert r.status_code == 200
    rep = r.json()
    assert rep["hardware"]["cpu"] == "Ryzen" and rep["budget"]["gb"] == 11.2
    assert {m["name"] for m in rep["installed"]} == {"llama3.2:3b", "nomic-embed-text:latest"}
    coder = next(x for x in rep["configured_local"] if x["model"] == "coder")
    assert coder["installed"] is False and coder["fits"] is None  # unknown size: no guessing
    c.get("/v1/hardware")
    assert calls == ["/api/tags"]  # cached


def test_hardware_endpoint_requires_auth(monkeypatch):
    monkeypatch.setenv("TRIODITIS_API_KEY", "router-key-" + "x" * 30)
    monkeypatch.setattr(hwm, "detect", lambda: ram_box())
    c = make_client(lambda req: httpx.Response(200, json=TAGS))
    assert c.get("/v1/hardware").status_code == 401


def test_hardware_report_is_published_for_dashboards(tmp_path, monkeypatch):
    """At startup the router writes the same report as /v1/hardware to a file (0600)."""
    import json as _json
    import os as _os

    import httpx as _httpx
    from fastapi.testclient import TestClient as _TC

    import trioditis.hardware as hwmod
    from trioditis.app import create_app
    from trioditis_metrics import BudgetCaps, BudgetGuard, MetricsDB, Prices

    monkeypatch.setattr(hwmod, "detect", lambda: hwmod.Hardware(os="Linux", arch="x86_64", cpu="test", cores=4,
                                                                ram_total=16 * hwmod.GB, ram_available=8 * hwmod.GB))
    out = tmp_path / "hardware.json"
    db = MetricsDB(tmp_path / "m.db")
    app = create_app(cfg(), transport=_httpx.MockTransport(lambda r: _httpx.Response(200, json={"models": []})),
                     metrics=db, budget=BudgetGuard(db, BudgetCaps()), prices=Prices(tmp_path / "p.json"),
                     hardware_file=out)
    with _TC(app):
        import time as _t
        for _ in range(50):
            if out.exists():
                break
            _t.sleep(0.05)
    rep = _json.loads(out.read_text())
    assert rep["hardware"]["cpu"] == "test" and "suggestions" in rep and rep["generated_at"] > 0
    if _os.name == "posix":
        assert out.stat().st_mode & 0o777 == 0o600


def test_suggested_and_example_context_never_exceeds_what_the_docs_tell_ollama_to_serve():
    """context_tokens above the served window means long prompts are cut without an error."""
    import re
    from pathlib import Path

    import yaml

    from trioditis import hardware

    repo = Path(__file__).resolve().parent.parent
    served = int(re.search(r"OLLAMA_CONTEXT_LENGTH=(\d+)", (repo / "docs/vscode-cline.md").read_text(encoding="utf-8")).group(1))
    assert hardware.SERVED_CONTEXT == served
    for path in ("config.example.yaml", "trioditis/templates/config.example.yaml"):
        cfg = yaml.safe_load((repo / path).read_text(encoding="utf-8"))
        local = {p for p, v in cfg["providers"].items() if v.get("local")}
        assert local, path
        too_big = {n: m["context_tokens"] for n, m in cfg["models"].items()
                   if m["provider"] in local and m.get("context_tokens", 8192) > served}
        assert too_big == {}, f"{path}: above OLLAMA_CONTEXT_LENGTH={served}: {too_big}"


# llama-server b13547's real answers (20 Dec 2026), trimmed: it has no /api/tags, only the OpenAI listing.
LLAMACPP_MODELS = {"object": "list", "data": [
    {"id": "llama3.2-3b", "object": "model", "owned_by": "llamacpp",
     "meta": {"n_ctx": 4096, "n_params": 3212749888, "size": 2011539712, "ftype": "Q4_K - Medium"}},
    {"id": "nomic-embed-text", "object": "model", "owned_by": "llamacpp",
     "meta": {"n_ctx": 2048, "n_embd": 768, "n_params": 136727040, "size": 273533952, "ftype": "F16"}},
    "junk",
]}
LLAMACPP_404 = {"error": {"message": "File Not Found", "type": "not_found_error", "code": 404}}


def llamacpp_cfg(**over):
    return cfg(providers={"llamacpp": {"base_url": "http://127.0.0.1:8080/v1", "local": True},
                          "cloud": {"base_url": "https://api.example.com/v1", "api_key_env": "CLOUD_KEY"}},
               models={"small": {"provider": "llamacpp", "id": "llama3.2-3b"},
                       "r1": {"provider": "llamacpp", "id": "deepseek-r1:8b"},
                       "big": {"provider": "cloud", "id": "big-1"}},
               routes={"reasoning": {"models": ["big", "r1"]}, "quick": {"models": ["small"]}}, **over)


def test_installed_models_on_a_server_without_ollamas_listing_use_the_openai_one():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json=LLAMACPP_MODELS)
        return httpx.Response(404, json=LLAMACPP_404)

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await installed_models(llamacpp_cfg(), c)

    models, errors = asyncio.run(go())
    assert seen == ["/api/tags", "/v1/models"] and errors == {}
    assert [(m.provider, m.name, m.size_bytes) for m in models] == [
        ("llamacpp", "llama3.2-3b", 2011539712), ("llamacpp", "nomic-embed-text", 273533952)]
    assert models[0].parameter_size == "3.2B" and models[0].quantization == "Q4_K - Medium"
    assert hwm.installed_kinds(models[1]) == ("embeddings",)



# LM Studio (llmster 0.1.6) answers every path it doesn't have with HTTP 200 and an error object (20 Dec 2026).
LMSTUDIO_MODELS = {"object": "list", "data": [
    {"id": "text-embedding-nomic-embed-text", "object": "model", "owned_by": "organization_owner"},
    {"id": "llama-3.2-3b", "object": "model", "owned_by": "organization_owner"}]}


def test_a_server_that_answers_ollamas_listing_path_with_200_and_an_error_is_not_taken_for_an_empty_ollama():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json=LMSTUDIO_MODELS)
        return httpx.Response(200, json={"error": f"Unexpected endpoint or method. (GET {req.url.path})"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await installed_models(llamacpp_cfg(), c)

    models, errors = asyncio.run(go())
    assert seen == ["/api/tags", "/v1/models", "/api/v1/models"] and errors == {}   # no sizes: LM Studio's own listing asked
    assert [(m.name, m.size_bytes) for m in models] == [("text-embedding-nomic-embed-text", None), ("llama-3.2-3b", None)]


# LM Studio's own listing beside /v1, GET /api/v1/models (llmster 0.1.6, 20 Dec 2026), trimmed.
LMSTUDIO_REST = {"models": [
    {"type": "embedding", "publisher": "probe", "key": "text-embedding-nomic-embed-text", "size_bytes": 274290656,
     "params_string": None, "quantization": {"name": "F16", "bits_per_weight": 16}, "loaded_instances": []},
    {"type": "llm", "publisher": "probe", "key": "llama-3.2-3b", "size_bytes": 2019377376, "params_string": "3B",
     "quantization": {"name": "Q4_K_M", "bits_per_weight": 4}, "loaded_instances": []},
    {"type": "llm", "key": "not-in-the-openai-listing", "size_bytes": 5}, "junk"]}


def test_lm_studio_models_get_their_sizes_from_its_own_listing():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        if req.url.path == "/v1/models":
            return httpx.Response(200, json=LMSTUDIO_MODELS)
        if req.url.path == "/api/v1/models":
            return httpx.Response(200, json=LMSTUDIO_REST)
        return httpx.Response(200, json={"error": f"Unexpected endpoint or method. (GET {req.url.path})"})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await installed_models(llamacpp_cfg(), c)

    models, errors = asyncio.run(go())
    assert seen == ["/api/tags", "/v1/models", "/api/v1/models"] and errors == {}
    assert [(m.name, m.size_bytes, m.parameter_size, m.quantization) for m in models] == [
        ("text-embedding-nomic-embed-text", 274290656, None, "F16"), ("llama-3.2-3b", 2019377376, "3B", "Q4_K_M")]
    assert hwm.installed_kinds(models[0]) == ("embeddings",)


def test_a_long_model_name_keeps_the_installed_columns_in_line():
    rep = build_report(llamacpp_cfg(), ram_box(), [inst("text-embedding-nomic-embed-text-v1.5", 0.08, "llamacpp"),
                                                   inst("llama-3.2-3b", 2, "llamacpp")])
    text = hwm.format_report(rep).split("Installed local models\n")[1].split("\n\n")[0]
    rows = text.splitlines()
    assert len(rows) == 2 and len({r.index(" GB") for r in rows}) == 1, rows


def test_ollama_with_no_models_is_still_ollama():
    seen = []

    def handler(req):
        seen.append(req.url.path)
        return httpx.Response(200, json={"models": []})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            return await installed_models(llamacpp_cfg(), c)

    assert asyncio.run(go()) == ([], {}) and seen == ["/api/tags"]

def test_suggestions_for_a_server_other_than_ollama_never_say_ollama_pull():
    c = llamacpp_cfg(embeddings={"provider": "llamacpp", "model": "nomic-embed-text"})
    out = suggest(c, ram_box(), [inst("llama3.2-3b", 2, "llamacpp")], listed={"llamacpp"})
    assert out, "the reasoning route and the embeddings model should both get a suggestion"
    assert not [cmd for s in out for cmd in s.commands if "ollama" in cmd]
    assert all(any("llamacpp" in r for r in s.reasons) for s in out if s.action == "pull")


def test_a_failed_listing_names_no_particular_server():
    rep = build_report(llamacpp_cfg(), ram_box(), [], errors={"llamacpp": "ConnectError"})
    text = hwm.format_report(rep)
    assert "llamacpp: could not list models (ConnectError)" in text and "Ollama" not in text.split("Note:")[0]


def test_the_size_note_names_ollama_show_only_when_a_local_server_is_ollama():
    """The note under the report said "check with `ollama show <tag>`" on llama.cpp too (found by the 21 Dec run
    against llama-server b13547), a command that server can't answer."""
    other = hwm.format_report(build_report(llamacpp_cfg(), ram_box(), [inst("llama3.2-3b", 2, "llamacpp")]))
    assert "ollama show" not in other and "approximate" in other
    assert "ollama show" in hwm.format_report(build_report(cfg(), ram_box(), [inst("llama3.2:3b", 2)]))


def test_a_model_ollama_runs_elsewhere_is_never_suggested_or_counted_as_local():
    """Ollama's listing marks such a model with remote_host (api/types.go, ListModelResponse)."""
    tags = {"models": [{"name": "big:120b-cloud", "size": 380, "remote_host": "https://ollama.com:443",
                        "remote_model": "big:120b"}]}

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=tags))) as c:
            return await installed_models(cfg(), c)

    installed, errors = asyncio.run(go())
    assert errors == {} and installed[0].remote == "https://ollama.com:443" and installed[0].size_bytes is None
    conf = parse_config({
        "providers": {"local": {"base_url": "http://127.0.0.1:11434/v1", "local": True},
                      "c": {"base_url": "https://api.example.com/v1"}},
        "models": {"far": {"provider": "local", "id": "big:120b-cloud"}, "paid": {"provider": "c"}},
        "routes": {"general": {"models": ["paid", "far"]}}, "default_route": "general"})
    report = hwm.build_report(conf, ram_box(), installed)
    [one] = report["configured_local"]
    assert one["fits"] is None and one["size_gb"] is None and "another server" in one["size_source"]
    [s] = report["suggestions"]
    assert s["action"] == "pull" and "big:120b" not in s["model_tag"] and "has no local model" in s["reasons"][0]
    assert "runs on https://ollama.com:443" in hwm.format_report(report)
