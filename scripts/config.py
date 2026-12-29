import copy
import json
import os
import re
import shutil
import subprocess as sp
import sys
from pathlib import Path

import yaml
from service import HOST, ROOT, RUN, SIMULATOR

REPOS = ROOT.parent
SIM = REPOS / SIMULATOR
GW = REPOS / "loom-gateway"
WEAVER = REPOS / "weaver"
ARENA = REPOS / "loom-arena"
CONDA = Path.home() / "miniconda3/envs/loom-motion"
VIRTUAL_SERVER = ROOT / "scripts/virtual_server.py"
PC = shutil.which("process-compose.exe") or str(Path.home() / ".local/bin/process-compose.exe")
EXE = {
    SIMULATOR: SIM / "backend/.venv/Scripts/virtual-loom.exe",
    "loom-gateway": CONDA / "Scripts/loom-gateway.exe",
    "weaver": WEAVER / ".venv/Scripts/weaver.exe",
    "loom-arena": ARENA / ".venv/Scripts/loom-arena.exe",
}
KEYS = {
    SIMULATOR: "LOOM_VIRTUAL",
    "loom-gateway": "LOOM_GATEWAY",
    "weaver": "WEAVER_API",
    "loom-arena": "LOOM_ARENA",
}


def find_chrome():
    candidates = []
    if override := os.environ.get("LOOM_CHROME_PATH"):
        candidates.append(Path(override).expanduser())
    for key in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        if base := os.environ.get(key):
            candidates.append(Path(base) / "Google/Chrome/Application/chrome.exe")
    for path in candidates:
        if path.is_file():
            return path
    if path := shutil.which("chrome"):
        return Path(path)
    # Keep a concrete path for the startup diagnostic, even on a minimal host.
    return candidates[0] if candidates else Path("chrome.exe")


CHROME = find_chrome()


def resolve_path(value, src_dir, config_dir, repo_dir):
    path = Path(value).expanduser()
    if path.is_absolute():
        return path.resolve()
    for base in (src_dir, config_dir, repo_dir):
        candidate = (base / path).resolve()
        if candidate.exists():
            return candidate
    if path.parts[:1] == ("config",):
        base = repo_dir
    elif path.parts[:1] == ("..",):
        base = src_dir
    else:
        base = config_dir
    return (base / path).resolve()


def settings():
    env = {}
    lines = {}
    env_file = ROOT / ".env"
    try:
        raw_lines = env_file.read_text("utf-8-sig").splitlines()
    except FileNotFoundError:
        raise FileNotFoundError(
            f"缺少配置文件 {env_file}，请直接运行 .\\loom.ps1，或先将 .env.example 复制为 .env"
        ) from None
    for number, line in enumerate(raw_lines, 1):
        line = line.split("#")[0].strip()
        if not line:
            continue
        key, sep, value = line.partition("=")
        key = key.strip()
        if not sep or not key:
            raise ValueError(f".env 第 {number} 行请写成 变量名=值，当前是 {line!r}")
        env[key] = value.strip().strip("\"'")
        lines[key] = number
    # Existing local .env files predate Arena. Keep their Weaver port intact.
    env.setdefault("LOOM_ARENA_PORT", "8791")
    env.setdefault("LOOM_ARENA_HOST", HOST)
    if env["LOOM_ARENA_HOST"] not in (HOST, "0.0.0.0"):
        raise ValueError("LOOM_ARENA_HOST = 127.0.0.1 / 0.0.0.0")
    ports = {}
    for key in [*KEYS.values(), "LOOM_GRBL", "LOOM_COMPOSE", "LOOM_EVAL", "LOOM_CAMERA"]:
        name = key + "_PORT"
        if name not in env:
            raise ValueError(f".env 缺少端口 {name}")
        try:
            port = int(env[name])
            if not 1 <= port <= 65535:
                raise ValueError
        except ValueError:
            raise ValueError(f".env {name} 应为 1 到 65535 的整数，当前是 {env[name]!r}") from None
        if port in ports:
            raise ValueError(f".env {name} 与 {ports[port]} 端口重复 {port}")
        env[name] = str(port)
        ports[port] = name

    for name, number in lines.items():
        if "${" not in env[name]:
            continue
        try:
            value = re.sub(r"\$\{(\w+)\}", lambda m: env[m[1]], env[name])
        except KeyError as exc:
            raise ValueError(f".env 第 {number} 行 {name} 引用了未知变量 {exc.args[0]}") from None
        if "${" in value:
            raise ValueError(f".env 第 {number} 行 {name} 变量引用格式错误，请写成 ${{变量名}}")
        env[name] = value
    for key in [*KEYS.values(), "LOOM_COMPOSE"]:
        name = key + "_URL"
        url = f"http://{HOST}:{env[key + '_PORT']}"
        if env.get(name, url) != url:
            raise ValueError(f".env {name} 应为 {url}")
        env[name] = url
    if env.setdefault("LOOM_VIRTUAL_BROWSER", "headless") not in ("headless", "headed"):
        raise ValueError("LOOM_VIRTUAL_BROWSER = headless / headed")
    env.setdefault("LOOM_COG_TWIN_DIR", os.environ.get("LOOM_COG_TWIN_DIR", ""))
    if env.get("LOOM_COG_TWIN_DIR", "").strip():
        env["LOOM_COG_TWIN_DIR"] = str(
            resolve_path(env["LOOM_COG_TWIN_DIR"], ROOT, SIM / "config", SIM)
        )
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


