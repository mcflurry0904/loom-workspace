"""Own one Android AVD under the service wrapper's Windows Job."""

import hashlib
import json
import os
import re
import subprocess as sp
import sys
import threading
import time
from pathlib import Path

import psutil
import service

NAME = "android-emulator"
PACKAGE = "com.magiccloth.host"
APK_STAMP = "/data/local/tmp/magic_cloth_apk.sha256"
OWNER = service.RUN / f"{NAME}.json"


def validate(env):
    serial = env["ANDROID_ADB_SERIAL"]
    match = re.fullmatch(r"emulator-([0-9]{4})", serial)
    port = int(match[1]) if match else 0
    if not 5554 <= port <= 5682 or port % 2:
        raise ValueError("ANDROID_ADB_SERIAL 请填 emulator-5554 这样的序列号，端口须为 5554 到 5682 的偶数")
    if not env["ANDROID_AVD_NAME"].strip() or env["ANDROID_AVD_NAME"].startswith("-"):
        raise ValueError("请在 .env 填写 ANDROID_AVD_NAME，例如 magic_cloth_api35")
    if not env["ANDROID_GRPC_PORT"].isdigit() or not 1 <= int(env["ANDROID_GRPC_PORT"]) <= 65535:
        raise ValueError("ANDROID_GRPC_PORT 请填 1 到 65535 的端口号")
    return port


def command(env):
    return [str(Path(env["ANDROID_SDK_ROOT"]) / "emulator/emulator.exe"),
            "-avd", env["ANDROID_AVD_NAME"], "-port", str(validate(env)),
            "-grpc", env["ANDROID_GRPC_PORT"], "-grpc-use-token", "-no-window",
            "-no-audio", "-no-boot-anim", "-no-snapshot", "-gpu", "swiftshader"]


def _adb_path(env):
    return Path(env["ANDROID_SDK_ROOT"]) / "platform-tools/adb.exe"


def _tool(args, timeout):
    return sp.run(args, stdin=sp.DEVNULL, capture_output=True, text=True, encoding="utf8",
                  errors="replace", timeout=timeout, check=False, creationflags=sp.CREATE_NO_WINDOW)


def _adb(env, *args, timeout=3):
    return _tool([_adb_path(env), "-s", env["ANDROID_ADB_SERIAL"], *args], timeout)


def _listeners(env):
    console = validate(env)
    ports = {console, console + 1, int(env["ANDROID_GRPC_PORT"])}
    return {(c.laddr.port, c.pid) for c in psutil.net_connections("tcp")
            if c.status == "LISTEN" and c.laddr.port in ports}


def _check_free(env):
    if busy := _listeners(env):
        ports = ", ".join(str(p) for p in sorted({port for port, _ in busy}))
        raise RuntimeError(f"安卓端口 {ports} 已被占用。请先关闭外部模拟器或调整 .env，不会接管已有进程")
    avd = env["ANDROID_AVD_NAME"]
    for proc in psutil.process_iter(["name"]):
        if not (proc.info["name"] or "").lower().startswith(("qemu-system", "emulator.exe")):
            continue
        try:
            args = proc.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        if f"@{avd}" in args or ("-avd" in args and avd in args):
            raise RuntimeError(f"模拟器 {avd} 正在使用，请先手动关闭")


def preflight(env):
    for key in ("ADB_SERVER_SOCKET", "ANDROID_ADB_SERVER_ADDRESS", "ANDROID_ADB_SERVER_PORT"):
        if env.get(key) or os.environ.get(key):
            raise RuntimeError(f"安卓桥接只连接本机默认 ADB，请先取消 {key} 再启动")
    emulator = Path(command(env)[0])
    for tool in (emulator, _adb_path(env)):
        if not tool.is_file():
            raise RuntimeError(f"找不到 {tool}，请检查 .env 里的 ANDROID_SDK_ROOT 和 Android SDK 安装")
    result = _tool([emulator, "-list-avds"], 15)
    avd = env["ANDROID_AVD_NAME"]
    if result.returncode or avd not in result.stdout.splitlines():
        raise RuntimeError(f"找不到模拟器 {avd}，请在 Android Studio 创建设备或修改 ANDROID_AVD_NAME")
    _check_free(env)
    print(f"OK  {emulator}  {avd}  {_adb_path(env)}", flush=True)
    apk = Path(env["MAGIC_CLOTH_APK_PATH"])
    if apk.is_file():
        print(f"OK  {apk}", flush=True)
    else:
        print(f"找不到 {apk}。如果模拟器还没装魔法布，请在 .env 填好 MAGIC_CLOTH_APK_PATH", flush=True)


