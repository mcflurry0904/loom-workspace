"""Render the real local presets in isolation. Never launch a driver or open a serial port."""

import json
import shutil
import subprocess
import sys
import threading
import unittest
from http.client import HTTPMessage
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import config
import loom
import probe
import service


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.run_dir = self.root / ".runtime"
        self.run_dir.mkdir()
        shutil.copyfile(
            config.ROOT / "process-compose.yaml", self.root / "process-compose.yaml"
        )
        self.env_file = self.root / ".env"
        shutil.copyfile(config.ROOT / ".env.example", self.env_file)
        for obj, name, value in (
            (config, "ROOT", self.root),
            (config, "RUN", self.run_dir),
            (loom, "RUN", self.run_dir),
        ):
            mock = patch.object(obj, name, value)
            mock.start()
            self.addCleanup(mock.stop)

    def graph(self, mode, serve, **override):
        env = config.settings()
        env.update(override)
        names = config.render(env, mode, serve)
        commands = json.loads((self.run_dir / "commands.json").read_text("utf8"))
        services = config.read(self.run_dir / "stack.yaml")["processes"]
        self.assertEqual(set(services), set(names))
        self.assertEqual(set(commands), set(names))
        for key, row in services.items():
            self.assertEqual(row["entrypoint"][3], key)
            self.assertTrue(set(row.get("depends_on", {})).issubset(names))
            readiness = row["readiness_probe"]
            port = env[config.KEYS[key] + "_PORT"]
            if key == config.SIMULATOR:
                self.assertNotIn("http_get", readiness)
                self.assertEqual(readiness["exec"]["command"], f"python.exe -B -S scripts/probe.py {port}")
            else:
                self.assertEqual(readiness["http_get"]["port"], int(port))
            self.assertIn(f"{key}.stop", row["shutdown"]["command"])
        return services

    def test_legacy_env_and_custom_ports(self):
        lines = self.env_file.read_text("utf8").splitlines()
        self.env_file.write_text(
            "\n".join(line for line in lines if "LOOM_ARENA" not in line),
            encoding="utf8",
        )
        env = config.settings()
        self.assertEqual(env["LOOM_ARENA_URL"], "http://127.0.0.1:8791")
        self.assertEqual(env["WEAVER_API_URL"], "http://127.0.0.1:8790")
        with self.env_file.open("a", encoding="utf8") as f:
            f.write(
                "\nLOOM_ARENA_PORT=18791\nLOOM_VIRTUAL_PORT=18770\nLOOM_GATEWAY_PORT=18760\n"
            )
        services = self.graph("arena", False)
        self.assertEqual(
            set(services), {"virtual-loom-3d", "loom-gateway", "loom-arena"}
        )
        arena = config.read(self.run_dir / "loom-arena.yaml")
        self.assertEqual(arena["arena"], {"port": 18791, "host": "127.0.0.1"})
        self.assertEqual(arena["gateway"]["base_url"], "http://127.0.0.1:18760")
        self.assertEqual(arena["virtual_stage"]["ws_base_url"], "ws://127.0.0.1:18770")
        self.assertEqual(
            arena["virtual_stage"]["http_base_url"], "http://127.0.0.1:18770"
        )
        self.assertEqual(Path(arena["base_config"]), config.ARENA / "config/arena.yaml")
        rack = config.read(self.run_dir / "virtual-loom-3d.yaml")
        self.assertEqual(len(rack["slots"]), 8)
        self.assertEqual(arena["probe"]["slots"], [s["slot_id"] for s in rack["slots"]])
        self.assertEqual(arena["probe"]["mode"], "gateway")

    def test_conflicting_port_rejected(self):
        with self.env_file.open("a", encoding="utf8") as f:
            f.write("\nLOOM_ARENA_PORT=8790\n")
        with self.assertRaisesRegex(ValueError, "重复"):
            config.settings()

    def test_arena_ui_does_not_apply_weaver_policy(self):
        services = self.graph("arena", True, LOOM_VIRTUAL_BROWSER="headed")
        self.assertNotIn("weaver", services)
        self.assertNotIn("--matrix", services[config.SIMULATOR]["entrypoint"])
        commands = json.loads((self.run_dir / "commands.json").read_text("utf8"))
        self.assertNotIn("--headless=new", commands[config.SIMULATOR]["browser"])
        self.assertEqual(list(services["loom-arena"]["depends_on"]), ["loom-gateway"])

    def test_existing_stacks(self):
        virtual = {"virtual-loom-3d", "loom-gateway"}
        dev = self.graph("dev", True)
        self.assertEqual(set(dev), virtual | {"weaver"})
        self.assertEqual(list(dev), list(config.read(self.root / "process-compose.yaml")["processes"]))
        self.assertEqual([row["namespace"] for row in dev.values()], ["virtual", "core", "app"])
        self.assertIn("--matrix", dev[config.SIMULATOR]["entrypoint"])
        for name, dependency in (("loom-gateway", config.SIMULATOR), ("weaver", "loom-gateway")):
            self.assertEqual(dev[name]["depends_on"], {dependency: {"condition": "process_healthy"}})
        self.assertEqual(set(self.graph("infra", False)), virtual)
        self.assertEqual(
            set(self.graph("core", True, LOOM_SERIAL_DEVICE="COM3")),
            {"loom-gateway", "weaver"},
        )

    def test_3d_service_owns_browser_and_uses_same_port_for_probe(self):
        with self.env_file.open("a", encoding="utf8") as f:
            f.write("\nLOOM_VIRTUAL_PORT=18770\n")
        services = self.graph("dev", True)
        commands = json.loads((self.run_dir / "commands.json").read_text("utf8"))
        simulator = "virtual-loom-3d"
        self.assertEqual(
            commands[simulator]["command"],
            [str(config.REPOS / simulator / "backend/.venv/Scripts/python.exe"),
             "-B", str(config.VIRTUAL_SERVER), str(self.run_dir / "virtual-loom-3d.yaml")],
        )
        browser = commands[simulator]["browser"]
        self.assertEqual(browser[0], str(config.CHROME))
        self.assertIn("--headless=new", browser)
        self.assertEqual(browser[-1], "http://127.0.0.1:18770/")
        self.assertIn(f"--user-data-dir={self.run_dir / 'chrome-profile'}", browser)
        env = config.settings()
        self.assertEqual(loom.service_url(simulator, env), "http://127.0.0.1:18770/")
        rack = config.read(self.run_dir / "loom-gateway.yaml")["racks"]["rack_01"]
        self.assertEqual(rack["driver"], "virtual")
        self.assertEqual(rack["virtual"]["daemon_base_url"], "http://127.0.0.1:18770")
        self.assertIn("LOOM_GRBL", loom.keys(services))
        self.assertNotIn("LOOM_GRBL", loom.keys(["loom-gateway", "weaver"]))

    def test_existing_virtual_backend_session_keeps_health_and_grbl_checks(self):
        env = config.settings()
        session = self.run_dir / "session.json"
        session.write_text(json.dumps({"names": ["virtual-backend"], "env": env, "pc": [1, 1]}), "utf8")
        old = {"name": "virtual-backend", "is_running": True, "is_ready": "Ready"}
        with (
            patch.object(loom, "STATE", session),
            patch.object(loom, "matched", return_value=True),
            patch.object(loom, "request") as request,
            patch.object(loom, "snapshot", return_value="frame"),
        ):
            state = loom.current()
            self.assertEqual(state["names"], ["virtual-loom-3d"])
            self.assertIn("LOOM_GRBL", loom.keys(state["names"]))
            for port, expected in ((8761, True), (9999, False)):
                request.side_effect = [{"data": [old]}, {"status": "ok", "grbl_port": port}]
                self.assertEqual(loom.check(state), expected)
                request.assert_called_with(env["LOOM_VIRTUAL_URL"] + "/health")

    def test_web_targets_active_app(self):
        env = config.settings()
        with (
            patch.object(sys, "argv", ["loom.py", "status", "--web"]),
            patch.object(loom.os, "startfile") as browser,
        ):
            loom.show_web({"names": ["loom-arena"], "env": env})
            browser.assert_called_once_with(env["LOOM_ARENA_URL"] + "/cloth/")
            browser.reset_mock()
            loom.show_web({"names": ["weaver"], "env": env})
            browser.assert_called_once_with(env["WEAVER_API_URL"] + "/")

    def test_probe_requires_ready_arena(self):
        with patch.object(loom.sp, "run") as run, patch.object(loom, "check") as check:
            for state in (
                None,
                {"names": ["weaver"]},
                {"names": ["loom-arena", "weaver"]},
            ):
                with self.assertRaises(RuntimeError):
                    loom.probe(state, [])
            state = {"names": ["loom-arena"]}
            check.return_value = False
            with self.assertRaises(RuntimeError):
                loom.probe(state, [])
            run.assert_not_called()
            check.return_value = True
            run.return_value.returncode = 7
            with self.assertRaises(SystemExit) as error:
                loom.probe(state, ["--actions-per-slot", "1"])
            self.assertEqual(error.exception.code, 7)
            self.assertIn(self.run_dir / "loom-arena.yaml", run.call_args.args[0])

    def test_virtual_rack_profiles_and_relative_paths_do_not_drift(self):
        self.graph("dev", True)
        profiles_dst = self.run_dir / "device_profiles.yaml"
        profiles_src = config.SIM / "config/device_profiles.yaml"
        self.assertTrue(profiles_dst.is_file())
        self.assertEqual(profiles_dst.read_bytes(), profiles_src.read_bytes())

        rack = config.read(self.run_dir / "virtual-loom-3d.yaml")
        self.assertEqual(Path(rack["machine_config"]), (config.SIM / "config/machine.yaml").resolve())
        self.assertEqual(Path(rack["cog_twin_dir"]), config.REPOS / "loom-cog/dist/twin")
        self.assertEqual(len(rack["slots"]), 8)
        self.assertEqual(rack["slots"][0]["profile_id"], "iphone_16_pro")
        self.assertEqual(rack["slots"][0]["station_mm"], [44.0, 88.0])

        sim_cfg = config.SIM / "config"
        sim_presets = sim_cfg / "presets"
        expected_machine = (sim_cfg / "machine.yaml").resolve()
        expected_cog = (config.REPOS / "loom-cog/dist/twin").resolve()
        self.assertEqual(config.resolve_path("config/machine.yaml", sim_presets, sim_cfg, config.SIM), expected_machine)
        self.assertEqual(config.resolve_path("machine.yaml", sim_cfg, sim_cfg, config.SIM), expected_machine)
        self.assertEqual(config.resolve_path("../machine.yaml", sim_presets, sim_cfg, config.SIM), expected_machine)
        self.assertEqual(config.resolve_path("../../loom-cog/dist/twin", sim_cfg, sim_cfg, config.SIM), expected_cog)
        self.assertEqual(config.resolve_path("../../../loom-cog/dist/twin", sim_presets, sim_cfg, config.SIM), expected_cog)
        self.assertEqual(
            config.resolve_path("custom_twin", sim_presets, sim_cfg, config.SIM),
            (sim_cfg / "custom_twin").resolve(),
        )

        original_read = config.read

        def inject_cog(path):
            data = original_read(path)
            if path.name == "matrix_8.yaml":
                data["cog_twin_dir"] = "../../loom-cog/dist/twin"
            return data

        with patch.object(config, "read", side_effect=inject_cog):
            self.graph("dev", True)
        rack_with_cog = config.read(self.run_dir / "virtual-loom-3d.yaml")
        self.assertEqual(Path(rack_with_cog["cog_twin_dir"]), expected_cog)

        with self.env_file.open("a", encoding="utf8") as f:
            f.write("\nLOOM_COG_TWIN_DIR=../loom-cog/dist/twin\n")
        env = config.settings()
        self.assertEqual(Path(env["LOOM_COG_TWIN_DIR"]), expected_cog)

    def test_gateway_and_weaver_relative_paths_and_cli_validation(self):
        gw_cfg = config.GW / "config"
        gw_presets = gw_cfg / "presets"
        expected_gw_machine = (gw_cfg / "machine.yaml").resolve()
        for raw in ("../machine.yaml", "config/machine.yaml", "machine.yaml"):
            self.assertEqual(
                config.resolve_path(raw, gw_presets, gw_cfg, config.GW),
                expected_gw_machine,
            )

        original_read = config.read

        def omit_weaver_defaults(path):
            data = original_read(path)
            if path == config.WEAVER / "config/presets/virtual.yaml":
                data.pop("api", None)
                data.pop("storage", None)
            return data

        with patch.object(config, "read", side_effect=omit_weaver_defaults):
            self.graph("dev", True)
        weaver = config.read(self.run_dir / "weaver.yaml")
        self.assertEqual(Path(weaver["artifacts"]), (self.run_dir / "artifacts").resolve())
        self.assertEqual(Path(weaver["storage"]["path"]), (self.run_dir / "artifacts/weaver.db").resolve())
        self.assertEqual(weaver["api"]["port"], 8790)

        self.graph("dev", True)
        for svc in ("virtual-loom-3d", "loom-gateway", "weaver"):
            loom.validate_service(svc, self.run_dir / f"{svc}.yaml")


