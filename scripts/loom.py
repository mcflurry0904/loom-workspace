import json
import msvcrt
import os
import subprocess as sp
import sys
import time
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
from probe import snapshot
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
URL_PATHS = {
    SIMULATOR: "/",
    "loom-gateway": "/health",
    "weaver": "/",
    "loom-arena": "/cloth/",
}


def say(message, color=32):
    print(f"\033[{color}m{message}\033[0m", flush=True)


def listeners(env, keys=None):
    ports = {int(v) for k, v in env.items() if k.endswith("_PORT") and v.isdecimal() and
             (keys is None or k[:-5] in keys)}
    return {(c.laddr.port, c.pid) for c in psutil.net_connections("tcp")
            if c.status == "LISTEN" and c.laddr.port in ports}


def report(busy):
    for port, pid in sorted(busy):
        try:
            name = psutil.Process(pid).name()
        except psutil.Error:
            name = "unknown"
        say(f"{port}  {name}  PID {pid}", 33)


def validate_service(name, path):
    path = Path(path)
    child_env = os.environ.copy()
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


def validate_arena(path):
    validate_service("loom-arena", path)


def doctor(env, mode):
    version = sp.check_output([PC, "version"], stderr=sp.STDOUT).decode(errors="replace")
    say(next(line for line in version.splitlines() if "Version:" in line))
    arena = mode == "arena"
    names = ["loom-gateway", "loom-arena" if arena else "weaver"]
    paths = [sys.executable, CONDA / "python.exe", REPOS / "loom-motion", REPOS / "loom-gateway",
             *(EXE[name] for name in names)]
    if mode != "core":
        names.append(SIMULATOR)
        rack_file = SIM / "config" / ("presets/matrix_8.yaml" if mode in ("dev", "arena") else "virtual_rack.yaml")
        paths.extend([SIM, EXE[SIMULATOR], rack_file, SIM / "config/device_profiles.yaml"])
        paths.extend([CHROME, VIRTUAL_SERVER, SIM / "frontend/dist/index.html"])
    if arena:
        paths.extend([ARENA / "config/arena.yaml", ARENA / "config/probes/naive_round_robin.yaml"])
    else:
        paths.extend([REPOS / "weaver", REPOS / "loom-eval/.venv/Scripts/loom-eval.exe"])
    paths.extend(p.with_name("python.exe") for p in paths.copy() if isinstance(p, Path) and ".venv" in p.parts)
    missing = False
    for path in paths:
        ok = Path(path).exists()
        say(f"{'OK' if ok else '缺失'}  {path}", 32 if ok else 31)
        missing |= not ok
    if not missing:
        for path in paths:
            if Path(path).name == "python.exe":
                sp.run([path, "-B", "--version"], check=True, capture_output=True, timeout=10)
        serve = False
        if not arena:
            serve = has_serve()
            say("Weaver serve OK" if serve else "未找到 serve，使用 infra", 36)
        effective = "infra" if mode == "dev" and not serve else mode
        with TemporaryDirectory(dir=RUN) as tmp:
            tmp_dir = Path(tmp)
            for svc in render(env, effective, serve, run_dir=tmp_dir):
                path = tmp_dir / f"{svc}.yaml"
                if svc == SIMULATOR:
                    manifest = Path(read(path)["cog_twin_dir"]) / "manifest.json"
                    if not manifest.is_file():
                        raise RuntimeError(f"缺失 {manifest}")
                    say(f"OK  {manifest}")
                validate_service(svc, path)
                say(f"OK  {svc} validate-config")
            sp.run([PC, "-f", tmp_dir / "stack.yaml", "--disable-dotenv", "--dry-run",
                    "--log-file", tmp_dir / "validate.log"],
                   check=True, timeout=15)
    checked = keys(names) if arena or mode == "core" else [
        k[:-5] for k in env if k.endswith("_PORT") and k != "LOOM_ARENA_PORT"
    ]
    busy = listeners(env, checked)
    report(busy)
    if busy or missing:
        raise RuntimeError("请先解决以上缺失或端口冲突")
    say("空闲  " + " ".join(env[key + "_PORT"] for key in checked))


def identity(proc):
    return [proc.pid, proc.create_time()]


def matched(record, marker):
    try:
        proc = psutil.Process(record[0])
        if identity(proc) == record and marker in proc.cmdline():
            return proc
    except psutil.Error:
        pass


def service_name(name):
    return SIMULATOR if name == LEGACY_SIMULATOR else name


def current():
    if STATE.exists():
        state = json.loads(STATE.read_text("utf8"))
        if matched(state["pc"], str(RUN / "stack.yaml")) or matched(state["owner"], str(Path(__file__).resolve())):
            state["names"] = [service_name(name) for name in state["names"] if service_name(name) in KEYS]
            return state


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
        return "OK non-placeholder " + ", ".join(snapshot(port, cam) for cam in ("sentry", "hand"))
    return "OK"


