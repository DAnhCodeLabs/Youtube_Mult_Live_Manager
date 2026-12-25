from __future__ import annotations

import os
import base64
import json
import re
import socket
import subprocess
import sys
import tempfile
import tomllib
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from backend import supervisor, taskctl
from streamnexa_ui.runtime import RuntimePaths, ensure_engine
from streamnexa_ui.client import EngineClient, EngineClientError
from build.window_probe import listener_pid, has_console, process_started, process_tree, wait_process_exit


ROOT = Path(__file__).resolve().parents[1]


class PackagingRuntimeTests(unittest.TestCase):
    def test_new_product_name_keeps_the_identifiers_that_existing_data_depends_on(self):
        # LiveSolis was StreamNexa: a changed label here would make saved keys, tokens, data or the task unreachable.
        from backend import secret_box, supervisor, taskctl, telegram
        from streamnexa_ui import runtime
        self.assertEqual(secret_box.STREAM_KEY_ENTROPY, b"StreamNexa.StreamKey.V1")
        self.assertEqual(telegram.DPAPI_ENTROPY, b"StreamNexa.Telegram.Settings.V1")
        self.assertEqual({supervisor.PRODUCT_DATA_DIRECTORY, runtime.PRODUCT_DATA_DIRECTORY}, {"StreamNexa"})
        self.assertEqual(taskctl.TASK_NAME, "StreamNexaEngine")
        installer = (ROOT / "build/installer.wxs").read_text(encoding="utf-8")
        for kept in ('Id="INSTALLFOLDER" Name="StreamNexa"', 'Id="COMPANYDATADIR" Name="StreamNexa"',
                     "D03A6938-B5F8-4E02-A651-D706083854B0", '<Package Name="LiveSolis"'):
            self.assertIn(kept, installer)
        for asset in re.findall(r"assets.(\w+\.ico)", installer):
            self.assertTrue((ROOT / "build/assets" / asset).is_file(), asset)

    def test_msi_version_and_upgrade_contract_are_release_safe(self) -> None:
        # Version phải tăng sau V1.2.0, đồng bộ với package.json; WiX giữ UpgradeCode và
        # MajorUpgrade để double-click nâng cấp. Không khóa cứng patch khi phát hành hotfix.
        package = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        version = tuple(int(part) for part in package["project"]["version"].split("."))
        wix = (ROOT / "build" / "installer.wxs").read_text(encoding="utf-8")
        self.assertEqual(len(version), 3)
        self.assertGreater(version, (1, 2, 0))
        self.assertIn('UpgradeCode="D03A6938-B5F8-4E02-A651-D706083854B0"', wix)
        self.assertIn("<MajorUpgrade", wix)
        self.assertIn('Scope="perMachine"', wix)

    def test_source_launcher_is_python_only_and_runtime_is_separate(self) -> None:
        import dev
        self.assertEqual(dev.UI, ROOT / ".runtime/qt-python310/pythonw.exe")
        launcher = (ROOT / "run.bat").read_text(encoding="utf-8")
        self.assertIn("dev.py", launcher)
        self.assertIn("pythonw.exe", launcher)
        self.assertFalse((ROOT / "package.json").exists())
        self.assertFalse((ROOT / "electron").exists())
        from devtools.background import task_name, assert_owned, task_xml
        self.assertTrue(task_name(ROOT).startswith("StreamNexaEngine-Dev-"))
        assert_owned(task_xml(ROOT), ROOT)

    def test_existing_listener_is_never_stopped_or_replaced_by_ui_startup(self) -> None:
        with socket.socket() as listener, tempfile.TemporaryDirectory() as temporary:
            listener.bind(("127.0.0.1", 0))
            listener.listen(1)
            paths = RuntimePaths(ROOT, Path(temporary), listener.getsockname()[1], False)
            with patch("streamnexa_ui.runtime.subprocess.Popen") as spawn:
                ensure_engine(paths)
            spawn.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows windowless backend contract")
    def test_missing_windowless_backend_fails_without_console_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in (".venv/Scripts/python.exe", "backend/daemon.py", "bin/ffmpeg.exe"):
                path = root / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.touch()
            with socket.socket() as reserved:
                reserved.bind(("127.0.0.1", 0))
                port = reserved.getsockname()[1]
            with patch("streamnexa_ui.runtime.subprocess.Popen") as spawn:
                with self.assertRaises(EngineClientError) as error:
                    ensure_engine(RuntimePaths(root, root / "data", port, False))
            self.assertEqual(error.exception.code, "ENGINE_RUNTIME_MISSING")
            spawn.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Real Windows process/console lifecycle")
    def test_cold_source_engine_has_no_console_and_survives_launcher_exit(self) -> None:
        with tempfile.TemporaryDirectory(prefix="streamnexa-headless-test-") as temporary:
            data = Path(temporary)
            with socket.socket() as reserved:
                reserved.bind(("127.0.0.1", 0))
                port = reserved.getsockname()[1]
            # Use the real UI interpreter as the short-lived launching parent.
            code = "from pathlib import Path; from streamnexa_ui.runtime import RuntimePaths,ensure_engine; import sys; ensure_engine(RuntimePaths(Path(sys.argv[1]),Path(sys.argv[2]),int(sys.argv[3]),False))"
            environment = {**os.environ, "YTML_TELEGRAM_BOT_TOKEN": "", "YTML_TELEGRAM_CHAT_ID": ""}
            client = EngineClient(data / "engine.token", port=port)
            engine_pid = None
            try:
                subprocess.run([str(ROOT / ".runtime/qt-python310/pythonw.exe"), "-c", code, str(ROOT), str(data), str(port)],
                               cwd=ROOT, env=environment, check=True, timeout=35, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=subprocess.CREATE_NO_WINDOW)
                client.start()
                self.assertTrue(client.wait_ready(10))
                engine_pid = listener_pid(port)
                self.assertFalse(has_console(engine_pid))
                self.assertEqual(client.request("list", timeout=3), {"streams": []})
                self.assertEqual(listener_pid(port), engine_pid)
            finally:
                if client.ready:
                    client.request("shutdown-engine", timeout=3)
                client.close()
                if engine_pid is not None:
                    self.assertTrue(wait_process_exit(engine_pid))

    @unittest.skipUnless(os.name == "nt", "Windows process contract")
    def test_process_tree_ignores_children_of_an_earlier_owner_of_the_pid(self) -> None:
        # A verify run was silently terminated: its long-dead parent's PID had been reused by the smoke.
        child = subprocess.Popen([sys.executable, "-c", "input()"], stdin=subprocess.PIPE,
                                 creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            self.assertIn(child.pid, process_tree(os.getpid()))
            actual = process_started

            def reused_pid(pid: int) -> int | None:
                return actual(child.pid) + 1 if pid == os.getpid() else actual(pid)

            with patch("build.window_probe.process_started", side_effect=reused_pid):
                self.assertEqual(process_tree(os.getpid()), {os.getpid()})
        finally:
            child.communicate(b"\n", timeout=10)

    def test_smoke_terminates_only_owned_processes(self) -> None:
        smoke = (ROOT / "build/smoke_ui.py").read_text(encoding="utf-8")
        self.assertIn('"/PID", str(process.pid)', smoke)
        self.assertNotIn('"/IM"', smoke)
        self.assertIn('probe.bind(("127.0.0.1", 0))', smoke)
        from build.test_artifact import check_msi
        self.assertTrue(callable(check_msi))

    def test_engine_port_rejects_invalid_override(self) -> None:
        with patch.dict(os.environ, {"STREAMNEXA_ENGINE_PORT": "invalid"}):
            self.assertEqual(supervisor.engine_port(), "39765")
        with patch.dict(os.environ, {"STREAMNEXA_ENGINE_PORT": "39865"}):
            self.assertEqual(supervisor.engine_port(), "39865")
        with patch.dict(os.environ, {"STREAMNEXA_ENGINE_PORT": "80"}):
            self.assertEqual(supervisor.engine_port(), "39765")

    def test_legacy_pe_policy_rejects_new_kernel_and_wrong_architecture(self) -> None:
        from build.pe_compat import check_header
        check_header(0x8664, (6, 0), (6, 0), {"GetProcAddress"}, "fixture")
        check_header(0x8664, (10, 0), (10, 0), set(), "pinned bridge", pinned_ucrt_bridge=True)
        with self.assertRaises(RuntimeError):
            check_header(0x8664, (10, 0), (10, 0), {"SetThreadDescription"}, "pinned bridge", pinned_ucrt_bridge=True)
        for machine, version, imports in ((0x14c, (6, 0), set()), (0x8664, (10, 0), set()),
                                          (0x8664, (6, 0), {"SetThreadDescription"})):
            with self.assertRaises(RuntimeError):
                check_header(machine, version, (6, 0), imports, "fixture")

    def test_target_report_never_marks_a_failed_native_smoke_as_passed(self) -> None:
        from build.target_check import check
        with tempfile.TemporaryDirectory() as directory:
            package = Path(directory)
            (package / "build-metadata.json").write_text(json.dumps({"version": "1.5.1"}))
            with patch("build.target_check.windows_identity", return_value={"family": "Windows 11", "x64": True}), \
                 patch("build.target_check.validate_package"), patch("build.target_check.validate_pe_tree", return_value={}), \
                 patch("build.target_check.smoke_ui.main", side_effect=RuntimeError("native start failed")):
                report = check(package)
            self.assertEqual(report["status"], "failed")
            self.assertEqual(report["checks"][-1]["status"], "failed")
            self.assertIn("MSI install/uninstall/upgrade", report["notChecked"])

    def test_legacy_build_uses_vs2022_and_includes_isolated_target_checker(self) -> None:
        from build.build_engine import TARGETS, find_msvc_runtime
        self.assertTrue((find_msvc_runtime() / "vcruntime140.dll").is_file())
        self.assertIn("checker", {target[2] for target in TARGETS})
        for relative in ("build/build_engine.py", "build/build_ui.py"):
            self.assertIn("--msvc=14.3", (ROOT / relative).read_text(encoding="utf-8"))

    def test_task_install_uses_system_boot_trigger_and_restart_policy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            resources = Path(directory)
            supervisor_path = resources / "supervisor" / "streamnexa-supervisor.exe"
            supervisor_path.parent.mkdir()
            supervisor_path.write_bytes(b"test")
            calls: list[list[str]] = []
            captured_xml = ""

            def capture(args: list[str], *, check: bool = True):
                nonlocal captured_xml
                calls.append(args)
                if "/XML" in args:
                    xml_path = Path(args[args.index("/XML") + 1])
                    captured_xml = xml_path.read_text(encoding="utf-16")
                return None

            with patch.object(taskctl, "resource_root", return_value=resources), patch.object(taskctl, "task_is_owned", return_value=False), patch.object(taskctl, "hidden_run", side_effect=capture):
                self.assertEqual(taskctl.install(), 0)

            self.assertEqual(calls[0][0:4], ["schtasks.exe", "/Create", "/TN", "StreamNexaEngine"])
            self.assertEqual(calls[1], ["schtasks.exe", "/Run", "/TN", "StreamNexaEngine"])
            self.assertIn("<BootTrigger>", captured_xml)
            self.assertIn("S-1-5-18", captured_xml)
            self.assertIn("<RestartOnFailure>", captured_xml)
            self.assertIn("streamnexa-supervisor.exe", captured_xml)

            # Parse đúng namespace, khóa contract tương thích Server 2012 R2 và giới hạn
            # unsignedByte của Task Scheduler.
            root = ET.fromstring(captured_xml)
            namespace = {"task": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
            restart_count = root.findtext(".//task:RestartOnFailure/task:Count", namespaces=namespace)
            command = root.findtext(".//task:Actions/task:Exec/task:Command", namespaces=namespace)
            self.assertEqual(root.attrib["version"], "1.2")
            self.assertIsNotNone(restart_count)
            self.assertGreaterEqual(int(restart_count), 1)
            self.assertLessEqual(int(restart_count), 255)
            # Khóa đúng cấu trúc task SYSTEM do Windows xuất: SID không LogonType và Command là path
            # nguyên bản.
            self.assertIsNone(root.find(".//task:Principal/task:LogonType", namespace))
            self.assertEqual(command, str(supervisor_path))

    def test_task_uninstall_stops_only_owned_paths_before_deleting_task(self) -> None:
        calls: list[list[str]] = []
        with patch.object(taskctl, "task_is_owned", return_value=True), \
             patch.object(taskctl, "stop_owned_processes") as stop_owned, \
             patch.object(taskctl, "hidden_run", side_effect=lambda args, check=True: calls.append(args)):
            self.assertEqual(taskctl.uninstall(), 0)
            stop_owned.assert_called_once_with(taskctl.resource_root())
        self.assertEqual(calls[0][0:4], ["schtasks.exe", "/End", "/TN", "StreamNexaEngine"])
        self.assertEqual(calls[1], ["schtasks.exe", "/Delete", "/TN", "StreamNexaEngine", "/F"])
        self.assertFalse(any("/IM" in command for command in calls))

    def test_task_ownership_refuses_foreign_action_and_missing_uninstall_is_noop(self) -> None:
        foreign = taskctl.build_task_xml(Path("C:/other/supervisor.exe"))
        with patch.object(taskctl, "hidden_run", return_value=subprocess.CompletedProcess([], 0, foreign, "")):
            with self.assertRaises(OSError):
                taskctl.task_is_owned(Path("C:/ours/supervisor.exe"))
        with patch.object(taskctl, "task_is_owned", return_value=False), patch.object(taskctl, "hidden_run") as running:
            self.assertEqual(taskctl.uninstall(), 0)
            running.assert_not_called()

    def test_task_ownership_accepts_only_expected_executable_without_arguments(self) -> None:
        expected = Path("C:/ours/supervisor.exe")
        xml = taskctl.build_task_xml(expected)
        with patch.object(taskctl, "hidden_run", return_value=subprocess.CompletedProcess([], 0, xml, "")):
            self.assertTrue(taskctl.task_is_owned(expected))
        with patch.object(taskctl, "hidden_run", return_value=subprocess.CompletedProcess([], 0, xml.encode("utf-16"), b"")):
            self.assertTrue(taskctl.task_is_owned(expected))
        xml = xml.replace("</Exec>", "<Arguments>foreign-config</Arguments></Exec>")
        with patch.object(taskctl, "hidden_run", return_value=subprocess.CompletedProcess([], 0, xml, "")):
            with self.assertRaises(OSError):
                taskctl.task_is_owned(expected)

    def test_package_gate_detects_source_anywhere_and_rejects_browser_payload(self) -> None:
        from build.compat_check import validate_package
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "build-metadata.json").write_text(json.dumps({"ui":"PySide2", "qt":"5.15.2", "pythonUi":"3.10.11"}))
            for folder in (root, *(root / "resources" / name for name in ("engine", "supervisor", "taskctl", "bin"))):
                folder.mkdir(parents=True,exist_ok=True)
                for name in ("ucrtbase.dll", "api-ms-win-crt-runtime-l1-1-0.dll", "api-ms-win-crt-stdio-l1-1-0.dll"):
                    (folder / name).touch()
            for name in ("Qt5Widgets.dll", "qwindows.dll"):
                (root / name).touch()
            (root / "licenses").mkdir(); (root / "licenses/LICENSE").touch()
            validate_package(root)
            for name in ("leak.ts", "leak.py", "leak.map", "app.asar", "QtWebEngine.dll", "electron.exe",
                         "engine.token", "streams.json", "streams.json.bak", "telegram-settings.json"):
                leak = root / "resources" / name
                leak.touch()
                with self.assertRaises(RuntimeError):
                    validate_package(root)
                leak.unlink()

    def test_task_controller_writes_diagnostic_on_schtasks_failure(self) -> None:
        # Bảo đảm chi tiết schtasks được ghi mà vẫn trả lỗi.
        failure = subprocess.CalledProcessError(5, ["schtasks.exe"], stderr="Access denied")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch.dict(os.environ, {"ProgramData": directory}),
            patch.object(sys, "argv", ["taskctl", "install"]),
            patch("backend.taskctl.install", side_effect=failure),
        ):
            self.assertEqual(taskctl.main(), 1)
            content = Path(directory, "StreamNexa", "logs", "installer-taskctl.log").read_text(encoding="utf-8")
            self.assertIn("Access denied", content)


if __name__ == "__main__":
    unittest.main()
