import json
import os
import re
import shutil
import subprocess as sp
import sys
from pathlib import Path

import android_bridge
import yaml
from service import HOST, RENDERER, ROOT, RUN, SIMULATOR

REPOS = ROOT.parent
SIM = REPOS / SIMULATOR
GW = REPOS / "loom-gateway"
WEAVER = REPOS / "weaver"
MAGIC_CLOTH = REPOS / "magic-cloth"
CLOTH_SERVE = ("-B", "-m", "service", "serve", "--config")
ARENA = REPOS / "loom-arena"
CONDA = Path.home() / "miniconda3/envs/loom"
VIRTUAL_SERVER = ROOT / "scripts/virtual_server.py"
PC = shutil.which("process-compose.exe") or str(Path.home() / ".local/bin/process-compose.exe")
EXE = {
    SIMULATOR: SIM / "backend/.venv/Scripts/virtual-loom.exe",
    "loom-gateway": CONDA / "Scripts/loom-gateway.exe",
    "weaver": WEAVER / ".venv/Scripts/weaver.exe",
    "magic-cloth": MAGIC_CLOTH / "pipeline/.venv/Scripts/python.exe",
    "loom-arena": ARENA / ".venv/Scripts/loom-arena.exe",
}
KEYS = {
    android_bridge.NAME: "ANDROID_GRPC",
    SIMULATOR: "LOOM_VIRTUAL",
    RENDERER: "LOOM_VIRTUAL",
    "loom-gateway": "LOOM_GATEWAY",
    "weaver": "WEAVER_API",
    "magic-cloth": "MAGIC_CLOTH",
    "loom-arena": "LOOM_ARENA",
}
WORKSPACE = ("dev", "exam")
ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
SECRET_KEY_RE = re.compile(r"(?:^|_)(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD)(?:$|_)", re.IGNORECASE)
RUNTIME_PREFIXES = ("LOOM_", "WEAVER_", "MAGIC_CLOTH_", "ANDROID_")


