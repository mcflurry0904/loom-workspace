import argparse
import json
import msvcrt
import os
import socket
import subprocess as sp
import sys
import time
from collections import deque
from contextlib import contextmanager
from ipaddress import IPv4Address
from itertools import pairwise
from pathlib import Path
from tempfile import TemporaryDirectory

import psutil
from config import (
    ARENA,
    CHROME,
    CONDA,
    EXE,
    KEYS,
    PC,
    REPOS,
    SIM,
    VIRTUAL_SERVER,
    has_serve,
    read,
    render,
    settings,
)
from probe import CAMERAS, snapshot
from service import (
    HOST,
    LEGACY_SIMULATOR,
    PROBE_ERRORS,
    RUN,
    SIMULATOR,
    isolate,
    request,
)

STATE = RUN / "session.json"
MANAGED = (*KEYS.values(), "LOOM_GRBL", "LOOM_COMPOSE")
URL_PATHS = {
    SIMULATOR: "/",
    "loom-gateway": "/health",
    "weaver": "/",
    "loom-arena": "/",
}
MODES = ("dev", "infra", "core", "arena", "exam")
ARENA_MODE = ".\\loom.ps1 up -Mode arena -Web"
EXAM_TIP = "给 Weaver 体检  考场里点「给机器考试」→「旁路录制」。考场只看不碰，网关归 Weaver 用"
PROBE_TIP = "跑内置压测  考场里点「给机器考试」→「虚拟机柜探针」，或执行 .\\loom.ps1 probe"


def say(message, color=32):
    print(f"\033[{color}m{message}\033[0m", flush=True)


def listeners(env, keys=MANAGED):
    ports = {int(env[k + "_PORT"]) for k in keys if k + "_PORT" in env}
    return {(c.laddr.port, c.pid) for c in psutil.net_connections("tcp")
            if c.status == "LISTEN" and c.laddr.port in ports}


def report(busy):
    hint = None
    for port, pid in sorted(busy):
        name = "unknown"
        try:
            proc = psutil.Process(pid)
            name = proc.name()
            args = [str(arg).lower() for arg in proc.cmdline()]
            # 双击「打开考场.cmd」开的独立考场不带 --config/-c，且会直连 8760 网关。
            has_cfg = any(arg in ("--config", "-c") or arg.startswith(("--config=", "-c=")) for arg in args)
            if any(arg.endswith(("loom-arena.exe", "loom-arena")) for arg in args) and not has_cfg:
                hint = port
        except psutil.Error:
            pass
        say(f"{port}  {name}  PID {pid}", 33)
    if hint:
        say(f"{hint} 被单独打开的考场占着（它会直连网关，容易跟 Weaver 抢控制权）。"
            "关掉那个考场窗口后用 .\\loom.ps1 up -Mode exam -Web，考场会跟着工作区一起安全开关", 33)


def validate_service(name, path):
    path = Path(path)
    child_env = os.environ.copy()
    child_env["PYTHONDONTWRITEBYTECODE"] = "1"
    if name == "loom-gateway":
        prefix = EXE[name].parents[1]
        child_env["PATH"] = f"{prefix};{prefix}/Library/bin;{prefix}/Scripts;" + child_env["PATH"]
    result = sp.run(
        [EXE[name], "validate-config", "--config", path],
        check=False,
        timeout=30,
        cwd=path.parent,
        env=child_env,
        capture_output=True,
        text=True,
        encoding="utf8",
        errors="replace",
    )
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"{name} 配置校验失败: {detail}")


def required_files(mode):
    names = ["loom-gateway"]
    paths = [Path(PC), Path(sys.executable), CONDA / "python.exe"]
    if mode != "core":
        names.append(SIMULATOR)
        paths.extend([CHROME, VIRTUAL_SERVER])
    if mode in ("dev", "core", "exam"):
        names.append("weaver")
    if mode in ("arena", "exam"):
        names.append("loom-arena")
    for name in names:
        paths.append(EXE[name])
        if name != "loom-gateway":
            paths.append(EXE[name].with_name("python.exe"))
    return paths