def check(state, display=False):
    env = state["env"]
    rows = processes(env)
    if not display:
        # During startup poll the scheduler first. Don't continually download
        # both cameras while a downstream service is still waiting to start.
        for name in state["names"]:
            row = rows.get(name, {})
            if not row.get("is_running") and row.get("exit_code", 0) > 0:
                raise RuntimeError(f"{name} 已退出，退出码 {row['exit_code']}，请查看 .runtime/stack.log")
            if row.get("is_ready") != "Ready":
                return False
    ok = True
    if display:
        say(f"{'SERVICE':19} {'PORT':6} {'URL':30} {'PID':7} {'PROBE':10} HTTP", 36)
    for name in state["names"]:
        row = rows.get(name, {})
        running = row.get("is_running")
        ready = running and row.get("is_ready") == "Ready"
        ok &= bool(ready)
        if display or ready:
            try:
                result = health(name, env)
            except PROBE_ERRORS as exc:
                result = str(exc)
                ok = False
                ready = False
            if display:
                key = KEYS[name]
                url = service_url(name, env)
                say(f"{name:19} {env[key+'_PORT']:6} {url:30} "
                    f"{row.get('pid') if running else 'DOWN'!s:7} {row.get('is_ready','-'):10} {result}",
                    32 if ready else 31)
    return ok


def show_web(state):
    if "loom-arena" in state["names"]:
        title, app = "Arena 录制页", "loom-arena"
    elif "weaver" in state["names"]:
        title, app = "Weaver 控制台", "weaver"
    else:
        return
    url = service_url(app, state["env"])
    say(f"{title}  {url}", 36)
    if "--web" in sys.argv:
        try:
            os.startfile(url)
        except OSError:
            say("浏览器打开失败，请手动访问上面的网址", 33)


def keys(names):
    return [KEYS[n] for n in names] + ["LOOM_COMPOSE"] + (["LOOM_GRBL"] if SIMULATOR in names else [])


def probe(state, options):
    if not state or "loom-arena" not in state["names"] or "weaver" in state["names"]:
        raise RuntimeError("需要独立的 arena 模式。请先执行 .\\loom.ps1 up -Mode arena -Detached")
    if not check(state):
        raise RuntimeError("Arena 服务未就绪，请检查 status")
    args = [EXE["loom-arena"], "probe", "--config", RUN / "loom-arena.yaml", *options]
    sys.exit(sp.run(args, cwd=ARENA, check=False).returncode)


def stop(state):
    env = state["env"]
    pc = matched(state["pc"], str(RUN / "stack.yaml"))
    owner = matched(state["owner"], str(Path(__file__).resolve()))
    if pc:
        # /project/stop waits for ordered shutdown, which takes longer than a health check.
        deadline = time.monotonic() + 38
        if (int(env["LOOM_COMPOSE_PORT"]), pc.pid) in listeners(env):
            try:
                request(env["LOOM_COMPOSE_URL"] + "/project/stop", "POST", timeout=32)
            except PROBE_ERRORS as exc:
                say(f"停止请求失败，等待编排进程退出。{exc}", 33)
        try:
            pc.wait(max(0, deadline - time.monotonic()))
        except psutil.TimeoutExpired:
            if pc.is_running():
                pc.kill()
    if owner and owner.pid != os.getpid():
        try:
            owner.wait(5)
        except psutil.TimeoutExpired:
            owner.kill()
    deadline = time.monotonic() + 6
    while busy := listeners(env, keys(state["names"])):
        if time.monotonic() > deadline:
            report(busy)
            raise RuntimeError("仍有监听端口，已保留，请检查 clean-ports")
        time.sleep(.15)
    say("已停止，编排端口均已释放")


def clean(env):
    if current():
        raise RuntimeError("编排仍在运行，请先 down")
    for port, pid in listeners(env):
        try:
            proc = psutil.Process(pid)
            args = proc.cmdline()
            for name, exe in EXE.items():
                allowed = {int(env[KEYS[name] + "_PORT"])}
                configs = {str(RUN / (name + ".yaml"))}
                if name == SIMULATOR:
                    allowed.add(int(env["LOOM_GRBL_PORT"]))
                    configs.add(str(RUN / f"{LEGACY_SIMULATOR}.yaml"))
                service_cmd = str(exe) in args and args[-3:-1] == ["serve", "--config"]
                if name == SIMULATOR and args[-3:-1] == ["-B", str(VIRTUAL_SERVER)]:
                    service_cmd = True
                if (port in allowed and service_cmd
                        and args[-1] in configs
                        and proc.name().lower() in (exe.name.lower(), "python.exe")):
                    say(f"清理 {name} PID {pid}", 33)
                    proc.kill()
                    proc.wait(5)
                    break
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            pass
    busy = listeners(env)
    report(busy)
    if busy:
        raise RuntimeError("未确认归属的进程已保留")
    say("未发现残留监听")