class ProbeTests(unittest.TestCase):
    def test_snapshot_retries_only_transport_failures(self):
        for error in (TimeoutError(), ConnectionResetError()):
            with patch.object(probe, "get", side_effect=[error, (HTTPMessage(), b"ok")]) as get:
                self.assertIn("2 B", probe.snapshot(18770))
                self.assertEqual(get.call_count, 2)
        with patch.object(probe, "get", side_effect=ValueError("HTTP 503")) as get:
            with self.assertRaisesRegex(ValueError, "HTTP 503"):
                probe.snapshot(18770)
            get.assert_called_once()

    def test_wait_backend_retries_until_health_200_or_stop(self):
        child = Mock()
        child.poll.return_value = None
        with (
            patch.dict(service.os.environ, LOOM_VIRTUAL_PORT="18770"),
            patch.object(service, "get", side_effect=[ConnectionError(), ValueError("503"), ({}, b"")]) as get,
            patch.object(service.time, "sleep"),
        ):
            self.assertTrue(service.wait_backend(child, lambda: False))
            get.assert_called_with(18770, "/health")
            self.assertEqual(get.call_count, 3)
            self.assertFalse(service.wait_backend(child, lambda: True))
            child.poll.return_value = 1
            with self.assertRaisesRegex(RuntimeError, "exited"):
                service.wait_backend(child, lambda: False)
            self.assertEqual(get.call_count, 3)

    def test_snapshot_exit_codes(self):
        class Camera(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                self.server.path = self.path
                status, placeholder, data = self.server.reply
                self.send_response(status)
                if placeholder:
                    self.send_header("x-loom-frame-placeholder", placeholder)
                if status == 302:
                    self.send_header("Location", "/health")
                self.end_headers()
                self.wfile.write(data)

        with HTTPServer(("127.0.0.1", 0), Camera) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                for status, flag, body, expected in (
                    (200, None, b"frame", 0),
                    (200, "0", b"frame", 0),
                    (200, "1", b"\xff\xd8", 1),
                    (200, None, b"", 1),
                    (206, None, b"partial", 1),
                    (302, None, b"redirect", 1),
                    (503, None, b"error", 1),
                ):
                    with self.subTest(status=status, flag=flag, body=body):
                        server.reply = (status, flag, body)
                        result = subprocess.run(
                            [sys.executable, "-B", "-S", probe.__file__, str(server.server_port)],
                            check=False, capture_output=True, timeout=5,
                        )
                        self.assertEqual(result.returncode, expected, result.stderr)
                        self.assertEqual(server.path, "/api/cameras/sentry/snapshot.jpg")
            finally:
                server.shutdown()
                thread.join()