def select_services(env, mode):
    if mode == "core" and not env.get("LOOM_SERIAL_DEVICE"):
        raise ValueError("真机模式请在 .env 填写 LOOM_SERIAL_DEVICE，例如 COM3")
    serve = mode in ("dev", "core", "exam") and has_serve()
    if mode == "exam" and not serve:
        raise RuntimeError(f"当前 Weaver 没有 serve 命令，没法边干活边考试。只想开考场请用 {ARENA_MODE}")
    if mode in ("dev", "core") and not serve:
        say("当前 CLI 无 weaver serve，跳过 Weaver", 33)
        if mode == "dev":
            mode = "infra"
    return mode, serve


def check_manifest(directory):
    manifest = Path(read(directory / f"{SIMULATOR}.yaml")["cog_twin_dir"]) / "manifest.json"
    if not manifest.is_file():
        raise RuntimeError(f"缺少 {manifest}，请先运行 .\\loom.ps1 doctor")
    return manifest


def doctor(env, mode):
    paths = required_files(mode)
    paths.append(REPOS / "loom-gateway")
    if mode != "core":
        rack_file = SIM / "config" / ("virtual_rack.yaml" if mode == "infra" else "presets/matrix_8.yaml")
        paths.extend([rack_file, SIM / "config/device_profiles.yaml", SIM / "frontend/dist/index.html"])
    if mode in ("arena", "exam"):
        paths.extend([ARENA / "config/arena.yaml", ARENA / "config/probes/naive_round_robin.yaml"])
    optional = REPOS / "loom-eval/.venv/Scripts/loom-eval.exe"
    if not optional.is_file():
        say(f"可选工具未安装  {optional}，不影响启动", 33)
    missing = False
    for path in paths:
        ok = path.exists()
        say(f"{'OK' if ok else '缺失'}  {path}", 32 if ok else 31)
        missing |= not ok
    if missing:
        raise RuntimeError("请先补齐以上缺失项")
    version = sp.check_output([PC, "version"], stderr=sp.STDOUT).decode(errors="replace")
    say(next((line for line in version.splitlines() if "Version:" in line), version.strip()))
    for path in paths:
        if path.name == "python.exe":
            sp.run([path, "-B", "--version"], check=True, capture_output=True, timeout=10)
    mode, serve = select_services(env, mode)
    with TemporaryDirectory(dir=RUN) as tmp:
        tmp_dir = Path(tmp)
        names = render(env, mode, serve, run_dir=tmp_dir)
        for svc in names:
            if svc == SIMULATOR:
                say(f"OK  {check_manifest(tmp_dir)}")
            validate_service(svc, tmp_dir / f"{svc}.yaml")
            say(f"OK  {svc} validate-config")
        sp.run([PC, "-f", tmp_dir / "stack.yaml", "--disable-dotenv", "--dry-run",
                "--log-file", tmp_dir / "validate.log"], check=True, timeout=15)
    checked = keys(names)
    busy = listeners(env, checked)
    report(busy)
    if busy:
        raise RuntimeError("请先解决以上端口冲突")
    say("空闲  " + " ".join(env[key + "_PORT"] for key in checked))


def identity(proc):
    return [proc.pid, proc.create_time()]


def norm_path(value):
    return os.path.normcase(os.path.abspath(value)) if value else ""


def matched(record, marker):
    target = norm_path(marker)
    try:
        proc = psutil.Process(record[0])
        if identity(proc) == record and any(norm_path(arg) == target for arg in proc.cmdline()):
            return proc
    except psutil.Error:
        pass


def service_name(name):
    return SIMULATOR if name == LEGACY_SIMULATOR else name


def current():
    try:
        state = json.loads(STATE.read_text("utf8"))
        if not isinstance(state, dict):
            raise TypeError("session root must be an object")
        if not isinstance(state["env"], dict) or not isinstance(state["names"], list):
            raise TypeError("invalid session fields")
        if (matched(state["pc"], RUN / "stack.yaml")
                or matched(state["owner"], Path(__file__).resolve())):
            state["names"] = [
                service_name(name) for name in state["names"]
                if isinstance(name, str) and service_name(name) in KEYS
            ]
            return state
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, KeyError, TypeError, IndexError):
        say("忽略损坏的会话文件 .runtime/session.json，按未运行处理", 33)
        return None


def processes(env):
    data = request(env["LOOM_COMPOSE_URL"] + "/processes")
    return {service_name(row["name"]): row for row in data["data"]}