def start_adb(env):
    # Run before entering any Windows Job. The shared server may also serve real phones.
    adb = _adb_path(env)
    result = _tool([adb, "devices"], 20)  # adb starts its local server on demand.
    if result.returncode:
        raise RuntimeError(f"ADB 启动失败，请检查 {adb}。{result.stderr.strip()}")
    serial = env["ANDROID_ADB_SERIAL"]
    if any(line.split()[:1] == [serial] for line in result.stdout.splitlines()):
        raise RuntimeError(f"已有 ADB 设备 {serial}，请先关闭外部模拟器，不会接管该设备")


def _owner(env):
    try:
        pid, created = json.loads(OWNER.read_text("utf8"))
        proc = psutil.Process(pid)
        args = command(env)
        if (proc.create_time() == created and Path(proc.exe()) == Path(args[0])
                and proc.cmdline()[1:] == args[1:]):
            return proc
    except (OSError, psutil.Error, ValueError, TypeError):
        pass
    return None


def _owns_ports(env, proc):
    # QEMU, rather than the emulator.exe launcher, normally owns these sockets.
    listeners = _listeners(env)
    required = {validate(env), int(env["ANDROID_GRPC_PORT"])}
    if not required.issubset({port for port, _ in listeners}):
        return False
    children = {p.pid for p in proc.children(recursive=True)}
    return proc.is_running() and all(pid == proc.pid or pid in children for _, pid in listeners)


def _booted(env, proc):
    if not _owns_ports(env, proc):
        return False
    result = _adb(env, "shell", "getprop", "sys.boot_completed")
    return result.returncode == 0 and result.stdout.strip() == "1"


def _installed(env):
    result = _adb(env, "shell", "pm", "path", PACKAGE)
    if not result.returncode and result.stdout.startswith("package:"):
        return True
    if result.returncode in (0, 1) and not (result.stdout + result.stderr).strip():
        return False
    return None  # Offline transport or package manager still starting.


def ready(env):
    try:
        proc = _owner(env)
        return proc is not None and _booted(env, proc) and _installed(env) is True
    except (OSError, psutil.Error, sp.TimeoutExpired):
        return False


