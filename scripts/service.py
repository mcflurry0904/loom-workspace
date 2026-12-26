"""Own one process-compose service and all its children in a Windows Job."""
import ctypes as ct
import json
import os
import re
import signal
import subprocess as sp
import sys
import threading
import time
from ctypes import wintypes as wt
from http.client import HTTPException
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

import yaml
from probe import get

ROOT = Path(__file__).resolve().parents[1]
RUN = ROOT / ".runtime"
HOST = "127.0.0.1"
SIMULATOR = "virtual-loom-3d"
# A session started before the rename still uses the original command and stop files.
LEGACY_SIMULATOR = "virtual-backend"
PROBE_ERRORS = (HTTPException, OSError, ValueError, KeyError, TypeError, AttributeError)
http = build_opener(ProxyHandler({}))
# process-compose (<= v1.124) only strips "\n" from log lines on Windows. A kept "\r"
# reaches the console as a real carriage return and desyncs the TUI cursor
# ("INFO" -> "NFO"). Children therefore log through clean(): LF-only, SGR
# colors kept, non-SGR escape sequences and other control bytes dropped.
SGR = re.compile(rb"^\x1b\[[0-9;:]*m$")
ESCAPES = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])|\x1b")
CONTROLS = re.compile(rb"[\x00-\x08\x0b-\x1a\x1c-\x1f\x7f]")


def clean(line):
    line = line.rstrip(b"\r\n").rsplit(b"\r", 1)[-1]
    line = ESCAPES.sub(lambda m: m[0] if SGR.match(m[0]) else b"", line)
    return CONTROLS.sub(b"", line).replace(b"\t", b"    ") + b"\n"


def relay(pipe):
    out = sys.stdout.buffer
    try:
        for line in iter(pipe.readline, b""):
            out.write(clean(line))
            out.flush()
    except OSError:
        pass


def isolate():
    # Win64 JOBOBJECT_EXTENDED_LIMIT_INFORMATION. The only handle is
    # non-inheritable and lives until this supervisor exits.
    kernel = ct.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [wt.LPVOID, wt.LPCWSTR]
    kernel.CreateJobObjectW.restype = wt.HANDLE
    kernel.SetInformationJobObject.argtypes = [wt.HANDLE, ct.c_int, wt.LPVOID, wt.DWORD]
    kernel.SetInformationJobObject.restype = wt.BOOL
    kernel.AssignProcessToJobObject.argtypes = [wt.HANDLE, wt.HANDLE]
    kernel.AssignProcessToJobObject.restype = wt.BOOL
    job = kernel.CreateJobObjectW(None, None)
    info = ct.create_string_buffer(144)
    ct.c_uint32.from_buffer(info, 16).value = 0x2000  # KILL_ON_JOB_CLOSE
    if not (job and kernel.SetInformationJobObject(job, 9, info, len(info))
            and kernel.AssignProcessToJobObject(job, wt.HANDLE(-1))):
        raise ct.WinError(ct.get_last_error())


def request(url, method="GET", *, timeout=3):
    with http.open(Request(url, method=method), timeout=timeout) as response:
        return json.load(response)


def prepare_matrix(base, rack, weaver):
    """仅在本机虚拟开发环境设置测试画面，保留位姿和标定。"""
    policies = weaver.get("scheduler", {}).get("policies", {})
    default = weaver.get("policy", "target_grid")
    for slot in rack["slots"]:
        if slot.get("adapter_type", "web_mock") != "web_mock":
            continue
        key = slot["slot_id"]
        mode = policies.get(key, default)
        if not re.fullmatch(r"[A-Za-z0-9_-]+", key) or mode not in ("target_grid", "feed_scroll"):
            raise ValueError(f"不支持的虚拟槽位或画面 {key}")
        req = Request(f"{base}/api/slots/{key}", method="PATCH",
                      data=json.dumps({"mock_mode": mode}).encode(),
                      headers={"Content-Type": "application/json"})
        with http.open(req, timeout=5) as response:
            result = json.load(response)
        if result.get("slot_id") != key or result.get("mock_mode") != mode:
            raise RuntimeError(f"未能设置 {key} 的画面")
        print(f"{key}  {mode}", flush=True)


def wait_backend(child, stopping):
    port = int(os.environ["LOOM_VIRTUAL_PORT"])
    deadline = time.monotonic() + 60
    while not stopping():
        if child.poll() is not None:
            raise RuntimeError(f"Backend exited before /health (exit {child.returncode})")
        try:
            get(port, "/health")
            return True
        except (HTTPException, OSError, ValueError) as exc:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Backend /health failed: {exc}") from exc
            time.sleep(.2)
    return False


