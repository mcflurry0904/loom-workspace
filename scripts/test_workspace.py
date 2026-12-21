"""Render the real local presets in isolation. Never launch a driver or open a serial port."""

import json
import shutil
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import config
import loom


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
            self.assertEqual(
                row["readiness_probe"]["http_get"]["port"],
                int(env[config.KEYS[key] + "_PORT"]),
            )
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
        services = self.graph("arena", True, LOOM_RENDERER_MODE="headed")
        self.assertNotIn("weaver", services)
        self.assertNotIn("--matrix", services["virtual-renderer"]["entrypoint"])
        self.assertEqual(list(services["loom-arena"]["depends_on"]), ["loom-gateway"])

    def test_existing_stacks(self):
        virtual = {"virtual-loom-3d", "virtual-renderer", "loom-gateway"}
        dev = self.graph("dev", True)
        self.assertEqual(set(dev), virtual | {"weaver"})
        self.assertIn("--matrix", dev["virtual-renderer"]["entrypoint"])
        self.assertEqual(set(self.graph("infra", False)), virtual)
        self.assertEqual(
            set(self.graph("core", True, LOOM_SERIAL_DEVICE="COM3")),
            {"loom-gateway", "weaver"},
        )

    def test_3d_service_and_chrome_probe_are_distinct(self):
        with self.env_file.open("a", encoding="utf8") as f:
            f.write("\nLOOM_VIRTUAL_PORT=18770\nLOOM_RENDERER_PORT=18801\n")
        services = self.graph("dev", True)
        commands = json.loads((self.run_dir / "commands.json").read_text("utf8"))
        simulator = "virtual-loom-3d"
        self.assertEqual(
            commands[simulator],
            [str(config.REPOS / simulator / "backend/.venv/Scripts/virtual-loom.exe"),
             "serve", "--config", str(self.run_dir / "virtual-loom-3d.yaml")],
        )
        for client in ("virtual-renderer", "loom-gateway"):
            self.assertEqual(services[client]["depends_on"][simulator]["condition"], "process_healthy")
        self.assertEqual(commands["virtual-renderer"][-1], "http://127.0.0.1:18770/")
        env = config.settings()
        self.assertEqual(loom.service_url(simulator, env), "http://127.0.0.1:18770/")
        self.assertEqual(loom.service_url("virtual-renderer", env), "http://127.0.0.1:18801/health")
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