def service_url(name, env):
    return env[KEYS[name] + "_URL"] + URL_PATHS[name]


def health(name, env):
    url = env[KEYS[name] + "_URL"]
    info = request(url + "/health")
    if not (info.get("healthy") if name == "weaver" else info.get("status") == "ok"):
        raise ValueError(str(info))
    if name == SIMULATOR:
        if info["grbl_port"] != int(env["LOOM_GRBL_PORT"]):
            raise ValueError("GRBL port mismatch")
        port = int(env["LOOM_VIRTUAL_PORT"])
        return "OK " + ", ".join(snapshot(port, cam) for cam in CAMERAS)
    return "OK"


def check(state, display=False, *, show_ready=False):
    env = state["env"]
    rows = processes(env)
    services = [(name, rows.get(name, {})) for name in state["names"]]
    if not display:
        # Wait for all scheduler probes before downloading camera frames.
        for name, row in services:
            if not row.get("is_running") and row.get("exit_code", 0) != 0:
                raise RuntimeError(f"{name} 已退出，退出码 {row['exit_code']}，请查看 .runtime/stack.log")
        if any(not row.get("is_running") or row.get("is_ready") != "Ready" for _, row in services):
            return False
    ok = True
    results = []
    for name, row in services:
        running = row.get("is_running")
        ready = running and row.get("is_ready") == "Ready"
        try:
            result = health(name, env)
        except PROBE_ERRORS as exc:
            result, ready = str(exc), False
        ok &= bool(ready)
        results.append((name, row, ready, result))
    if display or (show_ready and ok):
        say(f"{'SERVICE':19} {'PORT':6} {'URL':30} {'PID':7} {'PROBE':10} HTTP", 36)
        for name, row, ready, result in results:
            port = env[KEYS[name] + "_PORT"]
            pid = row.get("pid") if row.get("is_running") else "DOWN"
            say(f"{name:19} {port:6} {service_url(name, env):30} "
                f"{pid!s:7} {row.get('is_ready','-'):10} {result}", 32 if ready else 31)
    return ok


def lan_ipv4():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            # UDP connect selects a route locally without sending a packet.
            sock.connect(("10.255.255.255", 1))
            address = IPv4Address(sock.getsockname()[0])
            if not (address.is_loopback or address.is_unspecified or address.is_link_local):
                return str(address)
    except OSError:
        pass


def show_web(state, web=False):
    names, env = state["names"], state["env"]
    # 考场放最后打开，浏览器停在考场首页。
    pages = [(title, app) for title, app in (("Weaver 控制台", "weaver"), ("考场控制台", "loom-arena"))
             if app in names]
    for title, app in pages:
        say(f"{title}  {service_url(app, env)}", 36)
    if "loom-arena" in names:
        say(EXAM_TIP if "weaver" in names else PROBE_TIP, 36)
        if env.get("LOOM_ARENA_HOST") != "0.0.0.0":
            say("想用手机录真人标准卷  在 .env 里设 LOOM_ARENA_HOST=0.0.0.0，down 后重新 up", 33)
        elif address := lan_ipv4():
            say(f"手机局域网访问  http://{address}:{env['LOOM_ARENA_PORT']}/cloth/"
                "  （考场「录真人标准卷」里也能直接扫码）", 36)
        else:
            say("没找到局域网地址，请确认电脑连着 Wi-Fi 或网线", 33)
    if web:
        for _, app in pages:
            try:
                os.startfile(service_url(app, env))
            except OSError:
                say("浏览器打开失败，请手动访问上面的网址", 33)
                break


def keys(names):
    return [KEYS[n] for n in names] + ["LOOM_COMPOSE"] + (["LOOM_GRBL"] if SIMULATOR in names else [])


def probe(state, options):
    names = state["names"] if state else []
    if "weaver" in names:
        # 两个调度器同时往 :8760 发动作会互相打断（网关回 409），这里直接拦下。
        raise RuntimeError("Weaver 正在用网关干活，内置压测会跟它抢控制权。"
                           "给 Weaver 体检请在考场网页点「给机器考试」→「旁路录制」；"
                           f"非要跑内置压测，先 .\\loom.ps1 down 再 {ARENA_MODE}")
    if "loom-arena" not in names:
        raise RuntimeError(f"考场还没开。请先执行 {ARENA_MODE}")
    if not check(state):
        raise RuntimeError("考场还没准备好，请先看 .\\loom.ps1 status")
    args = [EXE["loom-arena"], "probe", "--config", RUN / "loom-arena.yaml", *options]
    sys.exit(sp.run(args, cwd=ARENA, check=False).returncode)