def close_windows(pid):
    user = ct.WinDLL("user32", use_last_error=True)
    enum_proc = ct.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)
    user.EnumWindows.argtypes = [enum_proc, wt.LPARAM]
    user.EnumWindows.restype = wt.BOOL
    user.GetWindowThreadProcessId.argtypes = [wt.HWND, wt.LPDWORD]
    user.GetWindowThreadProcessId.restype = wt.DWORD
    user.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ct.c_int]
    user.GetClassNameW.restype = ct.c_int
    user.PostMessageW.argtypes = [wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM]
    user.PostMessageW.restype = wt.BOOL
    closed = 0

    @enum_proc
    def close(hwnd, _):
        nonlocal closed
        owner = wt.DWORD()
        user.GetWindowThreadProcessId(hwnd, ct.byref(owner))
        if owner.value != pid:
            return True
        window_class = ct.create_unicode_buffer(64)
        user.GetClassNameW(hwnd, window_class, len(window_class))
        if window_class.value == "Chrome_WidgetWin_1" and user.PostMessageW(hwnd, 0x10, 0, 0):
            closed += 1
        return True

    user.EnumWindows(close, 0)
    return closed


def wait_exit(proc, timeout):
    try:
        proc.wait(timeout)
    except sp.TimeoutExpired:
        print(f"Shutdown timeout for PID {proc.pid}, closing job", flush=True)


def shutdown(child, browser):
    # Let Uvicorn close the stage WebSocket while Chrome can still acknowledge
    # the handshake. Job close covers timeouts and forced wrapper termination.
    deadline = time.monotonic() + 12
    if child.poll() is None:
        try:
            child.send_signal(signal.CTRL_BREAK_EVENT)
        except OSError:
            child.terminate()
        wait_exit(child, 9 if browser else 4)
    if browser and browser.poll() is None:
        if close_windows(browser.pid) == 0:
            try:
                browser.terminate()
            except OSError:
                pass
        wait_exit(browser, max(0, deadline - time.monotonic()))


def run(name):
    isolate()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(newline="\n")  # our own prints/tracebacks: LF only
    stop = RUN / (name + ".stop")
    stop.unlink(missing_ok=True)
    requested = threading.Event()
    for sig in (signal.SIGINT, signal.SIGBREAK, signal.SIGTERM):
        signal.signal(sig, lambda *_: requested.set())

    def stopping():
        return requested.is_set() or stop.exists()

    spec = json.loads((RUN / "commands.json").read_text("utf8"))[name]
    args = spec["command"]
    if name == "loom-gateway":
        prefix = Path(args[0]).parents[1]
        os.environ["PATH"] = f"{prefix};{prefix}/Library/bin;{prefix}/Scripts;" + os.environ["PATH"]
    browser = None
    child = sp.Popen(args, cwd=RUN, creationflags=sp.CREATE_NEW_PROCESS_GROUP,
                     stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.STDOUT)
    reader = threading.Thread(target=relay, args=(child.stdout,), daemon=True)
    reader.start()
    try:
        if name == SIMULATOR:
            if not wait_backend(child, stopping):
                return 0
            if "--matrix" in sys.argv:
                prepare_matrix(os.environ["LOOM_VIRTUAL_URL"],
                               yaml.safe_load((RUN / f"{name}.yaml").read_text("utf8")),
                               yaml.safe_load((RUN / "weaver.yaml").read_text("utf8")))
            if stopping():
                return 0
            with (RUN / "chromium.log").open("wb") as log:
                browser = sp.Popen(spec["browser"], cwd=RUN, stdin=sp.DEVNULL, stdout=log, stderr=log,
                                   creationflags=sp.CREATE_NEW_PROCESS_GROUP | sp.CREATE_NO_WINDOW)
            print(f"Chromium PID {browser.pid}, log: {log.name}", flush=True)
        while not stopping():
            if child.poll() is not None:
                return child.returncode or 1
            if browser and browser.poll() is not None:
                print(f"Chromium exited ({browser.returncode}), see .runtime/chromium.log", flush=True)
                return browser.returncode or 1
            requested.wait(.2)
        return 0
    finally:
        try:
            shutdown(child, browser)
            reader.join(timeout=1)
        finally:
            if child.stdout is not None:
                try:
                    child.stdout.close()
                except OSError:
                    pass
            stop.unlink(missing_ok=True)


if __name__ == "__main__":
    sys.exit(run(sys.argv[1]))
