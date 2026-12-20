import json
import os
import re
import shutil
import subprocess as sp
import sys
from pathlib import Path

import yaml
from service import HOST, ROOT, RUN

REPOS = ROOT.parent
SIM = REPOS / "virtual-loom-3d"
GW = REPOS / "loom-gateway"
WEAVER = REPOS / "weaver"
ARENA = REPOS / "loom-arena"
CONDA = Path.home() / "miniconda3/envs/loom-motion"
CHROME = Path(os.environ["ProgramFiles"]) / "Google/Chrome/Application/chrome.exe"
PC = shutil.which("process-compose.exe") or str(Path.home() / ".local/bin/process-compose.exe")
EXE = {
    "virtual-backend": SIM / "backend/.venv/Scripts/virtual-loom.exe",
    "loom-gateway": CONDA / "Scripts/loom-gateway.exe",
    "weaver": WEAVER / ".venv/Scripts/weaver.exe",
    "loom-arena": ARENA / ".venv/Scripts/loom-arena.exe",
}
KEYS = {
    "virtual-backend": "LOOM_VIRTUAL",
    "virtual-renderer": "LOOM_RENDERER",
    "loom-gateway": "LOOM_GATEWAY",
    "weaver": "WEAVER_API",
    "loom-arena": "LOOM_ARENA",
}


def settings():
    env = {}
    for line in (ROOT / ".env").read_text("utf-8-sig").splitlines():
        line = line.split("#")[0].strip()
        if line:
            key, value = line.split("=", 1)
            env[key.strip()] = value.strip().strip("\"'")
    # Existing local .env files predate Arena. Keep their Weaver port intact.
    env.setdefault("LOOM_ARENA_PORT", "8791")
    env.setdefault("LOOM_ARENA_HOST", HOST)
    if env["LOOM_ARENA_HOST"] not in (HOST, "0.0.0.0"):
        raise ValueError("LOOM_ARENA_HOST = 127.0.0.1 / 0.0.0.0")
    ports = set()
    for key in [*KEYS.values(), "LOOM_GRBL", "LOOM_COMPOSE", "LOOM_EVAL", "LOOM_CAMERA"]:
        port = int(env[key + "_PORT"])
        if not 1 <= port <= 65535 or port in ports:
            raise ValueError(f".env 端口无效或重复 {key} {port}")
        ports.add(port)
        url = f"http://{HOST}:{port}"
        if key in KEYS.values() or key == "LOOM_COMPOSE":
            raw = env.get(key + "_URL", url)
            if re.sub(r"\$\{(\w+)\}", lambda m: env[m[1]], raw) != url:
                raise ValueError(f".env {key}_URL 应为 {url}")
            env[key + "_URL"] = url
    if env["LOOM_RENDERER_MODE"] not in ("headless", "headed"):
        raise ValueError("LOOM_RENDERER_MODE = headless / headed")
    return env


def has_serve():
    result = sp.run([EXE["weaver"], "--help"], capture_output=True, timeout=20, check=False)
    if result.returncode:
        raise RuntimeError(result.stderr.decode(errors="replace"))
    return bool(re.search(rb"\bserve\b", result.stdout))


def read(path):
    return yaml.safe_load(path.read_text("utf8"))


def save(path, obj):
    path.write_text(yaml.safe_dump(obj, allow_unicode=True, sort_keys=False), "utf8")


def arena_config(env, rack):
    return {
        "base_config": str(ARENA / "config/arena.yaml"),
        "arena": {"host": env["LOOM_ARENA_HOST"], "port": int(env["LOOM_ARENA_PORT"])},
        "gateway": {"base_url": env["LOOM_GATEWAY_URL"]},
        "virtual_stage": {
            "http_base_url": env["LOOM_VIRTUAL_URL"],
            "ws_base_url": env["LOOM_VIRTUAL_URL"].replace("http://", "ws://", 1),
        },
        "probe": {
            "mode": "gateway",
            "slots": [slot["slot_id"] for slot in rack["slots"]],
            "actions_per_slot": 24,
        },
    }