def clear_session(state):
    # A concurrent up may already have published a different session.
    try:
        saved = json.loads(STATE.read_text("utf8"))
        if saved["owner"] == state["owner"] and saved["pc"] == state["pc"]:
            STATE.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    except (json.JSONDecodeError, KeyError, TypeError):
        STATE.unlink(missing_ok=True)


def stop(state):
    env = state["env"]
    pc = matched(state["pc"], str(RUN / "stack.yaml"))
    owner = matched(state["owner"], str(Path(__file__).resolve()))
    if pc:
        # /project/stop waits for ordered shutdown, which takes longer than a health check.
        deadline = time.monotonic() + 38
        if (int(env["LOOM_COMPOSE_PORT"]), pc.pid) in listeners(env, ["LOOM_COMPOSE"]):
            try:
                request(env["LOOM_COMPOSE_URL"] + "/project/stop", "POST", timeout=32)
            except PROBE_ERRORS as exc:
                say(f"停止请求失败，等待编排进程退出。{exc}", 33)
        try:
            pc.wait(max(0, deadline - time.monotonic()))
        except psutil.TimeoutExpired:
            if pc.is_running():
                pc.kill()
                pc.wait(5)
    if owner and owner.pid != os.getpid():
        try:
            owner.wait(5)
        except psutil.TimeoutExpired:
            owner.kill()
            owner.wait(5)
    deadline = time.monotonic() + 6
    while busy := listeners(env, keys(state["names"])):
        if time.monotonic() > deadline:
            report(busy)
            raise RuntimeError("仍有监听端口，已保留，请检查 clean-ports")
        time.sleep(.15)
    clear_session(state)
    say("已停止，编排端口均已释放")


def clean(env):
    state = current()
    # Never infer that a live owner is gone just because its command line
    # is relative or inaccessible. Only a dead owner leaves an orphan.
    if state and psutil.pid_exists(state["owner"][0]):
        raise RuntimeError("编排仍在运行，请先 down")
    stack_file = norm_path(RUN / "stack.yaml")
    virtual_server = norm_path(VIRTUAL_SERVER)
    # An orphan can survive before its HTTP port opens or after it closes.
    for proc in psutil.process_iter(["name"]):
        try:
            if (proc.info["name"] or "").lower() != "process-compose.exe":
                continue
            args = proc.cmdline()
            if args[1:2] != ["up"] or "--dry-run" in args:
                continue
            stack_files = [norm_path(value) for flag, value in pairwise(args) if flag in ("-f", "--config")]
            if stack_files == [stack_file]:
                say(f"清理 process-compose PID {proc.pid}", 33)
                proc.kill()
                proc.wait(5)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    for port, pid in listeners(env, MANAGED):
        try:
            proc = psutil.Process(pid)
            args = proc.cmdline()
            if len(args) < 3:
                continue
            norm_args = [norm_path(arg) for arg in args]
            for name, exe in EXE.items():
                allowed = {int(env[KEYS[name] + "_PORT"])}
                configs = {norm_path(RUN / (name + ".yaml"))}
                if name == SIMULATOR:
                    allowed.add(int(env["LOOM_GRBL_PORT"]))
                    configs.add(norm_path(RUN / f"{LEGACY_SIMULATOR}.yaml"))
                service_cmd = norm_path(exe) in norm_args and args[-3:-1] == ["serve", "--config"]
                if name == SIMULATOR and args[-3] == "-B" and norm_args[-2] == virtual_server:
                    service_cmd = True
                if (port in allowed and service_cmd
                        and norm_args[-1] in configs
                        and proc.name().lower() in (exe.name.lower(), "python.exe")):
                    say(f"清理 {name} PID {pid}", 33)
                    proc.kill()
                    proc.wait(5)
                    break
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    busy = listeners(env, MANAGED)
    report(busy)
    if busy:
        raise RuntimeError("未确认归属的进程已保留")
    if state:
        clear_session(state)
    say("未发现残留监听")


