"""Render the real local presets in isolation. Never launch a driver or open a serial port."""

import io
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
from unittest.mock import Mock, call, patch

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
            (loom, "STATE", self.run_dir / "session.json"),
            (service, "RUN", self.run_dir),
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
        with patch.object(loom.os, "startfile") as browser, patch.object(loom, "say"):
            loom.show_web({"names": ["loom-arena"], "env": env}, web=True)
            browser.assert_called_once_with(env["LOOM_ARENA_URL"] + "/")
            browser.reset_mock()
            loom.show_web({"names": ["weaver"], "env": env}, web=True)
            browser.assert_called_once_with(env["WEAVER_API_URL"] + "/")
            browser.reset_mock()
            # exam: both consoles, exam room last so it ends up in front.
            loom.show_web({"names": [config.SIMULATOR, "loom-gateway", "weaver", "loom-arena"], "env": env}, web=True)
            self.assertEqual(browser.call_args_list,
                             [call(env["WEAVER_API_URL"] + "/"), call(env["LOOM_ARENA_URL"] + "/")])
            browser.reset_mock()
            loom.show_web({"names": [config.SIMULATOR, "loom-gateway"], "env": env}, web=True)
            browser.assert_not_called()

    def test_web_hints_match_mode(self):
        env = config.settings()
        with patch.object(loom, "say") as say:
            loom.show_web({"names": ["weaver", "loom-arena"], "env": env})
            lines = [c.args[0] for c in say.call_args_list]
            self.assertIn(loom.EXAM_TIP, lines)
            self.assertNotIn(loom.PROBE_TIP, lines)
            self.assertTrue(any("LOOM_ARENA_HOST=0.0.0.0" in line for line in lines))
            say.reset_mock()
            loom.show_web({"names": ["loom-arena"], "env": env})
            lines = [c.args[0] for c in say.call_args_list]
            self.assertEqual(lines[0], f"考场控制台  {env['LOOM_ARENA_URL']}/")
            self.assertIn(loom.PROBE_TIP, lines)
            self.assertFalse(any("/cloth/" in line for line in lines))

    def test_exam_mode_runs_weaver_with_readonly_arena(self):
        services = self.graph("exam", True)
        self.assertEqual(list(services), [config.SIMULATOR, "loom-gateway", "weaver", "loom-arena"])
        self.assertIn("--matrix", services[config.SIMULATOR]["entrypoint"])
        self.assertEqual(services["loom-arena"]["depends_on"], {"loom-gateway": {"condition": "process_healthy"}})
        self.assertEqual(services["loom-arena"]["namespace"], "app")
        self.assertIn("weaver.stop", services["weaver"]["shutdown"]["command"])
        self.assertEqual(services["weaver"]["readiness_probe"]["http_get"]["port"], 8790)
        self.assertNotIn("&id", (self.run_dir / "stack.yaml").read_text("utf8"))
        env = config.settings()
        arena = config.read(self.run_dir / "loom-arena.yaml")
        # The exam room must never be able to reach the gateway Weaver is driving.
        self.assertNotIn(env["LOOM_GATEWAY_PORT"], json.dumps(arena))
        self.assertEqual(arena["gateway"]["base_url"], env["LOOM_ARENA_URL"] + config.READONLY_GATEWAY)
        self.assertEqual(arena["probe"]["mode"], "sim_local")
        self.assertEqual(arena["arena"], {"host": "127.0.0.1", "port": 8791})
        self.assertEqual(arena["virtual_stage"]["ws_base_url"], "ws://127.0.0.1:8770")
        self.assertEqual(len(arena["probe"]["slots"]), 8)
        weaver = config.read(self.run_dir / "weaver.yaml")
        self.assertEqual(weaver["gateway_url"], env["LOOM_GATEWAY_URL"])
        for svc in ("weaver", "loom-arena"):
            loom.validate_service(svc, self.run_dir / f"{svc}.yaml")

    def test_port_report_flags_standalone_exam_room(self):
        denied = Mock()
        denied.name.return_value = "elevated.exe"
        denied.cmdline.side_effect = loom.psutil.AccessDenied(pid=3)
        procs = {
            1: Mock(**{"name.return_value": "python.exe", "cmdline.return_value": [
                "python.exe", "C:/repo/loom-arena/.venv/Scripts/loom-arena.exe", "serve", "--open"]}),
            2: Mock(**{"name.return_value": "loom-arena.exe", "cmdline.return_value": [
                "loom-arena.exe", "serve", "--config", str(self.run_dir / "loom-arena.yaml")]}),
            3: denied,
        }
        with patch.object(loom.psutil, "Process", side_effect=procs.__getitem__), patch.object(loom, "say") as say:
            loom.report({(8791, 2)})
            self.assertEqual(say.call_count, 1)
            say.reset_mock()
            loom.report({(8791, 1)})
            self.assertEqual(say.call_count, 2)
            self.assertIn("-Mode exam", say.call_args.args[0])
            say.reset_mock()
            loom.report({(8791, 3)})
            self.assertEqual(say.call_count, 1)
            self.assertIn("elevated.exe", say.call_args.args[0])
            self.assertNotIn("unknown", say.call_args.args[0])

    def test_exam_mode_needs_weaver_serve(self):
        env = config.settings()
        with patch.object(loom, "has_serve", return_value=False), patch.object(loom, "say"):
            with self.assertRaisesRegex(RuntimeError, "-Mode arena"):
                loom.select_services(env, "exam")
            self.assertEqual(loom.select_services(env, "dev"), ("infra", False))
        with patch.object(loom, "has_serve", return_value=True):
            self.assertEqual(loom.select_services(env, "exam"), ("exam", True))
        self.assertIn(loom.EXE["weaver"], loom.required_files("exam"))
        self.assertIn(loom.EXE["loom-arena"], loom.required_files("exam"))
        self.assertEqual(loom.URL_PATHS["loom-arena"], "/")

    def test_probe_requires_ready_arena(self):
        with patch.object(loom.sp, "run") as run, patch.object(loom, "check") as check:
            for state, hint in (
                (None, "-Mode arena"),
                ({"names": ["weaver"]}, "旁路录制"),
                ({"names": ["loom-arena", "weaver"]}, "旁路录制"),
            ):
                with self.assertRaisesRegex(RuntimeError, hint):
                    loom.probe(state, [])
            check.assert_not_called()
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


    def test_env_errors_identify_setting_or_line(self):
        good = self.env_file.read_text("utf8")
        for source, expected in (
            (good.replace("LOOM_GATEWAY_PORT=8760", ""), "缺少端口 LOOM_GATEWAY_PORT"),
            (good.replace("8760", "bad"), "LOOM_GATEWAY_PORT 应为"),
            ("# comment\nBROKEN\n" + good, "第 2 行.*BROKEN"),
            (good.replace("{LOOM_GATEWAY_PORT}", "{BAD_PORT}"), "LOOM_GATEWAY_URL.*未知变量 BAD_PORT"),
            (good.replace("{LOOM_GATEWAY_PORT}", "{LOOM_GATEWAY_PORT"), "LOOM_GATEWAY_URL.*格式错误"),
        ):
            with self.subTest(expected=expected), self.assertRaisesRegex(ValueError, expected):
                self.env_file.write_text(source, "utf8")
                config.settings()

    def test_chrome_search_order_and_missing_program_files(self):
        paths = [self.root / str(i) for i in range(4)]
        env = dict(zip(("LOOM_CHROME_PATH", "ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"), map(str, paths)))
        candidates = [paths[0], *(p / "Google/Chrome/Application/chrome.exe" for p in paths[1:])]
        for candidate in candidates:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            candidate.touch()
        with patch.dict(config.os.environ, env, clear=True), patch.object(config.shutil, "which") as which:
            for candidate in candidates:
                self.assertEqual(config.find_chrome(), candidate)
                candidate.unlink()
            which.assert_not_called()
            config.os.environ.clear()
            which.return_value = "D:/browser/chrome.exe"
            self.assertEqual(config.find_chrome(), Path(which.return_value))
            which.assert_called_once_with("chrome")

    def test_core_camera_urls_allow_missing_or_empty_values(self):
        original_read = config.read

        def with_cameras(path):
            data = original_read(path)
            if path.name == "hardware.yaml":
                data["racks"]["rack_01"]["hardware"]["cameras"] = [
                    {"snapshot_url": "http://localhost:1234", "mjpeg_url": "http://localhost:1234/live"},
                    {"snapshot_url": None}, {"mjpeg_url": ""},
                ]
            return data

        with patch.object(config, "read", side_effect=with_cameras):
            self.graph("core", True, LOOM_SERIAL_DEVICE="COM3", LOOM_CAMERA_PORT="18888")
        cameras = config.read(self.run_dir / "loom-gateway.yaml")["racks"]["rack_01"]["hardware"]["cameras"]
        self.assertEqual(cameras, [
            {"snapshot_url": "http://localhost:18888", "mjpeg_url": "http://localhost:18888/live"},
            {"snapshot_url": None}, {"mjpeg_url": ""},
        ])

    def test_argparse_rejects_bad_commands_before_dispatch(self):
        with patch.object(loom, "current") as current, patch.object(loom, "settings") as settings:
            for argv in ([], ["typo"], ["down", "--ui"], ["status", "infra"], ["doctor", "--detached"],
                         ["up", "typo"], ["up", "core", "--ui"], ["up", "infra", "--web"],
                         ["probe", "--actions-per-slot", "0"], ["up", "--we"]):
                with self.subTest(argv=argv), patch.object(sys, "stderr", new_callable=io.StringIO) as errors:
                    with self.assertRaises(SystemExit) as result:
                        loom.main(argv)
                    self.assertEqual(result.exception.code, 2)
                    self.assertIn("usage:", errors.getvalue())
            current.assert_not_called()
            settings.assert_not_called()
        self.assertEqual(loom.parse_args(["doctor"]).mode, "dev")
        self.assertTrue(loom.parse_args(["up", "infra", "--detached"]).detached)
        self.assertTrue(loom.parse_args(["status", "--web"]).web)
        self.assertEqual(loom.parse_args(["probe", "--baseline=run_1"]).baseline, "run_1")
        self.assertEqual(loom.parse_args(["up", "exam", "--web", "--ui"]).mode, "exam")
        self.assertEqual(loom.parse_args(["doctor", "exam"]).mode, "exam")

    def test_up_locks_byte_zero_and_releases_before_foreground_wait(self):
        lock = self.run_dir / "lock"
        lock.write_bytes(b"old lock")

        def assert_locked(*_):
            with self.assertRaisesRegex(RuntimeError, "已有另一个启动命令"), loom.startup_lock():
                self.fail("lock was not held")
            return Mock(), {}

        def assert_released(*_):
            lock.unlink()  # Windows refuses to delete a file with an open handle.
            with loom.startup_lock():
                pass

        with (
            patch.object(loom, "prepare", side_effect=assert_locked) as prepare,
            patch.object(loom, "start_compose", side_effect=assert_locked) as launch,
            patch.object(loom, "supervise", side_effect=assert_released) as wait,
        ):
            with lock.open("r+b") as held:
                loom.msvcrt.locking(held.fileno(), loom.msvcrt.LK_NBLCK, 1)
                with self.assertRaisesRegex(RuntimeError, "已有另一个启动命令"):
                    loom.up({}, "infra")
                prepare.assert_not_called()
            loom.up({}, "infra")
            launch.assert_called_once_with(False)
            wait.assert_called_once()

    def test_up_releases_lock_after_errors_and_before_background_checks(self):
        supervisor = Mock(pid=123)
        supervisor.poll.return_value = None
        state = {"owner": [123, 1]}

        def check_unlocked(*args, **kwargs):
            with loom.startup_lock():
                return True

        with (
            patch.object(loom, "prepare", side_effect=[ValueError("bad"), None]),
            patch.object(loom, "start_background", return_value=supervisor),
            patch.object(loom, "current", return_value=state),
            patch.object(loom, "check", side_effect=check_unlocked) as check,
            patch.object(loom, "show_web") as show,
        ):
            with self.assertRaisesRegex(ValueError, "bad"):
                loom.up({}, "infra")
            loom.up({}, "arena", detached=True, web=True)
            check.assert_called_once_with(state, show_ready=True)
            show.assert_called_once_with(state, True)

    def test_early_supervisor_exit_includes_code_and_last_15_lines(self):
        supervisor = Mock()
        supervisor.poll.return_value = 17
        log = self.run_dir / "stack.log"
        log.write_text("".join(f"log {n}\n" for n in range(20)), "utf8")
        with (
            patch.object(loom, "prepare"),
            patch.object(loom, "start_background", return_value=supervisor),
            patch.object(loom, "current", return_value=None),
            patch.object(sys, "stdout", new_callable=io.StringIO) as out,
            self.assertRaisesRegex(RuntimeError, "supervisor.*退出码 17"),
        ):
            loom.up({}, "infra", detached=True)
        self.assertEqual(out.getvalue().splitlines()[1:], [f"log {n}" for n in range(5, 20)])
        supervisor.kill.assert_not_called()

    def test_check_collects_once_and_only_prints_complete_table_on_startup(self):
        env = config.settings()
        names = [config.SIMULATOR, "loom-gateway"]
        state = {"names": names, "env": env}
        rows = {name: {"is_running": True, "is_ready": "Ready", "pid": 123} for name in names}
        with (
            patch.object(loom, "processes", return_value=rows),
            patch.object(loom, "request", return_value={"status": "ok", "grbl_port": 8761}) as get,
            patch.object(loom, "snapshot", return_value="frame") as capture,
            patch.object(loom, "say") as say,
        ):
            rows["loom-gateway"]["is_ready"] = "Pending"
            self.assertFalse(loom.check(state, show_ready=True))
            get.assert_not_called()
            capture.assert_not_called()
            rows["loom-gateway"]["is_ready"] = "Ready"
            get.side_effect = [{"status": "ok", "grbl_port": 8761}, TimeoutError("late")]
            self.assertFalse(loom.check(state, show_ready=True))
            say.assert_not_called()
            get.reset_mock(side_effect=True)
            capture.reset_mock()
            self.assertTrue(loom.check(state, show_ready=True))
            self.assertEqual(get.call_count, 2)
            self.assertEqual(capture.call_args_list, [call(8770, "sentry"), call(8770, "hand")])
            self.assertEqual(say.call_count, 3)
            get.side_effect = TimeoutError("late")
            self.assertFalse(loom.check(state, display=True))
            self.assertEqual(say.call_count, 6)

    def test_arena_mobile_link_only_for_lan_and_no_packet_sent(self):
        env = config.settings()
        arena = {"names": ["loom-arena"], "env": env}
        with (
            patch.object(loom.socket, "socket") as udp,
            patch.object(loom.os, "startfile") as browser,
            patch.object(loom, "say") as say,
        ):
            sock = udp.return_value.__enter__.return_value
            sock.getsockname.return_value = ("192.168.1.40", 4321)
            loom.show_web(arena)
            env.update(LOOM_ARENA_HOST="0.0.0.0", LOOM_ARENA_PORT="18791", LOOM_ARENA_URL="http://127.0.0.1:18791")
            loom.show_web({"names": ["weaver"], "env": env})
            udp.assert_not_called()
            loom.show_web(arena)
            sock.connect.assert_called_once_with(("10.255.255.255", 1))
            sock.send.assert_not_called()
            sock.sendto.assert_not_called()
            say.assert_called_with(
                "手机局域网访问  http://192.168.1.40:18791/cloth/  （考场「录真人标准卷」里也能直接扫码）", 36)
            browser.assert_not_called()
            sock.connect.side_effect = OSError()
            say.reset_mock()
            loom.show_web(arena, web=True)
            self.assertIn("没找到局域网地址", say.call_args.args[0])
            self.assertFalse(any("/cloth/" in c.args[0] for c in say.call_args_list))
            browser.assert_called_once_with("http://127.0.0.1:18791/")

    def test_clean_only_targets_owned_processes_and_managed_ports(self):
        env = config.settings()
        stack = str(self.run_dir / "stack.yaml")

        def compose(pid, path, name="process-compose.exe"):
            proc = Mock(pid=pid, info={"name": name})
            proc.cmdline.return_value = [name, "up", "-f", path, "--disable-dotenv"]
            return proc

        orphan = compose(1, stack)
        foreign = [compose(2, stack + ".other"), compose(3, str(self.root / "stack.yaml")),
                   compose(4, stack, "other.exe")]
        external = [Mock(status="LISTEN", laddr=Mock(port=p), pid=p) for p in (8780, 8888)]
        with (
            patch.object(loom.psutil, "process_iter", return_value=[orphan, *foreign]),
            patch.object(loom.psutil, "net_connections", return_value=external),
            patch.object(loom.psutil, "Process") as by_pid,
            patch.object(loom, "say"),
        ):
            loom.clean(env)
            by_pid.assert_not_called()
            orphan.kill.assert_called_once()
            orphan.wait.assert_called_once_with(5)
            for proc in foreign:
                proc.kill.assert_not_called()
        self.assertEqual(set(loom.MANAGED), {
            "LOOM_VIRTUAL", "LOOM_GRBL", "LOOM_GATEWAY", "WEAVER_API", "LOOM_ARENA", "LOOM_COMPOSE",
        })

    def test_clean_preserves_unknown_listener_and_active_session(self):
        env = config.settings()
        with (
            patch.object(loom, "current", return_value={"owner": [1, 1]}) as current,
            patch.object(loom.psutil, "pid_exists", return_value=True),
            patch.object(loom.psutil, "process_iter", return_value=[]) as processes,
            patch.object(loom, "listeners", return_value={(8800, 123)}),
            patch.object(loom.psutil, "Process") as by_pid,
            patch.object(loom, "say"),
        ):
            with self.assertRaisesRegex(RuntimeError, "请先 down"):
                loom.clean(env)
            processes.assert_not_called()
            current.return_value = None
            by_pid.return_value.cmdline.return_value = ["process-compose.exe", "up", "-f", "stack.yaml"]
            with self.assertRaisesRegex(RuntimeError, "已保留"):
                loom.clean(env)
            by_pid.return_value.kill.assert_not_called()

    def test_doctor_checks_only_selected_services_and_ports(self):
        env = config.settings()
        env["LOOM_SERIAL_DEVICE"] = "COM3"
        (self.root / "loom-gateway").mkdir()
        common = {"LOOM_COMPOSE", "LOOM_GATEWAY"}
        virtual = common | {"LOOM_VIRTUAL", "LOOM_GRBL"}
        with (
            patch.object(loom, "REPOS", self.root),
            patch.object(loom, "has_serve", return_value=True) as serve,
            patch.object(loom.sp, "check_output", return_value=b"Version: test"),
            patch.object(loom.sp, "run"),
            patch.object(loom, "validate_service"),
            patch.object(loom, "say") as say,
            patch.object(loom, "listeners", return_value=set()) as listeners,
        ):
            for mode, expected in (
                ("infra", virtual), ("dev", virtual | {"WEAVER_API"}),
                ("core", common | {"WEAVER_API"}), ("arena", virtual | {"LOOM_ARENA"}),
                ("exam", virtual | {"WEAVER_API", "LOOM_ARENA"}),
            ):
                with self.subTest(mode=mode):
                    serve.reset_mock()
                    say.reset_mock()
                    loom.doctor(env, mode)
                    self.assertEqual(set(listeners.call_args.args[1]), expected)
                    self.assertTrue(any("loom-eval.exe" in msg.args[0] and msg.args[1] == 33
                                        for msg in say.call_args_list if len(msg.args) > 1))
                    if mode in ("infra", "arena"):
                        serve.assert_not_called()
                        self.assertNotIn(loom.EXE["weaver"], loom.required_files(mode))
                    if mode == "core":
                        self.assertNotIn(loom.CHROME, loom.required_files(mode))

    def test_preflight_missing_tool_or_manifest_stops_before_launch(self):
        env = config.settings()
        with patch.object(loom, "start_compose") as launch:
            with (
                patch.object(loom, "PC", str(self.root / "absent.exe")),
                self.assertRaisesRegex(RuntimeError, r"absent\.exe.*loom\.ps1 doctor"),
            ):
                loom.up(env, "infra")
            env["LOOM_COG_TWIN_DIR"] = str(self.root / "missing_twin")
            with self.assertRaisesRegex(RuntimeError, r"missing_twin.*manifest\.json.*loom\.ps1 doctor"):
                loom.up(env, "infra")
            launch.assert_not_called()

    def test_stop_only_clears_matching_session_after_ports_release(self):
        state = {"env": config.settings(), "owner": [1, 1], "pc": [2, 2], "names": ["loom-gateway"]}
        loom.STATE.write_text(json.dumps(state), "utf8")
        with (
            patch.object(loom, "matched", return_value=None),
            patch.object(loom, "listeners", return_value={(8760, 222)}) as busy,
            patch.object(loom, "report"),
            patch.object(loom, "say"),
        ):
            with (
                patch.object(loom.time, "monotonic", side_effect=[0, 7]),
                self.assertRaisesRegex(RuntimeError, "仍有监听端口"),
            ):
                loom.stop(state)
            self.assertTrue(loom.STATE.exists())
            busy.return_value = set()
            loom.stop({**state, "owner": [3, 3]})
            self.assertTrue(loom.STATE.exists())
            loom.stop(state)
            self.assertFalse(loom.STATE.exists())

    def test_stop_signal_removed_even_when_shutdown_fails(self):
        name = "loom-gateway"
        stop = self.run_dir / f"{name}.stop"
        spec = {name: {"command": [str(loom.EXE[name])]}}
        (self.run_dir / "commands.json").write_text(json.dumps(spec), "utf8")

        def fail_shutdown(*_):
            stop.touch()
            raise OSError("shutdown")

        with (
            patch.dict(service.os.environ),
            patch.object(service, "isolate"),
            patch.object(service.signal, "signal"),
            patch.object(service.sys, "stdout", Mock()),
            patch.object(service.sys, "stderr", Mock()),
            patch.object(service.sp, "Popen"),
            patch.object(service.threading, "Thread"),
            patch.object(service, "shutdown", side_effect=fail_shutdown),
            self.assertRaisesRegex(OSError, "shutdown"),
        ):
            service.run(name)
        self.assertFalse(stop.exists())

    def test_browser_disables_native_occlusion_once_in_headless_and_headed(self):
        required = (
            "--disable-background-mode",
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-renderer-backgrounding",
            "--disable-features=CalculateNativeWinOcclusion,IntensiveWakeUpThrottling",
        )
        for browser_mode in ("headless", "headed"):
            with self.subTest(browser_mode=browser_mode):
                self.graph("infra", False, LOOM_VIRTUAL_BROWSER=browser_mode)
                browser = json.loads((self.run_dir / "commands.json").read_text("utf8"))[config.SIMULATOR]["browser"]
                for flag in required:
                    self.assertIn(flag, browser)
                feature_flags = [arg for arg in browser if arg.startswith("--disable-features")]
                self.assertEqual(len(feature_flags), 1)
                if browser_mode == "headless":
                    self.assertIn("--headless=new", browser)
                else:
                    self.assertNotIn("--headless=new", browser)

    def test_shutdown_terminates_headless_browser_and_run_closes_stdout(self):
        self.assertEqual(service.close_windows(0), 0)
        child = Mock()
        child.poll.return_value = 0
        browser = Mock(pid=4321)
        browser.poll.return_value = None
        with patch.object(service, "close_windows", return_value=0), patch.object(service, "wait_exit") as wait_exit:
            service.shutdown(child, browser)
            browser.terminate.assert_called_once_with()
            wait_exit.assert_called_once()
        browser.reset_mock()
        with patch.object(service, "close_windows", return_value=1), patch.object(service, "wait_exit") as wait_exit:
            service.shutdown(child, browser)
            browser.terminate.assert_not_called()
            wait_exit.assert_called_once()

        name = "loom-gateway"
        stop = self.run_dir / f"{name}.stop"
        spec = {name: {"command": [str(loom.EXE[name])]}}
        (self.run_dir / "commands.json").write_text(json.dumps(spec), "utf8")
        proc = Mock(returncode=0)
        proc.poll.return_value = 0
        proc.stdout.close.side_effect = OSError("broken pipe")
        with (
            patch.dict(service.os.environ),
            patch.object(service, "isolate"),
            patch.object(service.signal, "signal"),
            patch.object(service.sys, "stdout", Mock()),
            patch.object(service.sys, "stderr", Mock()),
            patch.object(service.sp, "Popen", return_value=proc),
            patch.object(service.threading, "Thread"),
            patch.object(service, "shutdown"),
        ):
            self.assertEqual(service.run(name), 1)
        proc.stdout.close.assert_called_once_with()
        self.assertFalse(stop.exists())

    def test_corrupted_session_and_missing_env_handled_cleanly(self):
        self.env_file.unlink()
        with self.assertRaisesRegex(FileNotFoundError, r"loom\.ps1.*\.env\.example"):
            config.settings()

        with patch.object(loom, "say") as say:
            self.assertIsNone(loom.current())
            say.assert_not_called()
            for raw in (
                "{",
                "not-json",
                "[]",
                "null",
                "{}",
                json.dumps({"pc": [1, 1]}),
                json.dumps({"env": {}, "names": [], "pc": [1, 1]}),
            ):
                with self.subTest(raw=raw):
                    say.reset_mock()
                    loom.STATE.write_text(raw, "utf8")
                    self.assertIsNone(loom.current())
                    say.assert_called_once()
                    self.assertEqual(say.call_args.args[1], 33)

    def test_check_fails_fast_on_negative_exit_code(self):
        env = config.settings()
        state = {"names": [config.SIMULATOR], "env": env}
        with patch.object(loom, "processes") as processes:
            processes.return_value = {config.SIMULATOR: {"is_running": False, "exit_code": -1073741819}}
            with self.assertRaisesRegex(RuntimeError, r"-1073741819"):
                loom.check(state)
            processes.return_value = {config.SIMULATOR: {"is_running": False, "exit_code": 0}}
            self.assertFalse(loom.check(state))

    def test_matched_and_clean_normalize_drive_case_and_slashes(self):
        def mangle(path):
            text = str(path).replace("\\", "/")
            if len(text) >= 2 and text[1] == ":":
                text = (text[0].lower() if text[0].isupper() else text[0].upper()) + text[1:]
            return text

        proc = Mock(pid=101)
        proc.create_time.return_value = 1.0
        proc.cmdline.return_value = [
            "process-compose.exe", "up", "-f", mangle(self.run_dir / "stack.yaml"),
        ]
        with patch.object(loom.psutil, "Process", return_value=proc):
            self.assertIs(loom.matched([101, 1.0], str(self.run_dir / "stack.yaml")), proc)
        proc.cmdline.return_value = ["python.exe", mangle(Path(loom.__file__).resolve())]
        with patch.object(loom.psutil, "Process", return_value=proc):
            self.assertIs(loom.matched([101, 1.0], str(Path(loom.__file__).resolve())), proc)

        env = config.settings()
        orphan_pc = Mock(pid=1, info={"name": "process-compose.exe"})
        orphan_pc.cmdline.return_value = [
            "process-compose.exe", "up", "-f", mangle(self.run_dir / "stack.yaml"), "--disable-dotenv",
        ]
        orphan_gw = Mock(pid=2)
        orphan_gw.name.return_value = "loom-gateway.exe"
        orphan_gw.cmdline.return_value = [
            mangle(loom.EXE["loom-gateway"]), "serve", "--config", mangle(self.run_dir / "loom-gateway.yaml"),
        ]
        orphan_sim = Mock(pid=3)
        orphan_sim.name.return_value = "python.exe"
        orphan_sim.cmdline.return_value = [
            "python.exe", "-B", mangle(loom.VIRTUAL_SERVER), mangle(self.run_dir / f"{config.SIMULATOR}.yaml"),
        ]
        by_pid = {2: orphan_gw, 3: orphan_sim}
        conns = [
            Mock(status="LISTEN", laddr=Mock(port=8760), pid=2),
            Mock(status="LISTEN", laddr=Mock(port=8770), pid=3),
        ]
        with (
            patch.object(loom, "current", return_value=None),
            patch.object(loom.psutil, "process_iter", return_value=[orphan_pc]),
            patch.object(loom.psutil, "net_connections", side_effect=[conns, []]),
            patch.object(loom.psutil, "Process", side_effect=lambda pid: by_pid[pid]),
            patch.object(loom, "say"),
        ):
            loom.clean(env)
        for orphan in (orphan_pc, orphan_gw, orphan_sim):
            orphan.kill.assert_called_once()
            orphan.wait.assert_called_once_with(5)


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
                self.server.paths.append(self.path)
                status, placeholder, data = self.server.replies[self.path]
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
                paths = [f"/api/cameras/{camera}/snapshot.jpg" for camera in ("sentry", "hand")]
                for path in paths:
                    for status, flag, body, expected in (
                        (200, None, b"frame", 0),
                        (200, "0", b"frame", 0),
                        (200, "1", b"\xff\xd8", 1),
                        (200, None, b"", 1),
                        (206, None, b"partial", 1),
                        (302, None, b"redirect", 1),
                        (503, None, b"error", 1),
                    ):
                        with self.subTest(path=path, status=status, flag=flag, body=body):
                            server.paths = []
                            server.replies = dict.fromkeys(paths, (200, None, b"ok"))
                            server.replies[path] = (status, flag, body)
                            result = subprocess.run(
                                [sys.executable, "-B", "-S", probe.__file__, str(server.server_port)],
                                check=False, capture_output=True, timeout=5,
                            )
                            self.assertEqual(result.returncode, expected, result.stderr)
                            self.assertEqual(server.paths, paths[:1] if expected and path == paths[0] else paths)
                            if not expected:
                                self.assertIn(b"sentry#", result.stdout)
                                self.assertIn(b"hand#", result.stdout)
            finally:
                server.shutdown()
                thread.join()