def render(env, mode, serve):
    def port(key):
        return int(env[key + "_PORT"])

    source = (ROOT / "process-compose.yaml").read_text("utf8")
    graph = yaml.safe_load(re.sub(r'"\$\{(\w+_PORT)\}"', lambda m: env[m[1]], source))
    services = graph["processes"]
    core = mode == "core"
    commands = {}
    headless = env["LOOM_RENDERER_MODE"] == "headless"
    arena = mode == "arena"
    matrix = mode == "dev" and serve

    def add(name, cfg):
        path = RUN / (name + ".yaml")
        save(path, cfg)
        commands[name] = [str(EXE[name]), "serve", "--config", str(path)]

    if core:
        del services["virtual-backend"], services["virtual-renderer"]
        del services["loom-gateway"]["depends_on"], services["weaver"]["depends_on"]["virtual-renderer"]
    else:
        rack = read(SIM / "config" / ("presets/matrix_8.yaml" if mode in ("dev", "arena") else "virtual_rack.yaml"))
        rack["machine_config"] = str(SIM / rack["machine_config"])
        rack["server"].update(http_port=port("LOOM_VIRTUAL"), grbl_tcp_port=port("LOOM_GRBL"))
        if matrix:
            # 在渲染器首帧之前准备画面，避免上滑策略落在默认靶纸上。
            services["virtual-renderer"]["entrypoint"].append("--matrix")
            if headless:
                rack["cameras"]["sentry"]["fps"] = 2
                rack["cameras"]["hand"]["fps"] = 4
        add("virtual-backend", rack)
        if arena:
            # Arena consumes touch frames directly. Weaver's camera renderer is optional.
            if headless:
                del services["virtual-renderer"]
            add("loom-arena", arena_config(env, rack))
    if "virtual-renderer" in services:
        size = "480,320" if matrix else "800,600"
        flags = ["--headless=new", f"--window-size={size}"] if headless else []
        commands["virtual-renderer"] = [
            str(CHROME), *flags, "--no-first-run", "--no-default-browser-check",
            "--disable-background-networking", f"--user-data-dir={RUN / 'renderer-profile'}",
            env["LOOM_VIRTUAL_URL"] + "/"]

    preset = GW / "config/presets" / ("hardware.yaml" if core else "virtual.yaml")
    gateway = read(preset)
    gateway["server"]["port"] = port("LOOM_GATEWAY")
    for rack in gateway["racks"].values():
        for key in ("machine_config", "phones_config", "profiles_dir"):
            rack[key] = str((preset.parent / rack[key]).resolve())
        if core:
            rack["hardware"]["serial_port"] = env["LOOM_SERIAL_DEVICE"]
            for camera in rack["hardware"]["cameras"]:
                for key in ("snapshot_url", "mjpeg_url"):
                    camera[key] = re.sub(r":\d+/", ":" + env["LOOM_CAMERA_PORT"] + "/", camera[key])
        else:
            rack["virtual"].update(daemon_base_url=env["LOOM_VIRTUAL_URL"],
                                   grbl_socket_url=f"socket://{HOST}:{port('LOOM_GRBL')}")
    add("loom-gateway", gateway)
    if not arena:
        del services["loom-arena"]
    if serve and mode in ("dev", "core"):
        weaver = read(WEAVER / "config" / ("weaver.yaml" if core else "presets/virtual.yaml"))
        weaver.update(gateway_url=env["LOOM_GATEWAY_URL"], artifacts=str(RUN / "artifacts"))
        if matrix and headless:
            # 等待新帧的时限与图像本身的有效期分开控制。
            weaver.update(frame_timeout_s=25, max_age_ms=2000, poll_ms=75)
        weaver["api"]["port"] = port("WEAVER_API")
        weaver["storage"]["path"] = str(RUN / ("hardware.db" if core else "weaver.db"))
        add("weaver", weaver)
    else:
        del services["weaver"]
    for service in services.values():
        service["working_dir"] = str(ROOT)
        service["entrypoint"][0] = sys.executable
        service["entrypoint"][2] = str(ROOT / "scripts/service.py")
    save(RUN / "stack.yaml", graph)
    (RUN / "commands.json").write_text(json.dumps(commands), "utf8")
    return list(services)