def start_compose(background):
    isolate()
    env, names = json.loads((RUN / "launch.json").read_text("utf8"))
    os.environ.update(env)
    # The exec probe uses a simple executable name even when Python lives under a path with spaces.
    os.environ["PATH"] = str(Path(sys.executable).parent) + os.pathsep + os.environ["PATH"]
    args = [PC, "up", "-f", str(RUN / "stack.yaml"), "--disable-dotenv",
            "--address", HOST, "-p", env["LOOM_COMPOSE_PORT"], "--ordered-shutdown"]
    if background:
        args.append("-t=false")
    child = sp.Popen(args)
    state = {"env": env, "names": names, "pc": identity(psutil.Process(child.pid)),
             "owner": identity(psutil.Process())}
    temp = STATE.with_suffix(".tmp")
    temp.write_text(json.dumps(state), "utf8")
    temp.replace(STATE)
    return child, state


def supervise(child, state):
    try:
        result = child.wait()
    except KeyboardInterrupt:
        stop(state)
        return
    if not listeners(state["env"], keys(state["names"])):
        clear_session(state)
    sys.exit(result)


@contextmanager
def startup_lock():
    with (RUN / "lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            raise RuntimeError("已有另一个启动命令正在执行，请稍后再试") from None
        try:
            yield
        finally:
            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def prepare(env, mode, ui, web):
    if current():
        raise RuntimeError("已启动，换模式请先执行 .\\loom.ps1 down，查看状态用 .\\loom.ps1 status")
    missing = [str(path) for path in required_files(mode) if not path.is_file()]
    if missing:
        raise RuntimeError("缺少 " + "、".join(missing) + "，请先运行 .\\loom.ps1 doctor")
    mode, serve = select_services(env, mode)
    if ui:
        env["LOOM_VIRTUAL_BROWSER"] = "headed"
    if web and mode == "infra":
        raise ValueError("infra 模式只开 3D 和网关，没有网页控制台，请改用 dev / exam / arena")
    names = render(env, mode, serve)
    if SIMULATOR in names:
        check_manifest(RUN)
    if mode in ("arena", "exam"):
        validate_service("loom-arena", RUN / "loom-arena.yaml")
    busy = listeners(env, keys(names))
    if busy:
        report(busy)
        raise RuntimeError("端口冲突，请调整 .env 或检查 clean-ports")
    say(f"{mode}  {' + '.join(names)}", 36)
    (RUN / "launch.json").write_text(json.dumps([env, names]), "utf8")


def start_background():
    startup = sp.STARTUPINFO()
    startup.dwFlags |= sp.STARTF_USESHOWWINDOW
    startup.wShowWindow = sp.SW_HIDE
    with (RUN / "stack.log").open("wb") as log:
        return sp.Popen([sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()), "_host"],
                        creationflags=sp.CREATE_NEW_CONSOLE, startupinfo=startup,
                        stdin=sp.DEVNULL, stdout=log, stderr=log)


def ensure_running(supervisor):
    code = supervisor.poll()
    if code is not None:
        raise RuntimeError(f"后台启动失败，supervisor 提前退出，退出码 {code}")


def wait_session(supervisor):
    # Keep the lock until other up commands can see the new supervisor.
    deadline = time.monotonic() + 20
    while True:
        ensure_running(supervisor)
        state = current()
        if state and state["owner"][0] == supervisor.pid:
            return state
        if time.monotonic() >= deadline:
            raise RuntimeError("后台启动超时，未生成 .runtime/session.json")
        time.sleep(.05)


def wait_ready(supervisor, state):
    deadline = time.monotonic() + 240
    reason = "服务尚未就绪"
    while True:
        ensure_running(supervisor)
        try:
            if check(state, show_ready=True):
                ensure_running(supervisor)
                return
        except PROBE_ERRORS as exc:
            reason = str(exc)
        if time.monotonic() >= deadline:
            ensure_running(supervisor)
            raise RuntimeError(f"后台启动超时，{reason}")
        time.sleep(.4)


def log_tail():
    try:
        with (RUN / "stack.log").open(encoding="utf8", errors="replace") as log:
            say(".runtime/stack.log 最后 15 行", 33)
            for line in deque(log, maxlen=15):
                print(line.rstrip(), flush=True)
    except OSError as exc:
        say(f"无法读取 .runtime/stack.log，{exc}", 33)


