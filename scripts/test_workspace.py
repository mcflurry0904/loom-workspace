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

import android_bridge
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
            (android_bridge, "OWNER", self.run_dir / "android-emulator.json"),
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
        self.assertEqual("magic-cloth" in names, "weaver" in names and env["MAGIC_CLOTH_ENABLED"] == "1")
        if "magic-cloth" in names:
            provider = services["magic-cloth"]
            self.assertEqual(provider["depends_on"], {"weaver": {"condition": "process_healthy"}})
            self.assertEqual(provider["readiness_probe"]["http_get"], {
                "host": "127.0.0.1", "port": int(env["MAGIC_CLOTH_PORT"]), "path": "/health",
            })
            self.assertEqual(provider["working_dir"], str(self.root))
        for key, row in services.items():
            self.assertEqual(row["entrypoint"][3], key)
            self.assertTrue(set(row.get("depends_on", {})).issubset(names))
            readiness = row["readiness_probe"]
            port = env[config.KEYS[key] + "_PORT"]
            if key == android_bridge.NAME:
                self.assertIn("android_bridge.py", readiness["exec"]["command"])
            elif key == config.RENDERER:
                self.assertNotIn("http_get", readiness)
                self.assertEqual(readiness["exec"]["command"], f"python.exe -B -S scripts/probe.py {port}")
            else:
                self.assertEqual(readiness["http_get"]["port"], int(port))
            self.assertIn(f"{key}.stop", row["shutdown"]["command"])
        return services

    def test_legacy_env_and_custom_ports(self):
        lines = self.env_file.read_text("utf8").splitlines()
        self.env_file.write_text(
            "\n".join(line for line in lines if "LOOM_ARENA" not in line and "MAGIC_CLOTH" not in line),
            encoding="utf8",
        )
        env = config.settings()
        self.assertEqual(env["MAGIC_CLOTH_PORT"], "8795")
        self.assertEqual(env["MAGIC_CLOTH_URL"], "http://127.0.0.1:8795")
        self.assertEqual(Path(env["MAGIC_CLOTH_CONFIG"]), config.MAGIC_CLOTH / "config/service.yaml")
        self.assertIn("magic-cloth", self.graph("dev", True))
        self.assertEqual(env["LOOM_ARENA_URL"], "http://127.0.0.1:8791")
        self.assertEqual(env["WEAVER_API_URL"], "http://127.0.0.1:8790")
        with self.env_file.open("a", encoding="utf8") as f:
            f.write(
                "\nLOOM_ARENA_PORT=18791\nLOOM_VIRTUAL_PORT=18770\nLOOM_GATEWAY_PORT=18760\n"
                "MAGIC_CLOTH_PORT=18795\n"
            )
        self.assertEqual(config.settings()["MAGIC_CLOTH_URL"], "http://127.0.0.1:18795")
        services = self.graph("arena", False)
        self.assertEqual(
            set(services), {"virtual-loom-3d", "virtual-renderer", "loom-gateway", "loom-arena"}
        )
        arena = config.read(self.run_dir / "loom-arena.yaml")
        self.assertEqual(arena["arena"]["port"], 18791)
        self.assertEqual(arena["arena"]["host"], "127.0.0.1")
        self.assertEqual(Path(arena["arena"]["db_path"]), self.run_dir / "arena/loom_arena.sqlite3")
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
        original = self.env_file.read_text("utf8")
        for key in ("LOOM_ARENA_PORT", "MAGIC_CLOTH_PORT"):
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, f"{key}.*重复"):
                self.env_file.write_text(original + f"\n{key}=8790\n", "utf8")
                config.settings()

    def test_arena_ui_does_not_apply_weaver_policy(self):
        services = self.graph("arena", True, LOOM_VIRTUAL_BROWSER="headed")
        self.assertNotIn("weaver", services)
        self.assertNotIn("--matrix", services[config.RENDERER]["entrypoint"])
        commands = json.loads((self.run_dir / "commands.json").read_text("utf8"))
        self.assertNotIn("--headless=new", commands[config.RENDERER]["command"])
        self.assertEqual(list(services["loom-arena"]["depends_on"]), ["loom-gateway"])

    def test_existing_stacks(self):
        virtual = {"virtual-loom-3d", "virtual-renderer", "loom-gateway"}
        dev = self.graph("dev", True)
        self.assertEqual(set(dev), virtual | {"weaver", "magic-cloth", "loom-arena"})
        self.assertEqual(dev, self.graph("exam", True))
        self.assertEqual([row["namespace"] for row in dev.values()], ["virtual", "virtual", "core", "app", "app", "app"])
        self.assertIn("--matrix", dev[config.RENDERER]["entrypoint"])
        for name, dependency in ((config.RENDERER, config.SIMULATOR), ("loom-gateway", config.RENDERER),
                                 ("weaver", "loom-gateway")):
            self.assertEqual(dev[name]["depends_on"], {dependency: {"condition": "process_healthy"}})
        self.assertEqual(set(self.graph("infra", False)), virtual)
        self.assertEqual(set(self.graph("dev", False)), virtual)
        self.assertEqual(
            set(self.graph("core", True, LOOM_SERIAL_DEVICE="COM3")),
            {"loom-gateway", "weaver", "magic-cloth"},
        )

    def test_dev_standby_is_explicit_and_auto_run_requires_switch(self):
        with self.env_file.open("a", encoding="utf8") as f:
            f.write("\nWEAVER_AUTOSTART=1\nLOOM_GATEWAY_PORT=18760\n")
        with patch.dict(loom.os.environ, WEAVER_AUTOSTART="1"):
            for flag in (False, True):
                with self.subTest(auto_run=flag), patch.object(loom, "up") as up:
                    loom.main(["up", "--auto-run"] if flag else ["up"])
                    env, mode = up.call_args.args
                    self.assertEqual(mode, "dev")
                    self.assertEqual(env["WEAVER_AUTOSTART"], str(int(flag)))
                    with (patch.object(loom, "has_serve", return_value=True),
                          patch.object(loom, "listeners", return_value=set()),
                          patch.object(loom, "validate_service"), patch.object(loom, "say")):
                        loom.prepare(env, mode, False, True)
                    launch, names = json.loads((self.run_dir / "launch.json").read_text("utf8"))
                    self.assertEqual(launch["WEAVER_AUTOSTART"], str(int(flag)))
                    self.assertIn("loom-arena", names)
                    self.assertIn("magic-cloth", names)
                    self.assertNotIn(android_bridge.NAME, names)
                    self.assertIs(config.read(self.run_dir / "weaver.yaml")["scheduler"]["autostart"], flag)
                    self.assertEqual(config.read(self.run_dir / "loom-arena.yaml")["gateway"]["base_url"],
                                     "http://127.0.0.1:18760")

    def test_android_defaults_and_slot_wiring_from_legacy_env(self):
        self.env_file.write_text("\n".join(line for line in self.env_file.read_text("utf8").splitlines()
                                            if not line.startswith(("ANDROID_", "MAGIC_CLOTH_"))), "utf8")
        env = config.settings(android=True)
        self.assertEqual(env["ANDROID_SDK_ROOT"], r"C:\Android\Sdk")
        self.assertEqual(env["ANDROID_AVD_NAME"], "magic_cloth_api35")
        self.assertEqual(env["ANDROID_ADB_SERIAL"], "emulator-5554")
        self.assertEqual(env["ANDROID_GRPC_URL"], "grpc://127.0.0.1:8554")
        self.assertEqual(env["ANDROID_BRIDGE_SLOT"], "phone_01")
        self.assertEqual(Path(env["MAGIC_CLOTH_APK_PATH"]), self.root.parent / "magic-cloth/workspace/builds/magic-cloth-x86_64.apk")
        for slot in ("phone_01", "phone_08", None):
            with self.subTest(slot=slot):
                graph = self.graph("dev", True, LOOM_ANDROID="1" if slot else "0",
                                   ANDROID_BRIDGE_SLOT=slot or "phone_01")
                commands = json.loads((self.run_dir / "commands.json").read_text("utf8"))
                if slot:
                    self.assertEqual(graph[config.SIMULATOR]["depends_on"],
                                     {android_bridge.NAME: {"condition": "process_healthy"}})
                    args = commands[android_bridge.NAME]["command"]
                    for flag in ("-no-window", "-no-audio", "-no-boot-anim", "-grpc-use-token"):
                        self.assertIn(flag, args)
                    for key, val in (("-port", "5554"), ("-avd", "magic_cloth_api35"), ("-grpc", "8554")):
                        self.assertEqual(args[args.index(key) + 1], val)
                else:
                    self.assertNotIn("depends_on", graph[config.SIMULATOR])
                    self.assertNotIn(android_bridge.NAME, commands)
                stage = config.read(self.run_dir / "virtual-loom-3d.yaml")["slots"]
                cloth = config.read(self.run_dir / "magic-cloth.yaml")["slot_bindings"]
                self.assertEqual(len(stage), 8)
                for phone in stage:
                    key = phone["slot_id"]
                    if key == slot:
                        self.assertEqual(phone["adapter_type"], "android_emulator")
                        self.assertEqual(phone["adapter_target"], "grpc://127.0.0.1:8554")
                        self.assertEqual(phone["adb_serial"], "emulator-5554")
                        self.assertEqual(cloth[key], {"backend": "adb", "serial": "emulator-5554",
                                                      "package": "com.magiccloth.host"})
                    else:
                        self.assertEqual(phone.get("adapter_type", "web_mock"), "web_mock")
                        self.assertEqual(cloth[key], {"backend": "mock"})

    def test_android_custom_slot_ports_and_invalid_settings(self):
        source = self.env_file.read_text("utf8")
        self.env_file.write_text(source + "\nANDROID_GRPC_PORT=18554\nANDROID_ADB_SERIAL=emulator-5556\n", "utf8")
        with patch.object(loom, "doctor") as doctor:
            loom.main(["doctor", "--android", "--android-slot", "phone_02"])
            env, mode = doctor.call_args.args
        config.render(env, mode, True)
        slot = config.read(self.run_dir / "virtual-loom-3d.yaml")["slots"][1]
        self.assertEqual(slot["adapter_target"], "grpc://127.0.0.1:18554")
        self.assertEqual(android_bridge.validate(env), 5556)
        self.assertEqual(config.read(self.run_dir / "magic-cloth.yaml")["slot_bindings"]["phone_02"]["serial"],
                         "emulator-5556")
        for setting in ("ANDROID_GRPC_PORT=8791", "ANDROID_GRPC_PORT=5555", "ANDROID_ADB_SERIAL=emulator-5555",
                        "ANDROID_ADB_SERIAL=usb-device", "LOOM_GATEWAY_PORT=5554"):
            self.env_file.write_text(source + "\n" + setting, "utf8")
            with self.subTest(setting=setting), self.assertRaises(ValueError):
                config.settings(android=True)
        with self.assertRaisesRegex(ValueError, "没有机位"):
            config.render({**env, "ANDROID_BRIDGE_SLOT": "phone_99"}, "dev", True)

    def test_android_doctor_checks_sdk_avd_apk_and_port_without_starting_adb(self):
        env = config.settings(android=True)
        env.update(ANDROID_SDK_ROOT=str(self.root), MAGIC_CLOTH_APK_PATH=str(self.root / "missing.apk"))
        with (
            patch.object(android_bridge, "_tool", return_value=Mock(returncode=0, stdout="other")) as tool,
            patch.object(android_bridge, "_listeners", return_value=set()) as ports,
            patch.object(loom.psutil, "process_iter", return_value=[]),
            patch.object(loom, "has_serve", return_value=True),
            patch.object(sys, "stdout", new_callable=io.StringIO) as out,
        ):
            for rel in ("emulator/emulator.exe", "platform-tools/adb.exe"):
                path = self.root / rel
                with self.assertRaisesRegex(RuntimeError, path.name):
                    loom.select_services(env, "dev")
                path.parent.mkdir()
                path.touch()
            with self.assertRaisesRegex(RuntimeError, "ANDROID_AVD_NAME"):
                loom.select_services(env, "dev")
            tool.return_value.stdout = "magic_cloth_api35\n"
            self.assertEqual(loom.select_services(env, "dev"), ("dev", True))
            self.assertIn("MAGIC_CLOTH_APK_PATH", out.getvalue())
            ports.return_value = {(8554, 44)}
            with self.assertRaisesRegex(RuntimeError, "8554.*不会接管"):
                loom.select_services(env, "exam")
            self.assertTrue(all(c.args[0][-1] == "-list-avds" for c in tool.call_args_list))

    def test_android_install_only_after_boot_and_only_if_missing(self):
        env = config.settings(android=True)
        apk = self.root / "my app.apk"
        env["MAGIC_CLOTH_APK_PATH"] = str(apk)
        proc = Mock()
        with (
            patch.object(android_bridge, "_owns_ports", return_value=True) as own,
            patch.object(android_bridge, "_adb") as adb,
            patch.object(android_bridge.time, "sleep"),
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            booting = Mock(returncode=0, stdout="0")
            ready = Mock(returncode=0, stdout="1")
            installed = Mock(returncode=0, stdout="package:/data/app/base.apk")
            missing = Mock(returncode=1, stdout="", stderr="")
            adb.side_effect = [ready, missing]
            with self.assertRaisesRegex(RuntimeError, "MAGIC_CLOTH_APK_PATH"):
                android_bridge._prepare_device(env, proc, lambda: False)
            apk.write_bytes(b"v1")
            v1_hash = android_bridge._apk_sha256(apk)
            stamp = {"val": ""}
            has_pkg = {"val": False}
            boot_checks = {"n": 0}
            installs = []

            def fake_adb(_env, *args, **_kw):
                if args[:2] == ("shell", "getprop"):
                    boot_checks["n"] += 1
                    return booting if boot_checks["n"] == 1 else ready
                if args[:3] == ("shell", "pm", "path"):
                    return installed if has_pkg["val"] else missing
                if args[:2] == ("shell", "cat"):
                    return Mock(returncode=0, stdout=stamp["val"], stderr="")
                if args[0] == "install":
                    installs.append(args)
                    has_pkg["val"] = True
                    return Mock(returncode=0, stdout="Success", stderr="")
                if args[0] == "shell" and "printf" in args[1]:
                    stamp["val"] = args[1].split("'%'s ", 1)[-1].split()[0] if "'%'s " in args[1] else args[1].split()[2]
                    return Mock(returncode=0, stdout="", stderr="")
                return Mock(returncode=1, stdout="", stderr="")

            adb.reset_mock()
            adb.side_effect = fake_adb
            for _ in range(2):
                android_bridge._prepare_device(env, proc, lambda: False)
            self.assertEqual(stamp["val"], v1_hash)
            self.assertEqual(installs, [("install", "-r", "-d", str(apk))])
            # 本地 APK 内容更新后必须自动覆盖安装。
            apk.write_bytes(b"v2-new-cloths")
            v2_hash = android_bridge._apk_sha256(apk)
            android_bridge._prepare_device(env, proc, lambda: False)
            self.assertEqual(stamp["val"], v2_hash)
            self.assertEqual(len(installs), 2)
            own.return_value = False
            adb.reset_mock()
            adb.side_effect = None
            self.assertFalse(android_bridge._booted(env, proc))
            android_bridge._shutdown(env, proc)
            adb.assert_not_called()

    def test_android_status_checks_device_package_and_grpc_ownership(self):
        env = config.settings(android=True)
        state = {"env": env, "names": [android_bridge.NAME]}
        self.assertIn("ANDROID_GRPC", loom.keys(state["names"]))
        rows = {android_bridge.NAME: {"is_running": True, "is_ready": "Ready", "pid": 42}}
        parent = Mock(pid=42)
        parent.children.return_value = [Mock(pid=43)]
        with (
            patch.object(loom, "processes", return_value=rows),
            patch.object(android_bridge, "_owner", return_value=parent),
            patch.object(android_bridge, "_listeners", return_value={(5554, 43), (8554, 99)}) as ports,
            patch.object(android_bridge, "_adb") as adb,
            patch.object(sys, "stdout", new_callable=io.StringIO) as out,
        ):
            self.assertFalse(loom.check(state))
            adb.assert_not_called()
            ports.return_value = {(5554, 43), (8554, 43)}
            adb.side_effect = [Mock(returncode=0, stdout="0"), Mock(returncode=0, stdout="1"),
                               Mock(returncode=0, stdout="package:/data/app/base.apk")]
            self.assertFalse(loom.check(state))
            self.assertTrue(loom.check(state, display=True))
            self.assertRegex(out.getvalue(), r"android-emulator.*8554.*Ready.*OK.*emulator-5554.*phone_01")

    def test_android_clean_requires_exact_owner_and_preserves_external_listener(self):
        env = config.settings(android=True)
        args = android_bridge.command(env)
        owner = Mock(pid=42)
        owner.cmdline.return_value = args
        owner.exe.return_value = args[0]
        owner.create_time.return_value = 12
        child = Mock(pid=43)
        child.name.return_value = "qemu-system-x86_64-headless.exe"
        owner.children.return_value = [child]
        android_bridge.OWNER.write_text("[42, 11]", "utf8")
        with (
            patch.object(loom, "current", return_value=None),
            patch.object(loom.psutil, "process_iter", return_value=[]),
            patch.object(loom.psutil, "Process", return_value=owner),
            patch.object(loom, "listeners", return_value={(8554, 42)}) as busy,
            patch.object(loom, "report"),
            patch.object(android_bridge, "_listeners", return_value={(5554, 43), (8554, 43)}),
            patch.object(android_bridge, "_adb") as adb,
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            with self.assertRaisesRegex(RuntimeError, "已保留"):
                loom.clean(env)
            owner.kill.assert_not_called()
            child.kill.assert_not_called()
            adb.assert_not_called()
            owner.create_time.return_value = 11
            busy.return_value = set()
            loom.clean(env)
            adb.assert_called_once_with(env, "emu", "kill", timeout=4)
            child.kill.assert_called_once()
            owner.kill.assert_called_once()
            self.assertFalse(android_bridge.OWNER.exists())

    def test_workspace_probe_checks_live_standby_and_reports_entrances(self):
        env = config.settings()
        names = ["weaver", "loom-arena"]
        state = {"env": env, "names": names}
        rows = {name: {"is_running": True, "is_ready": "Ready"} for name in names}
        weaver = {"healthy": True, "standby": True, "auto_cruise_enabled": False}
        responses = {env["WEAVER_API_URL"] + "/health": weaver, env["LOOM_ARENA_URL"] + "/health": {"status": "ok"}}
        with (
            patch.object(loom, "processes", return_value=rows),
            patch.object(loom, "request", side_effect=responses.__getitem__),
            patch.object(loom.sp, "run", return_value=Mock(returncode=0)) as run,
            patch.object(sys, "stdout", new_callable=io.StringIO) as out,
        ):
            self.assertTrue(loom.check(state, show_ready=True))
            loom.show_web({"env": env, "names": [*names, config.SIMULATOR]})
            for text in ("全栈已静默待命，等待你的指令", "8790/", "8791/", "8770/"):
                self.assertIn(text, out.getvalue())
            with self.assertRaises(SystemExit) as rc:
                loom.probe(state, [])
            self.assertEqual(rc.exception.code, 0)
            run.assert_called_once()
            run.reset_mock()
            for busy in ({"standby": False}, {"auto_cruise_enabled": True}, {"breaker": "OPEN"}):
                with patch.dict(weaver, busy), self.assertRaisesRegex(RuntimeError, "待命"):
                    loom.probe(state, [])
            run.assert_not_called()

    def test_cloth_config_and_catalog_do_not_move_with_runtime(self):
        source = self.root / "my slots.yaml"
        slots = {"phone_01": {"backend": "adb", "serial": "emulator-5554"}}
        config.save(source, {"host": "0.0.0.0", "port": 1, "base_url": "http://stale",
                             "weaver_url": None, "slot_bindings": slots, "default_backend": None})
        original = source.read_bytes()
        with self.env_file.open("a", encoding="utf8") as f:
            f.write("\nMAGIC_CLOTH_CONFIG=my slots.yaml\nWEAVER_API_PORT=18790\nMAGIC_CLOTH_PORT=18795\n")
        self.graph("dev", True)
        path = self.run_dir / "magic-cloth.yaml"
        cfg = config.read(path)
        self.assertEqual(cfg, {"host": "127.0.0.1", "port": 18795, "base_url": "http://127.0.0.1:18795",
                               "weaver_url": "http://127.0.0.1:18790", "slot_bindings": slots,
                               "default_backend": None})
        self.assertEqual(config.read(self.run_dir / "weaver.yaml")["api"]["port"], 18790)
        self.assertEqual(source.read_bytes(), original)
        spec = json.loads((self.run_dir / "commands.json").read_text("utf8"))["magic-cloth"]
        self.assertEqual(spec["cwd"], str(config.REPOS / "magic-cloth"))
        self.assertEqual(spec["command"], [
            str(config.MAGIC_CLOTH / "pipeline/.venv/Scripts/python.exe"),
            "-B", "-m", "service", "serve", "--config", str(path),
        ])
        # The real provider loads service/catalog.yaml and checks app/src/cloths
        # before lifespan. This neither touches a device nor registers with Weaver.
        loom.validate_service("magic-cloth", path)
        del cfg["slot_bindings"]["phone_01"]["serial"]
        config.save(path, cfg)
        with self.assertRaisesRegex(RuntimeError, "magic-cloth.*校验失败"):
            loom.validate_service("magic-cloth", path)

    def test_cloth_optional_when_disabled_or_weaver_unavailable(self):
        with self.env_file.open("a", encoding="utf8") as f:
            f.write("\nMAGIC_CLOTH_CONFIG=missing.yaml\n")
        env = config.settings()
        with patch.object(loom, "has_serve", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "魔法布.*missing.yaml.*MAGIC_CLOTH_ENABLED=0"):
                loom.select_services(env, "dev")
            self.assertEqual(loom.select_services(env, "infra"), ("infra", False))
            self.assertEqual(loom.select_services(env, "arena"), ("arena", False))
            env["MAGIC_CLOTH_ENABLED"] = "0"
            self.assertEqual(loom.select_services(env, "dev"), ("dev", True))
        self.assertEqual(set(self.graph("dev", True, MAGIC_CLOTH_ENABLED="0")),
                         {config.SIMULATOR, config.RENDERER, "loom-gateway", "weaver", "loom-arena"})
        self.assertFalse((self.run_dir / "magic-cloth.yaml").exists())

    def test_cloth_environment_does_not_override_rendered_endpoints_or_slots(self):
        expected = {"MAGIC_CLOTH_PORT": "18795", "MAGIC_CLOTH_URL": "http://127.0.0.1:18795",
                    "WEAVER_API_URL": "http://127.0.0.1:18790"}
        stale = {"MAGIC_CLOTH_HOST": "0.0.0.0", "MAGIC_CLOTH_BASE_URL": "http://old",
                 "MAGIC_CLOTH_WEAVER_URL": "http://old", "MAGIC_CLOTH_SLOT_BINDINGS": "{}"}
        with patch.dict(service.os.environ, {**expected, **stale}):
            child = service.cloth_environment()
            self.assertEqual({k: child[k] for k in expected}, expected)
            self.assertTrue(stale.keys().isdisjoint(child))
            self.assertNotIn("MAGIC_CLOTH_PORT", service.cloth_environment(validate=True))

    def test_renderer_uses_same_port_as_3d_backend(self):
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
        browser = commands[config.RENDERER]["command"]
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
            # One browser tab even though all three URLs are printed.
            loom.show_web({"names": [config.SIMULATOR, "loom-gateway", "weaver", "loom-arena"], "env": env}, web=True)
            browser.assert_called_once_with(env["WEAVER_API_URL"] + "/")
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

    def test_exam_alias_runs_standby_weaver_and_real_gateway_arena(self):
        services = self.graph("exam", True)
        self.assertEqual(list(services), [config.SIMULATOR, config.RENDERER, "loom-gateway",
                                         "weaver", "magic-cloth", "loom-arena"])
        self.assertIn("--matrix", services[config.RENDERER]["entrypoint"])
        self.assertEqual(services["loom-arena"]["depends_on"], {"loom-gateway": {"condition": "process_healthy"}})
        self.assertEqual(services["loom-arena"]["namespace"], "app")
        self.assertIn("weaver.stop", services["weaver"]["shutdown"]["command"])
        self.assertEqual(services["weaver"]["readiness_probe"]["http_get"]["port"], 8790)
        self.assertNotIn("&id", (self.run_dir / "stack.yaml").read_text("utf8"))
        env = config.settings()
        arena = config.read(self.run_dir / "loom-arena.yaml")
        self.assertEqual(arena["gateway"], {"base_url": env["LOOM_GATEWAY_URL"]})
        self.assertEqual(arena["probe"]["mode"], "gateway")
        self.assertEqual(arena["arena"]["port"], 8791)
        self.assertEqual(Path(arena["arena"]["artifacts_dir"]), self.run_dir / "arena/artifacts")
        self.assertEqual(arena["virtual_stage"]["ws_base_url"], "ws://127.0.0.1:8770")
        self.assertEqual(len(arena["probe"]["slots"]), 8)
        weaver = config.read(self.run_dir / "weaver.yaml")
        self.assertEqual(weaver["gateway_url"], env["LOOM_GATEWAY_URL"])
        self.assertIs(weaver["scheduler"]["autostart"], False)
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
            self.assertIn("up -Web", say.call_args.args[0])
            say.reset_mock()
            loom.report({(8791, 3)})
            self.assertEqual(say.call_count, 1)
            self.assertIn("elevated.exe", say.call_args.args[0])
            self.assertNotIn("unknown", say.call_args.args[0])

    def test_cloth_doctor_checks_files_config_and_busy_port(self):
        env = config.settings()
        env["LOOM_SERIAL_DEVICE"] = "COM3"
        env["MAGIC_CLOTH_PORT"] = "18795"
        env["MAGIC_CLOTH_URL"] = "http://127.0.0.1:18795"
        busy = Mock(status="LISTEN", laddr=Mock(port=18795), pid=42)
        with (
            patch.object(loom, "has_serve", return_value=True),
            patch.object(loom, "required_files", return_value=[]),
            patch.object(loom.sp, "check_output", return_value=b"Version: test"),
            patch.object(loom.sp, "run"),
            patch.object(loom, "check_manifest"),
            patch.object(loom, "validate_service") as validate,
            patch.object(loom.psutil, "net_connections", return_value=[busy]),
            patch.object(loom, "say"),
            patch.object(loom, "report") as report,
        ):
            for mode in ("dev", "exam", "core"):
                with self.subTest(mode=mode):
                    validate.reset_mock()
                    with self.assertRaisesRegex(RuntimeError, "端口冲突"):
                        loom.doctor(env, mode)
                    report.assert_called_with({(18795, 42)})
                    self.assertIn(("magic-cloth", "magic-cloth.yaml"),
                                  [(c.args[0], c.args[1].name) for c in validate.call_args_list])
            with patch.dict(loom.EXE, {"magic-cloth": self.root / "missing-python.exe"}):
                with self.assertRaisesRegex(RuntimeError, "魔法布.*missing-python.exe"):
                    loom.doctor(env, "dev")
                for mode in ("arena", "infra"):
                    loom.doctor(env, mode)
                    report.assert_called_with(set())

    def test_cloth_health_reports_registration_without_blocking_ready(self):
        env = config.settings()
        state = {"env": env, "names": ["magic-cloth"]}
        row = {"is_running": True, "is_ready": "Ready", "pid": 42}
        info = {"status": "ok", "cloth_count": 4, "weaver_registered": False}
        url = "http://127.0.0.1:8795/health"
        with (
            patch.object(loom, "processes", return_value={"magic-cloth": row}),
            patch.object(loom, "request", return_value=info) as request,
            patch.object(sys, "stdout", new_callable=io.StringIO) as out,
        ):
            self.assertTrue(loom.check(state, show_ready=True))
            request.assert_called_once_with(url)
            self.assertIn("OK (4 cloths, registering)", out.getvalue())
            info["weaver_registered"] = True
            self.assertTrue(loom.check(state, display=True))
            self.assertRegex(out.getvalue(), r"magic-cloth.*8795/health.*Ready.*OK \(4 cloths, registered\)")
            info["status"] = "error"
            self.assertFalse(loom.check(state))
            row["is_ready"] = "Pending"
            info["status"] = "ok"
            self.assertFalse(loom.check(state))

    def test_exam_mode_needs_weaver_serve(self):
        env = config.settings()
        with patch.object(loom, "has_serve", return_value=False), patch.object(loom, "say"):
            for mode in ("dev", "exam"):
                self.assertEqual(loom.select_services(env, mode), ("arena", False))
        with patch.object(loom, "has_serve", return_value=True):
            self.assertEqual(loom.select_services(env, "exam"), ("exam", True))
        self.assertIn(loom.EXE["weaver"], loom.required_files("exam"))
        self.assertIn(loom.EXE["loom-arena"], loom.required_files("exam"))
        self.assertEqual(loom.URL_PATHS["loom-arena"], "/")

    def test_probe_requires_ready_arena(self):
        with patch.object(loom.sp, "run") as run, patch.object(loom, "check") as check:
            for state, hint in (
                (None, "考场还没开"),
                ({"names": ["weaver"]}, "考场还没开"),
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
            (good + "\nMAGIC_CLOTH_URL=http://127.0.0.1:1", "MAGIC_CLOTH_URL 应为"),
            (good + "\nMAGIC_CLOTH_ENABLED=maybe", "MAGIC_CLOTH_ENABLED"),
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
                         ["probe", "--actions-per-slot", "0"], ["up", "--we"], ["up", "core", "--android"],
                         ["doctor", "infra", "--android"], ["up", "--android-slot", "phone_02"],
                         ["up", "arena", "--auto-run"], ["status", "--android"]):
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
        state = {"owner": [123, 1], "names": ["loom-arena"]}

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

    def test_detached_timeout_prints_health_table_before_log_and_stop(self):
        supervisor = Mock(pid=123)
        supervisor.poll.return_value = None
        env = config.settings()
        state = {"owner": [123, 1], "names": ["loom-gateway", "weaver"], "env": env}
        rows = {
            "loom-gateway": {"is_running": True, "is_ready": "Ready"},
            "weaver": {"is_running": True, "is_ready": "Pending"},
        }
        replies = {
            env["LOOM_GATEWAY_URL"] + "/health": {"status": "ok"},
            env["WEAVER_API_URL"] + "/health": {"healthy": False, "breaker": "OPEN", "reason": "storage unavailable"},
        }
        (self.run_dir / "stack.log").write_text("GET /health 200 OK\n", "utf8")

        before_stop = []
        with (
            patch.object(loom, "prepare"),
            patch.object(loom, "start_background", return_value=supervisor),
            patch.object(loom, "current", return_value=state),
            patch.object(loom.time, "monotonic", side_effect=[0, 0, 241]),
            patch.object(loom, "processes", return_value=rows),
            patch.object(loom, "request", side_effect=replies.__getitem__),
            patch.object(sys, "stdout", new_callable=io.StringIO) as out,
            patch.object(loom, "stop", side_effect=lambda _: before_stop.append(out.getvalue())) as stop,
            self.assertRaisesRegex(RuntimeError, "后台启动超时"),
        ):
            loom.up(env, "dev", detached=True)
        stop.assert_called_once_with(state)
        table, log_line, _ = before_stop[0].partition("GET /health 200 OK")
        self.assertTrue(log_line)
        self.assertRegex(table, r"SERVICE.*PROBE.*HTTP")
        self.assertRegex(table, r"loom-gateway.*Ready.*OK")
        self.assertRegex(table, r"weaver.*Pending.*/health.*healthy.*storage unavailable")

    def test_detached_log_and_stop_errors_preserve_startup_failure(self):
        supervisor = Mock(pid=123)
        supervisor.poll.return_value = None
        state = {"owner": [123, 1]}
        failure = RuntimeError("weaver 已退出，退出码 17")
        with (
            patch.object(loom, "prepare"),
            patch.object(loom, "start_background", return_value=supervisor),
            patch.object(loom, "current", return_value=state),
            patch.object(loom, "wait_ready", side_effect=failure),
            patch.object(loom, "log_tail", side_effect=OSError("log unavailable")) as tail,
            patch.object(loom, "stop", side_effect=PermissionError("session locked")) as stop,
            patch.object(sys, "stdout", new_callable=io.StringIO) as out,
            self.assertRaises(RuntimeError) as caught,
        ):
            loom.up({}, "dev", detached=True)
        self.assertIs(caught.exception, failure)
        self.assertIn("log unavailable", out.getvalue())
        self.assertIn("session locked", out.getvalue())
        tail.assert_called_once_with()
        stop.assert_called_once_with(state)
        supervisor.kill.assert_not_called()

    def test_detached_supervisor_cleanup_timeout_preserves_session_timeout(self):
        supervisor = Mock()
        supervisor.poll.return_value = None
        supervisor.wait.side_effect = subprocess.TimeoutExpired("supervisor", 5)
        with (
            patch.object(loom, "prepare"),
            patch.object(loom, "start_background", return_value=supervisor),
            patch.object(loom.time, "monotonic", side_effect=[0, 21]),
            patch.object(loom, "log_tail"),
            patch.object(loom, "say"),
            self.assertRaisesRegex(RuntimeError, r"后台启动超时，未生成 .*session\.json"),
        ):
            loom.up({}, "infra", detached=True)
        supervisor.kill.assert_called_once_with()
        supervisor.wait.assert_called_once_with(5)

    def test_check_weaver_breaker_warns_without_blocking_readiness(self):
        env = config.settings()
        state = {"names": ["weaver"], "env": env}
        rows = {"weaver": {"is_running": True, "is_ready": "Ready", "pid": 123}}
        for breaker in ("OPEN", "HALF_OPEN", "CLOSED", None):
            info = {"healthy": True}
            if breaker is not None:
                info["breaker"] = breaker
            with (
                self.subTest(breaker=breaker),
                patch.object(loom, "processes", return_value=rows),
                patch.object(loom, "request", return_value=info) as get,
                patch.object(loom, "say") as say,
            ):
                self.assertTrue(loom.check(state, show_ready=True))
                get.assert_called_once_with(env["WEAVER_API_URL"] + "/health")
                header, row, *hints = say.call_args_list
                self.assertIn("HTTP", header.args[0])
                if breaker in ("CLOSED", None):
                    self.assertTrue(row.args[0].endswith("OK"))
                    self.assertFalse(hints)
                else:
                    self.assertRegex(row.args[0], r"weaver.*OK.*熔断已锁.*网页复位")
                    self.assertEqual(len(hints), 1)
                    message, color = hints[0].args
                    self.assertEqual(color, 33)
                    self.assertRegex(message, r"急停.*告警.*熔断锁")
                    self.assertRegex(message, r"Weaver 网页.*确认安全.*手动复位")

    def test_check_collects_once_and_only_prints_complete_table_on_startup(self):
        env = config.settings()
        names = [config.SIMULATOR, config.RENDERER, "loom-gateway"]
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
            self.assertEqual(say.call_count, 4)
            get.side_effect = TimeoutError("late")
            self.assertFalse(loom.check(state, display=True))
            self.assertEqual(say.call_count, 8)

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
            "LOOM_VIRTUAL", "LOOM_GRBL", "LOOM_GATEWAY", "WEAVER_API", "MAGIC_CLOTH", "LOOM_ARENA", "LOOM_COMPOSE",
            "ANDROID_GRPC",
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
        weaver = {"WEAVER_API", "MAGIC_CLOTH"}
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
                ("infra", virtual), ("dev", virtual | weaver | {"LOOM_ARENA"}),
                ("core", common | weaver), ("arena", virtual | {"LOOM_ARENA"}),
                ("exam", virtual | weaver | {"LOOM_ARENA"}),
            ):
                with self.subTest(mode=mode):
                    serve.reset_mock()
                    say.reset_mock()
                    loom.doctor(env, mode)
                    self.assertEqual(set(listeners.call_args.args[1]), expected)
                    self.assertFalse(any("loom-eval" in str(msg.args[0]).lower()
                                         for msg in say.call_args_list if msg.args))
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

    def test_stop_waits_for_renderer_helpers_after_ports_release(self):
        state = {"env": config.settings(), "owner": [1, 1], "pc": [2, 2],
                 "names": [config.SIMULATOR, config.RENDERER]}
        pc, child = Mock(pid=2), Mock(pid=3)
        pc.children.return_value = [child]
        child.is_running.side_effect = [True, False]
        with (
            patch.object(loom, "matched", side_effect=[pc, None]),
            patch.object(loom, "listeners", return_value=set()),
            patch.object(loom.time, "sleep") as sleep,
            patch.object(loom, "say"),
        ):
            loom.stop(state)
        pc.children.assert_called_once_with(recursive=True)
        sleep.assert_called_once_with(.2)
        child.kill.assert_not_called()

    def test_stop_only_clears_matching_session_after_ports_release(self):
        state = {"env": config.settings(), "owner": [1, 1], "pc": [2, 2],
                 "names": ["loom-gateway", "weaver", "magic-cloth"]}
        loom.STATE.write_text(json.dumps(state), "utf8")
        with (
            patch.object(loom, "matched", return_value=None),
            patch.object(loom, "listeners", return_value={(8760, 222), (8795, 333)}) as busy,
            patch.object(loom, "report"),
            patch.object(loom, "say"),
        ):
            with (
                patch.object(loom.time, "monotonic", side_effect=[0, 7]),
                self.assertRaisesRegex(RuntimeError, "仍有监听端口"),
            ):
                loom.stop(state)
            self.assertIn("MAGIC_CLOTH", busy.call_args.args[1])
            self.assertTrue(loom.STATE.exists())
            busy.return_value = set()
            loom.stop({**state, "owner": [3, 3]})
            self.assertTrue(loom.STATE.exists())
            loom.stop(state)
            self.assertFalse(loom.STATE.exists())

    def test_clear_session_retries_until_windows_handle_closes(self):
        state = {"owner": [1, 1], "pc": [2, 2]}
        for raw in (json.dumps(state), "{"):
            with self.subTest(raw=raw):
                loom.STATE.write_text(raw, "utf8")
                with (
                    loom.STATE.open("rb") as held,
                    patch.object(loom.time, "sleep", side_effect=lambda _: held.close()) as sleep,
                ):
                    loom.clear_session(state)
                sleep.assert_called_once_with(.05)
                self.assertFalse(loom.STATE.exists())

    def test_clear_session_preserves_replacement_during_retry(self):
        state = {"owner": [1, 1], "pc": [2, 2]}
        replacement = {**state, "pc": [3, 3]}
        loom.STATE.write_text(json.dumps(state), "utf8")

        def replace_session(_):
            held.close()
            loom.STATE.write_text(json.dumps(replacement), "utf8")

        with loom.STATE.open("rb") as held, patch.object(loom.time, "sleep", side_effect=replace_session):
            loom.clear_session(state)
        self.assertEqual(json.loads(loom.STATE.read_text("utf8")), replacement)

    def test_clear_session_gives_up_if_file_stays_locked(self):
        state = {"owner": [1, 1], "pc": [2, 2]}
        loom.STATE.write_text(json.dumps(state), "utf8")
        with (
            loom.STATE.open("rb"),
            patch.object(loom.time, "sleep") as sleep,
            patch.object(loom, "say") as say,
        ):
            loom.clear_session(state)
        self.assertEqual(sleep.call_args_list, [call(.05)] * 5)
        self.assertTrue(loom.STATE.exists())
        say.assert_called_once()
        self.assertIn("session.json", say.call_args.args[0])

    def test_stop_signal_removed_even_when_shutdown_fails(self):
        name = "loom-gateway"
        stop = self.run_dir / f"{name}.stop"
        spec = {name: {"command": [str(loom.EXE[name])]}}
        (self.run_dir / "commands.json").write_text(json.dumps(spec), "utf8")

        def fail_shutdown(*_, **kwargs):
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
                browser = json.loads((self.run_dir / "commands.json").read_text("utf8"))[config.RENDERER]["command"]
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
            service.shutdown(browser, True)
            browser.terminate.assert_called_once_with()
            wait_exit.assert_called_once()
        browser.reset_mock()
        with patch.object(service, "close_windows", return_value=1), patch.object(service, "wait_exit") as wait_exit:
            service.shutdown(browser, True)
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
            patch.object(service.threading, "Thread") as thread_cls,
            patch.object(service, "shutdown"),
        ):
            thread_cls.return_value.is_alive.return_value = False
            self.assertEqual(service.run(name), 1)
        proc.stdout.close.assert_called_once_with()
        self.assertFalse(stop.exists())

        hanging = Mock(pid=9999)
        hanging.wait.side_effect = [service.sp.TimeoutExpired("weaver", 1), 0]
        service.wait_exit(hanging, 1)
        hanging.kill.assert_called_once_with()
        self.assertEqual(hanging.wait.call_args_list, [((1,), {}), ((2,), {})])

    def test_exam_mode_injects_arena_url_and_dev_omits_it(self):
        self.graph("exam", True)
        exam_weaver = config.read(self.run_dir / "weaver.yaml")
        self.assertEqual(exam_weaver.get("arena_url"), "http://127.0.0.1:8791")
        self.graph("dev", True)
        dev_weaver = config.read(self.run_dir / "weaver.yaml")
        self.assertNotIn("arena_url", dev_weaver)

    def test_dev_mode_inherits_llm_and_brain_and_allows_env_override(self):
        base_llm = {
            "providers": {
                "primary": {
                    "protocol": "openai_compatible",
                    "base_url": "https://base.invalid/v1",
                    "api_key_env": "MY_LLM_KEY",
                }
            },
            "models": {
                "main": {
                    "provider": "primary",
                    "model": "base-model",
                    "capabilities": {"vision": True, "tools": True, "structured_output": "json_object"},
                }
            },
            "routing": {"router": ["main"], "planner": ["main"], "vision": ["main"]},
        }
        base_brain = {"heartbeat_s": 30.0, "max_inspect_rounds": 1}
        real_read = config.read

        def fake_read(path):
            data = real_read(path)
            if Path(path) == config.WEAVER / "config/weaver.yaml":
                data = dict(data, llm=base_llm, brain=base_brain)
            elif Path(path) == config.WEAVER / "config/presets/virtual.yaml":
                data = {k: v for k, v in data.items() if k not in ("llm", "brain")}
            return data

        with patch.object(config, "read", side_effect=fake_read):
            self.graph("dev", True)
        inherited = config.read(self.run_dir / "weaver.yaml")
        self.assertEqual(inherited["llm"], base_llm)
        self.assertEqual(inherited["brain"], base_brain)

        with (
            patch.object(config, "read", side_effect=fake_read),
            patch.dict(
                config.os.environ,
                {
                    "WEAVER_LLM_BASE_URL": "https://override.invalid/v1",
                    "WEAVER_LLM_MODEL": "override-model",
                    "WEAVER_LLM_API_KEY_ENV": "OVERRIDE_KEY",
                    "WEAVER_LLM_VISION": "1",
                    "OVERRIDE_KEY": "secret-should-not-be-written",
                },
                clear=False,
            ),
        ):
            self.graph("dev", True)
        overridden = config.read(self.run_dir / "weaver.yaml")
        self.assertEqual(overridden["llm"]["providers"]["default"]["base_url"], "https://override.invalid/v1")
        self.assertEqual(overridden["llm"]["providers"]["default"]["api_key_env"], "OVERRIDE_KEY")
        self.assertEqual(overridden["llm"]["models"]["default"]["model"], "override-model")
        self.assertNotIn("secret-should-not-be-written", (self.run_dir / "weaver.yaml").read_text("utf8"))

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

    def test_clean_only_owns_this_workspaces_cloth_listener(self):
        self.graph("dev", True)
        env = config.settings()
        args = json.loads((self.run_dir / "commands.json").read_text("utf8"))["magic-cloth"]["command"]
        self.assertIn("MAGIC_CLOTH", loom.MANAGED)
        self.assertIn("MAGIC_CLOTH", loom.keys(["weaver", "magic-cloth"]))
        for cmd, owned in (
            (args, True),
            ([*args[:-1], str(config.MAGIC_CLOTH / "config/service.yaml")], False),
            ([str(self.root / "python.exe"), *args[1:]], False),
            ([*args[:3], "other", *args[4:]], False),
            ([*args[:1], *args[-3:]], False),
        ):
            proc = Mock(pid=42)
            proc.name.return_value = "python.exe"
            proc.cmdline.return_value = cmd
            conn = Mock(status="LISTEN", laddr=Mock(port=8795), pid=42)
            with (
                self.subTest(cmd=cmd),
                patch.object(loom, "current", return_value=None),
                patch.object(loom.psutil, "process_iter", return_value=[]),
                patch.object(loom.psutil, "net_connections", side_effect=[[conn], [] if owned else [conn]]),
                patch.object(loom.psutil, "Process", return_value=proc),
                patch.object(loom, "say"),
            ):
                if owned:
                    loom.clean(env)
                    proc.kill.assert_called_once()
                    proc.wait.assert_called_once_with(5)
                else:
                    with self.assertRaisesRegex(RuntimeError, "已保留"):
                        loom.clean(env)
                    proc.kill.assert_not_called()

    def test_run_skips_stdout_close_when_reader_still_alive(self):
        name = "loom-gateway"
        stop = self.run_dir / f"{name}.stop"
        spec = {name: {"command": [str(loom.EXE[name])]}}
        (self.run_dir / "commands.json").write_text(json.dumps(spec), "utf8")
        proc = Mock(returncode=0)
        proc.poll.return_value = 0
        with (
            patch.dict(service.os.environ),
            patch.object(service, "isolate"),
            patch.object(service.signal, "signal"),
            patch.object(service.sys, "stdout", Mock()),
            patch.object(service.sys, "stderr", Mock()),
            patch.object(service.sp, "Popen", return_value=proc),
            patch.object(service.threading, "Thread") as thread_cls,
            patch.object(service, "shutdown"),
        ):
            thread_cls.return_value.is_alive.return_value = True
            self.assertEqual(service.run(name), 1)
        proc.stdout.close.assert_not_called()
        self.assertFalse(stop.exists())

    def test_stop_uses_short_grace_when_compose_port_not_listening(self):
        env = config.settings()
        state = {"env": env, "owner": [1, 1], "pc": [2, 2], "names": ["weaver"]}
        pc = Mock(pid=2)
        pc.children.return_value = []
        pc.is_running.return_value = True
        pc.wait.side_effect = [loom.psutil.TimeoutExpired(2), 0]
        with (
            patch.object(loom, "matched", side_effect=[pc, None]),
            patch.object(loom, "listeners", return_value=set()),
            patch.object(loom, "request") as request,
            patch.object(loom, "say"),
        ):
            loom.stop(state)
        request.assert_not_called()
        self.assertLessEqual(pc.wait.call_args_list[0].args[0], 2.0)
        pc.kill.assert_called_once_with()

    def test_stop_foreground_ctrl_c_timeout_stops_service_children_before_listeners(self):
        env = config.settings()
        my_pid = loom.os.getpid()
        state = {"env": env, "owner": [my_pid, 1], "pc": [2, 2], "names": ["weaver"]}
        pc = Mock(pid=2)
        pc.is_running.return_value = True
        pc.wait.side_effect = [loom.psutil.TimeoutExpired(2), 0]
        svc_proc = Mock(pid=99)
        svc_proc.is_running.side_effect = [True, True, False, False]
        svc_proc.cmdline.return_value = ["python.exe", "-B", str(Path(loom.__file__).with_name("service.py")), "weaver"]
        pc.children.return_value = [svc_proc]
        owner = Mock(pid=my_pid)
        events = []

        def fake_listeners(_env, keys_arg=None):
            if keys_arg == ["LOOM_COMPOSE"]:
                return {(8800, 2)}
            events.append(("listeners", svc_proc.is_running.call_count))
            return set()

        with (
            patch.object(loom, "matched", side_effect=[pc, owner]),
            patch.object(loom, "listeners", side_effect=fake_listeners),
            patch.object(loom, "request", side_effect=OSError("stop failed")),
            patch.object(loom.time, "sleep", side_effect=lambda _: events.append(("sleep", (self.run_dir / "weaver.stop").exists()))),
            patch.object(loom, "say"),
        ):
            loom.stop(state)
        pc.kill.assert_called_once_with()
        self.assertEqual(events, [("sleep", True), ("listeners", 3)])

    def test_android_prepare_device_handles_timeouts_and_stamp_errors(self):
        env = config.settings(android=True)
        apk = self.root / "app.apk"
        apk.write_bytes(b"v1")
        env["MAGIC_CLOTH_APK_PATH"] = str(apk)
        proc = Mock()
        proc.is_running.return_value = True
        with (
            patch.object(android_bridge, "_owns_ports", return_value=True),
            patch.object(android_bridge, "_adb") as adb,
            patch.object(sys, "stdout", new_callable=io.StringIO) as out,
        ):
            adb.side_effect = [
                Mock(returncode=0, stdout="1"),
                Mock(returncode=0, stdout="package:/data/app/base.apk"),
                subprocess.TimeoutExpired("adb", 5),
                Mock(returncode=0, stdout="Success", stderr=""),
                Mock(returncode=0, stdout="package:/data/app/base.apk"),
                subprocess.TimeoutExpired("adb", 5),
            ]
            android_bridge._prepare_device(env, proc, lambda: False)
            self.assertEqual(adb.call_args_list[3].args[:4], (env, "install", "-r", "-d"))
            self.assertIn("超时", out.getvalue())

            adb.reset_mock()
            adb.side_effect = [
                Mock(returncode=0, stdout="1"),
                Mock(returncode=1, stdout="", stderr=""),
                Mock(returncode=0, stdout="Success", stderr=""),
                Mock(returncode=0, stdout="package:/data/app/base.apk"),
                Mock(returncode=1, stdout="", stderr="read-only"),
            ]
            android_bridge._prepare_device(env, proc, lambda: False)
            self.assertIn("read-only", out.getvalue())

            adb.reset_mock()
            adb.side_effect = [
                Mock(returncode=0, stdout="1"),
                Mock(returncode=1, stdout="", stderr=""),
                Mock(returncode=0, stdout="Success", stderr=""),
                subprocess.TimeoutExpired("adb", 3),
            ]
            with self.assertRaisesRegex(RuntimeError, "魔法布安装失败"):
                android_bridge._prepare_device(env, proc, lambda: False)

    def test_android_run_kills_process_on_early_stop_when_shutdown_fails(self):
        env = config.settings(android=True)
        args = android_bridge.command(env)
        child = Mock()
        child.poll.side_effect = [None, None]
        proc = Mock(pid=55)
        proc.create_time.return_value = 99.0
        proc.wait.side_effect = [android_bridge.psutil.TimeoutExpired(3), 0]
        with (
            patch.object(android_bridge, "_check_free"),
            patch.object(android_bridge.sp, "Popen", return_value=child),
            patch.object(android_bridge.threading, "Thread") as thread_cls,
            patch.object(android_bridge.psutil, "Process", return_value=proc),
            patch.object(android_bridge, "_shutdown") as shutdown,
        ):
            thread_cls.return_value.is_alive.return_value = False
            rc = android_bridge.run(env, args, lambda: True)
        self.assertEqual(rc, 0)
        shutdown.assert_called_once_with(env, proc)
        proc.terminate.assert_called_once_with()
        proc.kill.assert_called_once_with()
        child.stdout.close.assert_called_once_with()

    def test_android_clean_cleans_orphan_qemu_without_owner(self):
        env = config.settings(android=True)
        orphan = Mock(pid=77, info={"name": "qemu-system-x86_64-headless.exe"})
        orphan.cmdline.return_value = ["qemu-system", "-avd", "magic_cloth_api35", "-grpc", "8554"]
        orphan.is_running.return_value = True
        other = Mock(pid=88, info={"name": "qemu-system-x86_64.exe"})
        other.cmdline.return_value = ["qemu-system", "-avd", "other_avd", "-grpc", "8554"]
        with (
            patch.object(android_bridge, "_owner", return_value=None),
            patch.object(android_bridge.psutil, "process_iter", return_value=[orphan, other]),
            patch.object(sys, "stdout", new_callable=io.StringIO),
        ):
            android_bridge.clean(env)
        orphan.kill.assert_called_once_with()
        orphan.wait.assert_called_once_with(5)
        other.kill.assert_not_called()

    def test_llm_api_key_env_and_runtime_json_secret_protection(self):
        base = self.env_file.read_text("utf8")
        for bad_line in (
            "WEAVER_LLM_API_KEY=sk-secret-123",
            "VOLCENGINE_API_KEY=ark-secret-456",
            "CUSTOM_SECRET=xyz",
            "HF_TOKEN_FOR_CODEX=hf_123",
            "WEAVER_LLM_API_KEY_ENV=sk-not-an-env-name",
        ):
            with self.subTest(bad_line=bad_line), self.assertRaises(ValueError):
                self.env_file.write_text(base + "\n" + bad_line + "\n", "utf8")
                config.settings()

        self.env_file.write_text(base + "\nUNRELATED_NOTE=hello\n", "utf8")
        env = config.settings()
        with (
            patch.dict(config.os.environ, {"WEAVER_LLM_BASE_URL": "https://x.invalid/v1", "WEAVER_LLM_MODEL": "m",
                                           "WEAVER_LLM_API_KEY_ENV": "sk-bad"}),
            self.assertRaisesRegex(ValueError, "WEAVER_LLM_API_KEY_ENV"),
        ):
            config.render(env, "dev", True)

        with (
            patch.object(loom, "has_serve", return_value=True),
            patch.object(loom, "listeners", return_value=set()),
            patch.object(loom, "validate_service"),
            patch.object(loom, "say"),
        ):
            loom.prepare(env, "dev", False, False)
        launch, _ = json.loads((self.run_dir / "launch.json").read_text("utf8"))
        self.assertNotIn("UNRELATED_NOTE", launch)
        state = {"env": launch, "owner": [1, 1], "pc": [2, 2], "names": ["weaver"]}
        loom.STATE.write_text(json.dumps(state), "utf8")
        loom.clear_session(state)
        self.assertFalse(loom.STATE.exists())
        self.assertFalse((self.run_dir / "launch.json").exists())

    def test_no_proxy_merges_existing_and_chromium_disables_proxy(self):
        self.assertEqual(loom.merge_no_proxy("10.0.0.1, localhost"), "10.0.0.1,localhost,127.0.0.1,::1")
        with (
            patch.dict(loom.os.environ, {"NO_PROXY": "corp.local,127.0.0.1"}, clear=False),
            patch.object(loom, "doctor"),
        ):
            loom.main(["doctor", "infra"])
            self.assertEqual(loom.os.environ["NO_PROXY"], "corp.local,127.0.0.1,localhost,::1")
        self.graph("infra", False)
        browser = json.loads((self.run_dir / "commands.json").read_text("utf8"))[config.RENDERER]["command"]
        self.assertIn("--no-proxy-server", browser)

    def test_virtual_camera_fps_falls_back_to_process_env(self):
        with patch.dict(config.os.environ, {"LOOM_VIRTUAL_CAMERA_FPS": "12"}, clear=False):
            env = config.settings()
            self.assertEqual(env["LOOM_VIRTUAL_CAMERA_FPS"], "12")
            config.render(env, "dev", True)
        rack = config.read(self.run_dir / "virtual-loom-3d.yaml")
        self.assertEqual(rack["cameras"]["sentry"]["fps"], 12)
        self.assertEqual(rack["cameras"]["hand"]["fps"], 12)
        with (
            patch.dict(config.os.environ, {"LOOM_VIRTUAL_CAMERA_FPS": "999"}, clear=False),
            self.assertRaisesRegex(ValueError, "LOOM_VIRTUAL_CAMERA_FPS"),
        ):
            config.settings()

    def test_arena_config_injects_weaver_url_only_when_weaver_active(self):
        env = config.settings()
        for mode, serve, expected in (
            ("dev", True, env["WEAVER_API_URL"]),
            ("exam", True, env["WEAVER_API_URL"]),
            ("arena", False, None),
            ("arena", True, None),
        ):
            with self.subTest(mode=mode, serve=serve):
                self.graph(mode, serve)
                arena = config.read(self.run_dir / "loom-arena.yaml")
                self.assertEqual(arena.get("weaver_url"), expected)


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

    def test_android_probe_requires_selected_slot_serial_endpoint_and_frame(self):
        env = {"ANDROID_GRPC_URL": "grpc://127.0.0.1:8554", "ANDROID_ADB_SERIAL": "emulator-5554",
               "ANDROID_BRIDGE_SLOT": "phone_01"}
        good = {"slot_id": "phone_01", "adapter_type": "android_emulator", "adapter_connected": True,
                "adapter_target": env["ANDROID_GRPC_URL"], "adb_serial": env["ANDROID_ADB_SERIAL"]}
        with patch.object(probe, "get") as get:
            get.return_value = ({}, json.dumps([good]))
            self.assertIn("phone_01", probe.android_screen(8770, env))
            get.assert_called_once_with(8770, "/api/slots")
            for field in good:
                get.return_value = ({}, json.dumps([{**good, field: None}]))
                with self.subTest(field=field), self.assertRaises(ValueError):
                    probe.android_screen(8770, env)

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