# exam 模式下考场的“网关”指回考场自己的一个空路径：内置压测在发出第一个动作前就会失败，
# 旁路录制则自动改从 3D 舞台读取手机布局。这样考场永远碰不到 Weaver 正在用的 :8760。
READONLY_GATEWAY = "/weaver-owns-gateway"


def arena_config(env, rack, *, watch=False):
    cfg = {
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
    if watch:
        cfg["gateway"] = {"base_url": env["LOOM_ARENA_URL"] + READONLY_GATEWAY, "rack_id": "readonly"}
        cfg["probe"]["mode"] = "sim_local"
    return cfg


def render(env, mode, serve, run_dir=None):
    target = RUN if run_dir is None else Path(run_dir)

    def port(key):
        return int(env[key + "_PORT"])

    source = (ROOT / "process-compose.yaml").read_text("utf8")
    graph = yaml.safe_load(re.sub(r'"?\$\{(\w+_PORT)\}"?', lambda m: env[m[1]], source))
    services = graph["processes"]
    core = mode == "core"
    commands = {}
    headless = env["LOOM_VIRTUAL_BROWSER"] == "headless"
    arena = mode == "arena"
    exam = mode == "exam"
    matrix = mode in ("dev", "exam") and serve

    def add(name, cfg):
        path = target / (name + ".yaml")
        save(path, cfg)
        if name == SIMULATOR:
            args = [str(EXE[name].with_name("python.exe")), "-B", str(VIRTUAL_SERVER), str(path)]
        else:
            args = [str(EXE[name]), "serve", "--config", str(path)]
        commands[name] = {"command": args}

    if core:
        del services[SIMULATOR], services["loom-gateway"]["depends_on"]
    else:
        rack_src = SIM / "config" / ("presets/matrix_8.yaml" if mode in ("dev", "arena", "exam") else "virtual_rack.yaml")
        rack = read(rack_src)
        sim_bases = (rack_src.parent, SIM / "config", SIM)
        rack["machine_config"] = str(resolve_path(rack.get("machine_config", "config/machine.yaml"), *sim_bases))
        twin = env.get("LOOM_COG_TWIN_DIR") or rack.get("cog_twin_dir") or REPOS / "loom-cog/dist/twin"
        rack["cog_twin_dir"] = str(resolve_path(twin, *sim_bases))
        for key in ("profiles_config", "device_profiles_config", "device_profiles"):
            if isinstance(rack.get(key), str):
                rack[key] = str(resolve_path(rack[key], *sim_bases))
        profiles_src = resolve_path("device_profiles.yaml", *sim_bases)
        profiles_dst = target / "device_profiles.yaml"
        if profiles_src.is_file():
            shutil.copyfile(profiles_src, profiles_dst)
        else:
            profiles_dst.unlink(missing_ok=True)
        rack["server"].update(http_port=port("LOOM_VIRTUAL"), grbl_tcp_port=port("LOOM_GRBL"))
        if matrix:
            # 在渲染器首帧之前准备画面，避免上滑策略落在默认靶纸上。
            services[SIMULATOR]["entrypoint"].append("--matrix")
            if headless:
                rack["cameras"]["sentry"]["fps"] = 2
                rack["cameras"]["hand"]["fps"] = 4
        add(SIMULATOR, rack)
        size = "480,320" if matrix else "800,600"
        flags = ["--headless=new", f"--window-size={size}"] if headless else []
        commands[SIMULATOR]["browser"] = [
            str(CHROME), *flags, "--no-first-run", "--no-default-browser-check",
            "--disable-background-mode", "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
            "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling",
            f"--user-data-dir={target / 'chrome-profile'}",
            env["LOOM_VIRTUAL_URL"] + "/"]
        if arena:
            # 只开考场（不开 Weaver）：网关空闲，可录标准卷也可跑内置压测。
            app = services.pop("weaver")
            app["entrypoint"][-1] = "loom-arena"
            app["readiness_probe"]["http_get"]["port"] = port("LOOM_ARENA")
            app["shutdown"]["command"] = "echo stop > .runtime/loom-arena.stop"
            services["loom-arena"] = app
            add("loom-arena", arena_config(env, rack))
        elif exam and serve:
            # 边干活边考试：考场只旁路读 3D 舞台，不连 8760 网关，与 Weaver 同级启动和关闭。
            app = copy.deepcopy(services["weaver"])
            app["entrypoint"][-1] = "loom-arena"
            app["readiness_probe"]["http_get"]["port"] = port("LOOM_ARENA")
            app["shutdown"]["command"] = "echo stop > .runtime/loom-arena.stop"
            services["loom-arena"] = app
            add("loom-arena", arena_config(env, rack, watch=True))

    preset = GW / "config/presets" / ("hardware.yaml" if core else "virtual.yaml")
    gateway = read(preset)
    gateway["server"]["port"] = port("LOOM_GATEWAY")
    gw_bases = (preset.parent, GW / "config", GW)
    for rack in gateway["racks"].values():
        for key in ("machine_config", "phones_config", "profiles_dir"):
            if rack.get(key) is not None:
                rack[key] = str(resolve_path(rack[key], *gw_bases))
        if core:
            rack["hardware"]["serial_port"] = env["LOOM_SERIAL_DEVICE"]
            for camera in rack["hardware"]["cameras"]:
                for key in ("snapshot_url", "mjpeg_url"):
                    if camera.get(key):
                        camera[key] = re.sub(r":\d+(?=/|$)", ":" + env["LOOM_CAMERA_PORT"], camera[key])
        else:
            rack["virtual"].update(daemon_base_url=env["LOOM_VIRTUAL_URL"],
                                   grbl_socket_url=f"socket://{HOST}:{port('LOOM_GRBL')}")
    add("loom-gateway", gateway)
    if serve and mode in ("dev", "core", "exam"):
        weaver = read(WEAVER / "config" / ("weaver.yaml" if core else "presets/virtual.yaml"))
        weaver.update(gateway_url=env["LOOM_GATEWAY_URL"], artifacts=str((target / "artifacts").resolve()))
        if matrix and headless:
            # 等待新帧的时限与图像本身的有效期分开控制。
            weaver.update(frame_timeout_s=25, max_age_ms=2000, poll_ms=75)
        weaver.setdefault("api", {})["port"] = port("WEAVER_API")
        db = target / ("hardware.db" if core else "artifacts/weaver.db")
        weaver.setdefault("storage", {})["path"] = str(db.resolve())
        add("weaver", weaver)
    elif not arena:
        del services["weaver"]
    for service in services.values():
        service["working_dir"] = str(ROOT)
        service["entrypoint"][0] = sys.executable
        service["entrypoint"][2] = str(ROOT / "scripts/service.py")
    save(target / "stack.yaml", graph)
    (target / "commands.json").write_text(json.dumps(commands), "utf8")
    return list(services)