def up(env, mode, *, ui=False, detached=False, web=False):
    supervisor = None
    try:
        with startup_lock():
            prepare(env, mode, ui, web)
            if detached:
                supervisor = start_background()
                state = wait_session(supervisor)
            else:
                child, state = start_compose(False)
        if not detached:
            return supervise(child, state)
        wait_ready(supervisor, state)
        show_web(state, web)
    except BaseException:
        if supervisor is not None:
            log_tail()
            state = current()
            if state and state["owner"][0] == supervisor.pid:
                stop(state)
            elif supervisor.poll() is None:
                supervisor.kill()
                supervisor.wait(5)
        raise


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="启动、检查或关闭 Loom 工作区", allow_abbrev=False)
    commands = parser.add_subparsers(dest="action", required=True,
                                     metavar="{doctor,up,status,down,clean-ports,probe}")
    doctor_cmd = commands.add_parser("doctor", help="检查依赖和端口")
    up_cmd = commands.add_parser("up", help="启动服务", allow_abbrev=False)
    for cmd in (doctor_cmd, up_cmd):
        cmd.add_argument("mode", nargs="?", choices=MODES, default="dev")
    up_cmd.add_argument("--ui", action="store_true", help="显示 3D 窗口")
    up_cmd.add_argument("--detached", action="store_true", help="后台运行")
    status = commands.add_parser("status", help="查看状态", allow_abbrev=False)
    for cmd in (up_cmd, status):
        cmd.add_argument("--web", action="store_true", help="打开网页")
    commands.add_parser("down", help="停止服务")
    commands.add_parser("clean-ports", help="清理本工作区残留进程")
    probe_cmd = commands.add_parser("probe", help="跑内置压测（只在 arena 模式，考场亲自操作虚拟手机）", allow_abbrev=False)
    probe_cmd.add_argument("--actions-per-slot", type=int)
    probe_cmd.add_argument("--strategy")
    probe_cmd.add_argument("--baseline")
    commands.add_parser("_host")
    args = parser.parse_args(argv)
    if args.action == "up":
        if args.mode == "core" and args.ui:
            up_cmd.error("真机模式没有 3D 窗口，请去掉 --ui")
        if args.mode == "infra" and args.web:
            up_cmd.error("infra 只开 3D 和网关，请去掉 --web")
    if args.action == "probe" and args.actions_per_slot is not None and args.actions_per_slot < 1:
        probe_cmd.error("--actions-per-slot 至少为 1")
    return args


def main(argv=None):
    args = parse_args(argv)
    RUN.mkdir(exist_ok=True)
    os.environ.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", PYTHONUNBUFFERED="1",
                      RUNEWIDTH_EASTASIAN="0",
                      PROC_COMP_CONFIG=str(RUN), PC_LOG_FILE=str(RUN / "pc.log"), TMP=str(RUN), TEMP=str(RUN),
                      NO_PROXY="127.0.0.1,localhost")
    if args.action == "_host":
        supervise(*start_compose(True))
    elif args.action == "doctor":
        doctor(settings(), args.mode)
    elif args.action == "up":
        up(settings(), args.mode, ui=args.ui, detached=args.detached or args.web, web=args.web)
    elif args.action == "probe":
        options = []
        if args.actions_per_slot is not None:
            options.extend(["--actions-per-slot", str(args.actions_per_slot)])
        if args.strategy:
            options.append(f"--strategy={args.strategy}")
        if args.baseline:
            options.append(f"--baseline={args.baseline}")
        probe(current(), options)
    elif args.action == "clean-ports":
        with startup_lock():
            clean(settings())
    elif args.action in ("status", "down"):
        state = current()
        if not state:
            say("编排未运行", 33)
            busy = listeners(settings())
            report(busy)
            if args.action == "status" or busy:
                sys.exit(1)
        elif args.action == "down":
            stop(state)
        elif args.action == "status":
            ok = check(state, display=True)
            if args.web:
                show_web(state, web=True)
            if not ok:
                raise RuntimeError("部分服务未就绪")


if __name__ == "__main__":
    try:
        main()
    except (*PROBE_ERRORS, RuntimeError, psutil.Error, sp.SubprocessError) as exc:
        say(f"错误  {exc}", 31)
        sys.exit(1)
