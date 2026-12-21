"""Process tree isolation and camera readiness for the Windows workspace."""
import ctypes as ct
import json
import os
import re
import signal
import subprocess as sp
import sys
import threading
import time
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar
from urllib.request import ProxyHandler, Request, build_opener

import yaml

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
    kernel.CreateJobObjectW.restype = ct.c_void_p
    job = ct.c_void_p(kernel.CreateJobObjectW(None, None))
    info = ct.create_string_buffer(144)
    ct.c_uint32.from_buffer(info, 16).value = 0x2000  # KILL_ON_JOB_CLOSE
    if not (job and kernel.SetInformationJobObject(job, 9, info, len(info))
            and kernel.AssignProcessToJobObject(job, ct.c_void_p(-1))):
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


def frames(cameras, base):
    ids = []
    if not cameras:
        raise ValueError("no cameras")
    for camera in cameras:
        url = camera["snapshot_url"]
        if not url.startswith(base + "/api/cameras/"):
            raise ValueError("unexpected snapshot URL " + url)
        with http.open(url, timeout=3) as image:
            if image.headers.get("X-Loom-Frame-Placeholder") == "1" or image.read(2) != b"\xff\xd8":
                raise ValueError("placeholder " + url)
            ids.append(image.headers["X-Loom-Frame-Id"])
    return ids


class CameraProbe(BaseHTTPRequestHandler):
    recent: ClassVar[dict[int, tuple[str, float]]] = {}

    def log_message(self, *args):
        pass

    def do_GET(self):
        try:
            base = os.environ["LOOM_VIRTUAL_URL"]
            ids = frames(request(base + "/api/cameras")["cameras"], base)
            for index, frame in enumerate(ids):
                previous, changed = self.recent.get(index, (None, 0))
                if frame != previous:
                    self.recent[index] = frame, time.monotonic()
                elif time.monotonic() - changed > 5:
                    raise ValueError("stale camera")
            self.send_response(200)
            data = {"frames": ids}
        except PROBE_ERRORS as exc:
            self.send_response(503)
            data = {"error": str(exc)}
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())


def close_windows(pid):
    user = ct.windll.user32

    @ct.WINFUNCTYPE(ct.c_bool, ct.c_void_p, ct.c_void_p)
    def close(hwnd, _):
        owner = ct.c_ulong()
        user.GetWindowThreadProcessId(ct.c_void_p(hwnd), ct.byref(owner))
        if owner.value == pid:
            user.PostMessageW(ct.c_void_p(hwnd), 0x10, 0, 0)
        return True
    user.EnumWindows(close, 0)


def run(name):
    isolate()
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(newline="\n")  # our own prints/tracebacks: LF only
    stop = RUN / (name + ".stop")
    stop.unlink(missing_ok=True)
    commands = json.loads((RUN / "commands.json").read_text("utf8"))
    args = commands[name]
    renderer = name == "virtual-renderer"
    probe = HTTPServer((HOST, int(os.environ["LOOM_RENDERER_PORT"])), CameraProbe) if renderer else None
    if probe:
        probe.timeout = .2
    if name == "loom-gateway":
        prefix = Path(args[0]).parents[1]
        os.environ["PATH"] = f"{prefix};{prefix}/Library/bin;{prefix}/Scripts;" + os.environ["PATH"]
    if renderer and "--matrix" in sys.argv:
        simulator = SIMULATOR if SIMULATOR in commands else LEGACY_SIMULATOR
        prepare_matrix(os.environ["LOOM_VIRTUAL_URL"],
                       yaml.safe_load((RUN / f"{simulator}.yaml").read_text("utf8")),
                       yaml.safe_load((RUN / "weaver.yaml").read_text("utf8")))
    if renderer:
        ct.WinDLL("kernel32").FreeConsole()
        flags = sp.CREATE_NEW_PROCESS_GROUP | sp.CREATE_NO_WINDOW
    else:
        flags = sp.CREATE_NEW_PROCESS_GROUP
    child = sp.Popen(args, cwd=RUN, creationflags=flags,
                     stdin=sp.DEVNULL, stdout=sp.PIPE, stderr=sp.STDOUT)
    reader = threading.Thread(target=relay, args=(child.stdout,), daemon=True)
    reader.start()
    while child.poll() is None:
        if stop.exists():
            if renderer:
                close_windows(child.pid)
            else:
                child.send_signal(signal.CTRL_BREAK_EVENT)
            try:
                child.wait(12 if name in (SIMULATOR, LEGACY_SIMULATOR) else 4)
            except sp.TimeoutExpired:
                print("Shutdown timeout, closing job", flush=True)
            reader.join(timeout=1)
            return 0
        if probe:
            probe.handle_request()
        else:
            try:
                child.wait(.2)
            except sp.TimeoutExpired:
                pass
    reader.join(timeout=1)
    return child.returncode


if __name__ == "__main__":
    sys.exit(run(sys.argv[1]))