def supervise(background):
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
    try:
        sys.exit(child.wait())
    except KeyboardInterrupt:
        stop(state)


def up(env, mode):
    lock = (RUN / "lock").open("a+b")
    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
    if current():
        raise RuntimeError("已启动，请查看 status 或执行 down")
    serve = mode in ("dev", "core") and has_serve()
    if mode in ("dev", "core") and not serve:
        say("当前 CLI 无 weaver serve，跳过 Weaver", 33)
        if mode == "dev":
            mode = "infra"
    if "--ui" in sys.argv:
        env["LOOM_VIRTUAL_BROWSER"] = "headed"
    if mode == "arena" and not EXE["loom-arena"].is_file():
        raise RuntimeError("未安装 Arena，请在 loom-arena 目录执行 .\\.venv\\Scripts\\python.exe -m pip install -e .")
    if mode == "core" and not env.get("LOOM_SERIAL_DEVICE"):
        raise ValueError("真机模式请在 .env 填写 LOOM_SERIAL_DEVICE，例如 COM3")
    if "--web" in sys.argv and mode == "infra":
        raise ValueError("infra 模式不启动 Weaver，请使用 dev 模式打开控制台")
    names = render(env, mode, serve)
    if mode == "arena":
        validate_arena(RUN / "loom-arena.yaml")
    busy = listeners(env, keys(names))
    if busy:
        report(busy)
        raise RuntimeError("端口冲突，请调整 .env 或检查 clean-ports")
    say(f"{mode}  {' + '.join(names)}", 36)
    (RUN / "launch.json").write_text(json.dumps([env, names]), "utf8")
    if "--detached" not in sys.argv:
        supervise(False)
    startup = sp.STARTUPINFO()
    startup.dwFlags |= sp.STARTF_USESHOWWINDOW
    startup.wShowWindow = sp.SW_HIDE
    with (RUN / "stack.log").open("wb") as log:
        supervisor = sp.Popen([sys.executable, "-B", "-X", "utf8", str(Path(__file__).resolve()), "_host"],
                              creationflags=sp.CREATE_NEW_CONSOLE, startupinfo=startup,
                              stdin=sp.DEVNULL, stdout=log, stderr=log)
    # Allow the full first-frame probe window plus gateway and Weaver startup.
    deadline = time.monotonic() + 240
    reason = "等待探针"
    try:
        while supervisor.poll() is None and time.monotonic() < deadline:
            state = current()
            try:
                if state and check(state) and check(state, True):
                    show_web(state)
                    return
            except PROBE_ERRORS as exc:
                reason = str(exc)
            time.sleep(.4)
        raise RuntimeError(f"启动失败 ({reason})，请查看 .runtime/stack.log 和 pc.log")
    except BaseException:
        state = current()
        if state and state["owner"][0] == supervisor.pid:
            stop(state)
        elif supervisor.poll() is None:
            supervisor.kill()
        raise


def main(action):
    RUN.mkdir(exist_ok=True)
    os.environ.update(PYTHONDONTWRITEBYTECODE="1", PYTHONUTF8="1", PYTHONUNBUFFERED="1",
                      RUNEWIDTH_EASTASIAN="0",
                      PROC_COMP_CONFIG=str(RUN), PC_LOG_FILE=str(RUN / "pc.log"), TMP=str(RUN), TEMP=str(RUN),
                      NO_PROXY="127.0.0.1,localhost")
    mode = next((x for x in sys.argv[2:] if x in ("infra", "core", "dev", "arena")), "dev")
    if action == "_host":
        supervise(True)
    elif action == "doctor":
        doctor(settings(), mode)
    elif action == "up":
        up(settings(), mode)
    elif action == "probe":
        probe(current(), sys.argv[2:])
    elif action == "clean-ports":
        clean(settings())
    elif state := current():
        if action == "down":
            stop(state)
        else:
            ok = check(state, True)
            if "--web" in sys.argv:
                show_web(state)
            if not ok:
                raise RuntimeError("部分服务未就绪")
    else:
        say("编排未运行", 33)
        busy = listeners(settings())
        report(busy)
        if action == "status" or busy:
            sys.exit(1)


if __name__ == "__main__":
    try:
        main(sys.argv[1])
    except (*PROBE_ERRORS, RuntimeError, psutil.Error, sp.SubprocessError) as exc:
        say(f"错误  {exc}", 31)
        sys.exit(1)