def runtime_env(env):
    return {
        k: v for k, v in env.items()
        if k.startswith(RUNTIME_PREFIXES)
        and (k == "WEAVER_LLM_API_KEY_ENV" or not SECRET_KEY_RE.search(k))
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


def settings(*, android=False, android_slot=None, auto_run=False):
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
        val = value.strip().strip("\"'")
        if key == "WEAVER_LLM_API_KEY_ENV":
            if val and val.lower() != "none" and not ENV_NAME_RE.fullmatch(val):
                raise ValueError(
                    f".env 第 {number} 行 WEAVER_LLM_API_KEY_ENV 应填写环境变量名（如 WEAVER_LLM_API_KEY），不能填写密钥本身"
                )
        elif SECRET_KEY_RE.search(key) and val:
            raise ValueError(
                f".env 第 {number} 行 {key} 疑似包含明文密钥，请改由进程环境变量注入，不要写入 .env"
            )
        env[key] = val
        lines[key] = number
    # Older .env files predate Arena and Magic Cloth.
    env.setdefault("LOOM_ARENA_PORT", "8791")
    env.setdefault("LOOM_ARENA_HOST", HOST)
    env.setdefault("MAGIC_CLOTH_PORT", "8795")
    env.setdefault("ANDROID_SDK_ROOT", r"C:\Android\Sdk")
    env.setdefault("ANDROID_AVD_NAME", "magic_cloth_api35")
    env.setdefault("ANDROID_GRPC_PORT", "8554")
    env.setdefault("ANDROID_ADB_SERIAL", "emulator-5554")
    env.setdefault("ANDROID_BRIDGE_SLOT", "phone_01")
    env.setdefault("MAGIC_CLOTH_APK_PATH", r"..\magic-cloth\workspace\builds\magic-cloth-x86_64.apk")
    # Only an explicit switch on this launch may start cruising or boot a device.
    env["WEAVER_AUTOSTART"] = "1" if auto_run else "0"
    env["LOOM_ANDROID"] = "1" if android else "0"
    if android_slot:
        env["ANDROID_BRIDGE_SLOT"] = android_slot
    if env.setdefault("MAGIC_CLOTH_ENABLED", "1") not in ("0", "1"):
        raise ValueError("MAGIC_CLOTH_ENABLED = 1 / 0")
    if env["LOOM_ARENA_HOST"] not in (HOST, "0.0.0.0"):
        raise ValueError("LOOM_ARENA_HOST = 127.0.0.1 / 0.0.0.0")
    ports = {}
    endpoints = dict.fromkeys(KEYS.values())  # Renderer shares the 3D server.
    for key in [*endpoints, "LOOM_GRBL", "LOOM_COMPOSE", "LOOM_CAMERA"]:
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
    for key in [*endpoints, "LOOM_COMPOSE"]:
        name = key + "_URL"
        scheme = "grpc" if key == "ANDROID_GRPC" else "http"
        url = f"{scheme}://{HOST}:{env[key + '_PORT']}"
        if env.setdefault(name, url) != url:
            raise ValueError(f".env {name} 应为 {url}")
    source = env.get("MAGIC_CLOTH_CONFIG") or MAGIC_CLOTH / "config/service.yaml"
    env["MAGIC_CLOTH_CONFIG"] = str((ROOT / Path(source).expanduser()).resolve())
    for key in ("ANDROID_SDK_ROOT", "MAGIC_CLOTH_APK_PATH"):
        env[key] = str((ROOT / Path(env[key]).expanduser()).resolve())
    if android:
        console = android_bridge.validate(env)
        for port in (console, console + 1):
            if port in ports:
                raise ValueError(f"ANDROID_ADB_SERIAL 与 {ports[port]} 端口重复 {port}")
    if env.setdefault("LOOM_VIRTUAL_BROWSER", "headless") not in ("headless", "headed"):
        raise ValueError("LOOM_VIRTUAL_BROWSER = headless / headed")
    if (fps_raw := (env.get("LOOM_VIRTUAL_CAMERA_FPS") or os.environ.get("LOOM_VIRTUAL_CAMERA_FPS") or "").strip()):
        try:
            fps_val = int(fps_raw)
            if not 1 <= fps_val <= 60:
                raise ValueError
        except ValueError:
            raise ValueError(f"LOOM_VIRTUAL_CAMERA_FPS 应为 1 到 60 的整数，当前是 {fps_raw!r}") from None
        env["LOOM_VIRTUAL_CAMERA_FPS"] = str(fps_val)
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


def cloth_config(env, slots):
    source = Path(env["MAGIC_CLOTH_CONFIG"])
    try:
        cfg = read(source)
    except (OSError, yaml.YAMLError) as exc:
        raise ValueError(f"魔法布配置读取失败，请检查 MAGIC_CLOTH_CONFIG 和 {source}，{exc}") from exc
    if cfg is None:
        cfg = {}
    if not isinstance(cfg, dict):
        raise TypeError(f"魔法布配置 {source} 应为 YAML 键值表")
    cfg.update(host=HOST, port=int(env["MAGIC_CLOTH_PORT"]),
               base_url=env["MAGIC_CLOTH_URL"], weaver_url=env["WEAVER_API_URL"])
    if env["LOOM_ANDROID"] == "1":
        bindings = {s["slot_id"]: {"backend": "mock"} for s in slots}
        bindings[env["ANDROID_BRIDGE_SLOT"]] = {
            "backend": "adb", "serial": env["ANDROID_ADB_SERIAL"], "package": android_bridge.PACKAGE,
        }
        cfg["slot_bindings"] = bindings
    return cfg


def arena_config(env, rack, target, *, include_weaver=False):
    # Arena resolves relative data paths against base_config, in the sibling repo.
    data = (target / "arena").resolve()
    cfg = {
        "base_config": str(ARENA / "config/arena.yaml"),
        "arena": {"host": env["LOOM_ARENA_HOST"], "port": int(env["LOOM_ARENA_PORT"]),
                  "db_path": str(data / "loom_arena.sqlite3"), "artifacts_dir": str(data / "artifacts")},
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
    if include_weaver:
        cfg["weaver_url"] = env["WEAVER_API_URL"]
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
    matrix = mode in WORKSPACE and serve
    android = env["LOOM_ANDROID"] == "1"
    slots = []
    if android:
        if not matrix or env["MAGIC_CLOTH_ENABLED"] != "1":
            raise ValueError("-Android 需要默认工作台和魔法布，请用 dev / exam 并设 MAGIC_CLOTH_ENABLED=1")
        commands[android_bridge.NAME] = {"command": android_bridge.command(env)}
        services[SIMULATOR]["depends_on"] = {android_bridge.NAME: {"condition": "process_healthy"}}
    else:
        del services[android_bridge.NAME]
    if not matrix and mode != "arena":
        del services["loom-arena"]

    def add(name, cfg):
        path = target / (name + ".yaml")
        save(path, cfg)
        if name == SIMULATOR:
            args = [str(EXE[name].with_name("python.exe")), "-B", str(VIRTUAL_SERVER), str(path)]
        elif name == "magic-cloth":
            args = [str(EXE[name]), *CLOTH_SERVE, str(path.resolve())]
        else:
            args = [str(EXE[name]), "serve", "--config", str(path)]
        commands[name] = {"command": args}

    arena_rack = None
    if core:
        del services[SIMULATOR], services[RENDERER], services["loom-gateway"]["depends_on"]
    else:
        rack_src = SIM / "config" / ("presets/matrix_8.yaml" if mode in (*WORKSPACE, "arena") else "virtual_rack.yaml")
        rack = read(rack_src)
        arena_rack = rack
        slots = rack["slots"]
        if android:
            selected = env["ANDROID_BRIDGE_SLOT"]
            if selected not in {s["slot_id"] for s in slots}:
                raise ValueError(f"3D 舞台没有机位 {selected}，请检查 -AndroidSlot 或 ANDROID_BRIDGE_SLOT")
            for slot in slots:
                if slot["slot_id"] == selected:
                    slot.update(adapter_type="android_emulator", adapter_target=env["ANDROID_GRPC_URL"],
                                adb_serial=env["ANDROID_ADB_SERIAL"])
                else:
                    slot.update(adapter_type="web_mock")
                    slot.pop("adapter_target", None)
                    slot.pop("adb_serial", None)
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
            services[RENDERER]["entrypoint"].append("--matrix")
            if "hand" in rack.get("cameras", {}):
                rack["cameras"]["hand"]["resolution"] = [1920, 1080]
            if headless:
                cam_fps = int(env.get("LOOM_VIRTUAL_CAMERA_FPS") or "6")
                rack["cameras"]["sentry"]["fps"] = cam_fps
                rack["cameras"]["hand"]["fps"] = cam_fps
        add(SIMULATOR, rack)
        size = "480,320" if matrix else "800,600"
        flags = ["--headless=new", f"--window-size={size}"] if headless else []
        commands[RENDERER] = {"command": [
            str(CHROME), *flags, "--no-first-run", "--no-default-browser-check", "--no-proxy-server",
            "--disable-background-mode", "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows", "--disable-renderer-backgrounding",
            "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling",
            f"--user-data-dir={target / 'chrome-profile'}",
            env["LOOM_VIRTUAL_URL"] + "/"]}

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
    if serve and mode in (*WORKSPACE, "core"):
        weaver = read(WEAVER / "config" / ("weaver.yaml" if core else "presets/virtual.yaml"))
        if not core:
            base_path = WEAVER / "config/weaver.yaml"
            if base_path.is_file():
                base_weaver = read(base_path)
                if isinstance(base_weaver, dict):
                    base_llm = base_weaver.get("llm")
                    cur_llm = weaver.get("llm")
                    if (
                        isinstance(base_llm, dict)
                        and base_llm.get("providers")
                        and not (isinstance(cur_llm, dict) and cur_llm.get("providers"))
                    ):
                        weaver["llm"] = base_llm
                    base_brain = base_weaver.get("brain")
                    if isinstance(base_brain, dict) and base_brain and "brain" not in weaver:
                        weaver["brain"] = base_brain
        weaver.update(gateway_url=env["LOOM_GATEWAY_URL"], artifacts=str((target / "artifacts").resolve()))
        if matrix and headless:
            # 等待新帧的时限与图像本身的有效期分开控制。
            weaver.update(frame_timeout_s=25, max_age_ms=2000, poll_ms=75)
        weaver.setdefault("api", {})["port"] = port("WEAVER_API")
        weaver.setdefault("scheduler", {})["autostart"] = env["WEAVER_AUTOSTART"] == "1"
        db = target / ("hardware.db" if core else "artifacts/weaver.db")
        weaver.setdefault("storage", {})["path"] = str(db.resolve())
        if mode == "exam" and "loom-arena" in services:
            weaver["arena_url"] = env["LOOM_ARENA_URL"]

        def llm_env(key, default=""):
            return (env.get(key) or os.environ.get(key) or default).strip()

        llm_base = llm_env("WEAVER_LLM_BASE_URL")
        llm_model = llm_env("WEAVER_LLM_MODEL")
        if llm_base and llm_model:
            llm_protocol = llm_env("WEAVER_LLM_PROTOCOL", "openai_compatible")
            key_env_raw = llm_env("WEAVER_LLM_API_KEY_ENV", "WEAVER_LLM_API_KEY")
            if key_env_raw and key_env_raw.lower() != "none":
                if not ENV_NAME_RE.fullmatch(key_env_raw):
                    raise ValueError(
                        "WEAVER_LLM_API_KEY_ENV 应填写环境变量名（如 WEAVER_LLM_API_KEY），不能填写密钥本身"
                    )
                api_key_env = key_env_raw
            else:
                api_key_env = None
            vision_flag = llm_env("WEAVER_LLM_VISION", "0").lower() in ("1", "true")
            tools_flag = llm_env("WEAVER_LLM_TOOLS", "1").lower() in ("1", "true")
            # 仅写入非敏感的端点与环境变量名引用，绝不把原始密钥落盘。
            weaver["llm"] = {
                "providers": {
                    "default": {
                        "protocol": llm_protocol,
                        "base_url": llm_base.rstrip("/"),
                        "api_key_env": api_key_env,
                    }
                },
                "models": {
                    "default": {
                        "provider": "default",
                        "model": llm_model,
                        "capabilities": {
                            "vision": vision_flag,
                            "tools": tools_flag,
                            "structured_output": "json_object",
                        },
                    }
                },
                "routing": {
                    "router": ["default"],
                    "planner": ["default"],
                    "vision": ["default"] if vision_flag else [],
                },
            }
        add("weaver", weaver)
    else:
        del services["weaver"]
    if "loom-arena" in services:
        add("loom-arena", arena_config(env, arena_rack, target, include_weaver="weaver" in services))
    if "weaver" in services and env["MAGIC_CLOTH_ENABLED"] == "1":
        add("magic-cloth", cloth_config(env, slots))
        # service.catalog locates catalog.yaml and app/src/cloths from its own __file__.
        # Only the child changes directory. The wrapper still handles .runtime/*.stop here.
        commands["magic-cloth"]["cwd"] = str(MAGIC_CLOTH)
    else:
        del services["magic-cloth"]
    for service in services.values():
        service["working_dir"] = str(ROOT)
        service["entrypoint"][0] = sys.executable
        service["entrypoint"][2] = str(ROOT / "scripts/service.py")
    save(target / "stack.yaml", graph)
    (target / "commands.json").write_text(json.dumps(commands), "utf8")
    return list(services)