def _apk_sha256(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _installed_sha256(env):
    try:
        result = _adb(env, "shell", "cat", APK_STAMP, timeout=5)
    except sp.TimeoutExpired:
        return None
    if result.returncode == 0:
        return result.stdout.strip() or None
    return None


def _prepare_device(env, proc, stopping):
    deadline = time.monotonic() + 240
    while proc.is_running() and not stopping():
        if time.monotonic() > deadline:
            raise TimeoutError("安卓开机超时，请检查 AVD 和 ADB 设备状态")
        try:
            installed = _installed(env) if _booted(env, proc) else None
        except sp.TimeoutExpired:
            installed = None
        if installed is not None:
            break
        time.sleep(1)
    else:
        return
    apk = Path(env["MAGIC_CLOTH_APK_PATH"])
    needs_install = not installed
    apk_hash = None
    if apk.is_file():
        apk_hash = _apk_sha256(apk)
        if installed and _installed_sha256(env) != apk_hash:
            needs_install = True
    if needs_install:
        if not apk.is_file():
            raise RuntimeError(f"模拟器没有魔法布，找不到 {apk}，请检查 MAGIC_CLOTH_APK_PATH")
        if stopping():
            return
        if not _owns_ports(env, proc):
            raise RuntimeError("无法确认安卓端口仍属于本工作区，已取消安装魔法布")
        action = "正在更新魔法布" if installed else "正在安装魔法布"
        print(f"{action}  {apk}", flush=True)
        result = _adb(env, "install", "-r", "-d", str(apk), timeout=120)
        try:
            installed_ok = bool(_installed(env))
        except sp.TimeoutExpired:
            installed_ok = False
        if result.returncode or not installed_ok:
            raise RuntimeError(f"魔法布安装失败  {result.stdout} {result.stderr}")
        if apk_hash:
            try:
                stamp = _adb(env, "shell", f"printf '%s' {apk_hash} > {APK_STAMP}", timeout=5)
                if stamp.returncode:
                    detail = (stamp.stdout + stamp.stderr).strip()
                    print(f"警告: 写入魔法布校验标记失败 ({stamp.returncode}) {detail}", flush=True)
            except sp.TimeoutExpired:
                print("警告: 写入魔法布校验标记超时", flush=True)
    print(f"安卓已就绪  {env['ANDROID_ADB_SERIAL']}  {PACKAGE}", flush=True)


def _shutdown(env, proc):
    # Never send emu kill by serial alone, even if a previous session recorded that serial.
    try:
        if _owns_ports(env, proc):
            _adb(env, "emu", "kill", timeout=4)
            proc.wait(9)
    except (OSError, sp.TimeoutExpired, psutil.Error) as exc:
        print(f"安卓未正常退出，将关闭本工作区的进程组。{exc}", flush=True)


def run(env, args, stopping):
    _check_free(env)
    if args != command(env):
        raise RuntimeError("模拟器启动参数已变更，请重新启动工作台")
    child = sp.Popen(args, cwd=service.RUN, stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.STDOUT,
                     creationflags=sp.CREATE_NEW_PROCESS_GROUP | sp.CREATE_NO_WINDOW,
                     env={**os.environ, "ANDROID_EMULATOR_WAIT_TIME_BEFORE_KILL": "8"})
    reader = threading.Thread(target=service.relay, args=(child.stdout,), daemon=True)
    reader.start()
    proc = psutil.Process(child.pid)
    try:
        OWNER.write_text(json.dumps([proc.pid, proc.create_time()]), "utf8")
        _prepare_device(env, proc, stopping)
        while not stopping():
            if child.poll() is not None:
                return child.returncode or 1
            time.sleep(.2)
        return 0
    finally:
        if child.poll() is None:
            _shutdown(env, proc)
        if child.poll() is None:
            try:
                proc.terminate()
                proc.wait(3)
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
            except psutil.TimeoutExpired:
                try:
                    proc.kill()
                    proc.wait(3)
                except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired):
                    pass
        reader.join(timeout=.5)
        if child.stdout is not None and not reader.is_alive():
            try:
                child.stdout.close()
            except OSError:
                pass
        OWNER.unlink(missing_ok=True)


def _has_flag(args, flag, value):
    for idx, arg in enumerate(args):
        if arg == flag and idx + 1 < len(args) and args[idx + 1] == value:
            return True
        if arg == f"{flag}={value}":
            return True
    return False


def _clean_orphan_qemu(env):
    avd = env["ANDROID_AVD_NAME"]
    grpc_port = str(env["ANDROID_GRPC_PORT"])
    console_port = str(validate(env))
    for proc in psutil.process_iter(["name"]):
        if not (proc.info["name"] or "").lower().startswith("qemu-system"):
            continue
        try:
            args = proc.cmdline()
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        avd_match = f"@{avd}" in args or _has_flag(args, "-avd", avd)
        port_match = _has_flag(args, "-grpc", grpc_port) or _has_flag(args, "-port", console_port)
        if avd_match and port_match:
            print(f"清理孤儿 QEMU PID {proc.pid}", flush=True)
            try:
                if proc.is_running():
                    proc.kill()
                    proc.wait(5)
            except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.TimeoutExpired):
                pass


def clean(env):
    proc = _owner(env)
    if proc is None:
        _clean_orphan_qemu(env)
        return
    print(f"清理 {NAME} PID {proc.pid}", flush=True)
    children = proc.children(recursive=True)
    _shutdown(env, proc)
    for child in [*children, proc]:
        try:
            if child.is_running() and (child == proc or child.name().lower().startswith("qemu-system")):
                child.kill()
                child.wait(5)
        except psutil.NoSuchProcess:
            pass
    OWNER.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(0 if ready(os.environ) else 1)
