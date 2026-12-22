from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import socket
import tempfile
import threading
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
import zipfile

import dev
from build.metadata import ROOT
from build.test_artifact import check_msi
from devtools import background
from devtools.windows import verify_psf_signature, validate_task_xml


class PythonOperationsTests(unittest.TestCase):
    def test_native_task_query_distinguishes_missing_from_access_failure(self):
        self.assertIsNone(background.query("StreamNexa-validation-absent-51e26005"))
        with patch("comtypes.client.CreateObject", side_effect=PermissionError("denied")), patch.object(background, "hidden_run") as run:
            with self.assertRaises(PermissionError): background.control("uninstall", ROOT)
            run.assert_not_called()

    def test_task_xml_is_accepted_by_windows_without_registration(self):
        root = (ROOT / "source path & tiếng Việt").resolve()
        xml = background.task_xml(root)
        background.assert_owned(xml, root)
        validate_task_xml(xml)
        tree = ET.fromstring(xml)
        self.assertEqual(tree.attrib["version"], "1.2")
        self.assertEqual(len(tree.findall("./{*}Triggers/*")), 2)
        self.assertNotEqual(background.task_name(root), background.task_name(ROOT))

    def test_foreign_or_changed_task_action_is_refused_before_mutation(self):
        root = ROOT.resolve()
        xml = background.task_xml(root).replace("-m devtools.background", "-m foreign.application")
        with patch.object(background, "query", return_value=xml), \
             patch("ctypes.windll.shell32.IsUserAnAdmin", return_value=1), patch.object(background, "hidden_run") as run:
            with self.assertRaises(RuntimeError):
                background.control("uninstall", root)
            run.assert_not_called()

    def test_owned_task_install_and_uninstall_keep_exact_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            for name in (".venv/Scripts/pythonw.exe", "backend/daemon.py", "bin/ffmpeg.exe"):
                path = root / name;path.parent.mkdir(parents=True, exist_ok=True);path.touch()
            with patch.object(background, "query", return_value=None), patch.object(background, "hidden_run") as run, \
                 patch("ctypes.windll.shell32.IsUserAnAdmin", return_value=1):
                background.control("install", root)
                self.assertEqual(run.call_args_list[-1].args[0], ["schtasks.exe", "/Run", "/TN", background.task_name(root)])
                self.assertEqual(run.call_args_list[0].args[0][1:4], ["/Create", "/TN", background.task_name(root)])
            with patch.object(background, "query", side_effect=[background.task_xml(root), None]), \
                 patch.object(background, "hidden_run") as run, patch("ctypes.windll.shell32.IsUserAnAdmin", return_value=1):
                background.control("uninstall", root)
                self.assertEqual(run.call_args_list[-1].args[0], ["schtasks.exe", "/Delete", "/TN", background.task_name(root), "/F"])

    def test_signature_accepts_actual_pinned_psf_runtime_and_rejects_unsigned(self):
        verify_psf_signature(ROOT / ".runtime/qt-python310/python.exe")
        with tempfile.TemporaryDirectory() as temporary:
            invalid = Path(temporary) / "unsigned.exe"
            invalid.write_bytes(b"not a signed executable")
            with self.assertRaises(RuntimeError): verify_psf_signature(invalid)

    def test_launcher_missing_runtime_fails_before_spawning(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(dev, "UI", Path(temporary) / "missing.exe"), \
             patch.object(dev.subprocess, "run") as run:
            with self.assertRaises(RuntimeError): dev.launch([])
            run.assert_not_called()

    def test_msi_gate_rejects_version_mismatch_and_modified_payload(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "fixture.msi";path.write_bytes(b"fixture payload")
            path.with_suffix(".msi.sha256").write_text(hashlib.sha256(path.read_bytes()).hexdigest(), encoding="utf-8")
            with patch("build.test_artifact.msi_property", side_effect=["1.5.1", "StreamNexa"]): check_msi(path, "1.5.1")
            with patch("build.test_artifact.msi_property", return_value="old"):
                with self.assertRaises(RuntimeError): check_msi(path, "1.5.1")
            path.write_bytes(b"modified payload")
            with patch("build.test_artifact.msi_property", side_effect=["1.5.1", "StreamNexa"]):
                with self.assertRaises(RuntimeError): check_msi(path, "1.5.1")

    def test_native_runtime_inventory_needs_no_shell(self):
        from backend.taskctl import runtime_process_ids
        with patch("backend.taskctl.hidden_run", side_effect=AssertionError("No shell process inventory")):
            self.assertTrue(all(type(pid) is int and pid > 0 for pid in runtime_process_ids()))


class ProjectLocalRuntimeTests(unittest.TestCase):
    def test_backend_venv_is_based_on_the_pinned_project_runtime(self):
        from build.private_runtime import BACKEND, RUNTIME_ROOT
        self.assertTrue(BACKEND.directory.resolve().is_relative_to(RUNTIME_ROOT.resolve()))
        self.assertTrue(dev.venv_is_healthy())
        verify_psf_signature(BACKEND.python)
        verify_psf_signature(BACKEND.pythonw)

    def test_venv_with_missing_or_foreign_base_is_detected_for_rebuild(self):
        with tempfile.TemporaryDirectory() as temporary:
            venv = Path(temporary) / ".venv"
            for name in ("Scripts/python.exe", "Scripts/pythonw.exe"):
                path = venv / name;path.parent.mkdir(parents=True, exist_ok=True);path.touch()
            missing = Path(temporary) / "Programs/Python312"
            (venv / "pyvenv.cfg").write_text(f"home = {missing}\nversion = 3.12.10\n", encoding="utf-8")
            self.assertFalse(dev.venv_is_healthy(venv, expected_home=missing))
            missing.mkdir(parents=True);(missing / "python.exe").touch()
            self.assertTrue(dev.venv_is_healthy(venv, expected_home=missing))
            self.assertFalse(dev.venv_is_healthy(venv))  # outside the project runtime
            (venv / "pyvenv.cfg").unlink()
            self.assertFalse(dev.venv_is_healthy(venv, expected_home=missing))

    def test_runtime_archive_checksum_is_enforced_before_extraction(self):
        from build import private_runtime
        with tempfile.TemporaryDirectory() as temporary:
            runtime = private_runtime.PrivateRuntime("0.0.0", "0" * 64, Path(temporary) / "runtime")
            archive = Path(temporary) / "python-0.0.0.nupkg"
            archive.write_bytes(b"tampered")
            with patch.object(private_runtime.PrivateRuntime, "archive", archive), \
                 patch("urllib.request.urlopen", side_effect=AssertionError("must not download over a present archive")):
                with patch.object(private_runtime, "_download"), self.assertRaises(RuntimeError):
                    private_runtime.ensure_runtime(runtime)
            self.assertFalse(runtime.directory.exists())

    def test_tool_caches_stay_inside_the_project(self):
        from build.private_runtime import ROOT as PROJECT, local_environment
        environment = local_environment({})
        for name in ("PIP_CACHE_DIR", "NUITKA_CACHE_DIR", "NUGET_PACKAGES", "DOTNET_CLI_HOME", "WIX_EXTENSIONS",
                     "TEMP", "TMP", "TMPDIR", "NUGET_HTTP_CACHE_PATH", "NUGET_PLUGINS_CACHE_PATH", "NUGET_SCRATCH"):
            self.assertTrue(Path(environment[name]).resolve().is_relative_to(PROJECT.resolve()), name)

    def test_msi_build_uses_only_the_project_local_wix(self):
        from build.build_msi import find_wix
        source = (ROOT / "build/build_msi.py").read_text(encoding="utf-8")
        self.assertNotIn("Path.home()", source)
        try:
            self.assertTrue(find_wix().resolve().is_relative_to(ROOT.resolve()))
        except RuntimeError:
            pass  # packaging tools not prepared on this checkout

    def test_audit_cache_is_passed_explicitly_to_every_pip_audit_run(self):
        source = (ROOT / "manage.py").read_text(encoding="utf-8")
        audits = [line for line in source.splitlines() if '"pip_audit"' in line]
        self.assertEqual(len(audits), 2)
        self.assertTrue(all("--cache-dir" in line for line in audits), audits)

    def fake_engine(self, status: str = "Ready", jobs: tuple = (), revision: str = "old", allow: bool = True):
        """One-connection stand-in for the daemon handshake; returns (port, received messages)."""
        listener = socket.create_server(("127.0.0.1", 0))
        received = []

        def serve():
            while True:
                try:
                    connection, _ = listener.accept()
                except OSError:
                    return
                with connection, connection.makefile("rwb") as channel:
                    line = channel.readline()
                    if not line:
                        continue  # a bare port probe
                    received.append(json.loads(line))
                    for event, payload in (("ready", {"sourceRevision": revision, "allowShutdown": allow}),
                                           ("state", {"streams": [{"status": "Ready"}, {"status": status}]}),
                                           ("drive-job-state", {"jobs": list(jobs)})):
                        channel.write((json.dumps({"event": event, "payload": payload}) + "\n").encode())
                    channel.flush()
                    if request := channel.readline():
                        received.append(json.loads(request))
                        listener.close()  # stops listening, as the real engine does
                        channel.write(b'{"id": 1, "ok": true, "result": null}\n')
                        channel.flush()
                        return

        threading.Thread(target=serve, daemon=True).start()
        self.addCleanup(listener.close)
        return listener.getsockname()[1], received

    def test_only_an_idle_engine_with_old_code_is_replaced(self):
        with tempfile.TemporaryDirectory() as temporary:
            token = Path(temporary) / "engine.token"
            token.write_text("t" * 48, encoding="utf-8")
            cases = [({}, "replaced"), ({"status": "Ended"}, "replaced"), ({"revision": "new"}, "current"),
                     ({"allow": False}, "unavailable"), ({"jobs": ({"clientId": "x"},)}, "busy")]
            cases += [({"status": status}, "busy") for status in ("Live", "Waiting", "Retrying", "Stopping", "Finalizing", "Future")]
            for options, expected in cases:
                with self.subTest(**options):
                    port, received = self.fake_engine(**options)
                    self.assertEqual(dev.replace_idle_engine("new", port, token), expected)
                    sent = [message.get("command") for message in received[1:]]
                    self.assertEqual(sent, ["shutdown-engine"] if expected == "replaced" else [])
            port, _received = self.fake_engine()
            self.assertEqual(dev.replace_idle_engine("new", port, Path(temporary) / "missing"), "unavailable")
            with socket.socket() as closed:
                closed.bind(("127.0.0.1", 0))
                self.assertEqual(dev.replace_idle_engine("new", closed.getsockname()[1], token), "not running")

    def test_launch_runs_the_ui_with_project_temp_and_caches(self):
        with patch.object(dev.subprocess, "run") as run, patch.object(dev, "migrate_legacy_layout", return_value=[]), \
             patch.object(dev, "replace_idle_engine", return_value="current"):
            run.return_value.returncode = 0
            dev.launch([])
        environment = run.call_args.kwargs["env"]
        for name in ("TEMP", "TMP", "PIP_CACHE_DIR"):
            self.assertTrue(Path(environment[name]).resolve().is_relative_to(ROOT.resolve()), name)

    def test_development_ui_confines_temp_to_the_project(self):
        # Qt (PySide2) lives in the UI runtime; this runs there and checks the real QSettings paths.
        ui = ROOT / ".runtime/qt-python310/python.exe"
        if not ui.is_file():
            self.skipTest("UI runtime not prepared")
        script = (
            "import os, tempfile; from pathlib import Path\n"
            "from PySide2.QtCore import QCoreApplication, QStandardPaths\n"
            "app = QCoreApplication([])\n"
            "from streamnexa_ui.runtime import RuntimePaths, confine_to_project, project_local\n"
            "root = Path.cwd().resolve()\n"
            "before = os.environ.get('TEMP')\n"
            "assert confine_to_project(RuntimePaths(root, root / 'data', 39767, True)) is None and not project_local()\n"
            "assert os.environ.get('TEMP') == before\n"
            "temp = confine_to_project(RuntimePaths(root, root / 'data', 39767, False))\n"
            "assert project_local()\n"
            "for value in (temp, tempfile.gettempdir(), QStandardPaths.writableLocation(QStandardPaths.TempLocation)):\n"
            "    assert Path(value).resolve().is_relative_to(root), value\n"
            "print('CONFINED')\n"
        )
        import subprocess
        result = subprocess.run([str(ui), "-c", script], cwd=ROOT, capture_output=True, text=True, timeout=60,
                                env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
        self.assertIn("CONFINED", result.stdout, result.stderr[-1500:])

    def test_launcher_repairs_runtime_without_system_python(self):
        launcher = (ROOT / "run.bat").read_text(encoding="utf-8")
        self.assertNotIn("py -3", launcher)
        self.assertIn('-c "import encodings"', launcher)
        self.assertIn(".runtime\\backend-python312\\python.exe", launcher)
        from build.private_runtime import BACKEND
        self.assertIn(BACKEND.sha256, launcher)
        self.assertIn("-I dev.py check", launcher)  # an incomplete or outdated install is repaired, not launched
        self.assertNotIn(b"\n", (ROOT / "run.bat").read_bytes().replace(b"\r\n", b""))  # cmd misreads LF-only labels



class FirstInstallTests(unittest.TestCase):
    """What run.bat relies on after a fresh clone or a git pull."""

    def ready_checkout(self, root: Path):
        from build import private_runtime
        runtime = private_runtime.PrivateRuntime("3.10.11", "0" * 64, root / "ui")
        for path in (runtime.pythonw, root / "ui/Lib/site-packages/PySide2/QtWidgets.pyd", root / "bin/ffmpeg.exe",
                     root / "bin/ffprobe.exe"):
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x")
        state = root / "setup-state.json"
        state.write_text(json.dumps({"fingerprint": dev.setup_fingerprint()}), encoding="utf-8")
        return patch.multiple(dev, BIN=root / "bin", SETUP_STATE=state, venv_is_healthy=lambda: True), \
            patch.object(private_runtime, "UI", runtime)

    def test_check_names_each_missing_part_and_interrupted_setup(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            paths, runtime = self.ready_checkout(root)
            with paths, runtime:
                self.assertEqual(dev.missing_parts(), [])
                (root / "bin/ffprobe.exe").write_bytes(b"")
                self.assertEqual(dev.missing_parts(), ["FFmpeg"])
                (root / "ui/Lib/site-packages/PySide2/QtWidgets.pyd").unlink()
                self.assertEqual(dev.missing_parts(), ["Python UI / PySide2", "FFmpeg"])
                for state in ("", "[]", '{"fingerprint": "older"}'):
                    (root / "setup-state.json").write_text(state, encoding="utf-8")
                    self.assertIn("libraries", dev.missing_parts())
                (root / "setup-state.json").unlink()  # setup stopped half-way
                self.assertIn("libraries", dev.missing_parts())
                with patch.object(dev, "venv_is_healthy", lambda: False):
                    self.assertIn("Python backend", dev.missing_parts())

    def test_new_library_requires_setup_but_a_version_bump_does_not(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("pyproject.toml", "requirements-ui.txt", "build/private_runtime.py", "build/private_ffmpeg.py"):
                (root / name).parent.mkdir(parents=True, exist_ok=True)
                (root / name).write_text((ROOT / name).read_text(encoding="utf-8"), encoding="utf-8")
            original = dev.setup_fingerprint(root)
            self.assertEqual(original, dev.setup_fingerprint())
            project = root / "pyproject.toml"
            text = project.read_text(encoding="utf-8")
            project.write_text(re.sub(r'(?m)^version = ".*"$', 'version = "99.0.0"', text), encoding="utf-8")
            self.assertEqual(dev.setup_fingerprint(root), original)
            project.write_text(text.replace("requests==", "requests==9."), encoding="utf-8")
            self.assertNotEqual(dev.setup_fingerprint(root), original)
            project.write_text(text, encoding="utf-8")
            ffmpeg = root / "build/private_ffmpeg.py"
            ffmpeg.write_text(ffmpeg.read_text(encoding="utf-8").replace('VERSION = "', 'VERSION = "9'), encoding="utf-8")
            self.assertNotEqual(dev.setup_fingerprint(root), original)

    def test_two_setups_never_run_together(self):
        with tempfile.TemporaryDirectory() as temporary, patch.object(dev, "SETUP_LOCK", Path(temporary) / "setup.lock"):
            with dev.setup_lock():
                with self.assertRaisesRegex(RuntimeError, "still installing"), dev.setup_lock():
                    self.fail("second setup must not start")
            with dev.setup_lock():
                pass

    def test_autostart_is_asked_once_and_never_blocks_the_app(self):
        cases = ((0, "installed", "installed"), (None, "declined", "declined"), (1, "failed (code 1)", None))
        for code, answer, remembered in cases:
            with self.subTest(code=code), tempfile.TemporaryDirectory() as temporary:
                state = Path(temporary) / "autostart.txt"
                with patch.object(dev, "AUTOSTART_STATE", state), patch.object(dev, "engine_listening", return_value=True), \
                     patch.object(dev, "run_elevated", return_value=code) as elevate, patch("builtins.print"):
                    self.assertEqual(dev.enable_autostart(), answer)
                    self.assertEqual(elevate.call_args.args[1], ["-m", "devtools.background", "install"])
                    self.assertEqual(state.read_text(encoding="utf-8") if state.exists() else None, remembered)
                    dev.enable_autostart()
                    self.assertEqual(elevate.call_count, 1 if remembered else 2)  # a failure may be retried
        with tempfile.TemporaryDirectory() as temporary, patch.object(dev, "AUTOSTART_STATE", Path(temporary) / "a"), \
             patch.object(dev, "run_elevated", side_effect=OSError("blocked")), patch("builtins.print"):
            self.assertIn("blocked", dev.enable_autostart())

    def test_run_bat_offers_autostart_only_after_an_installation_without_arguments(self):
        lines = (ROOT / "run.bat").read_text(encoding="utf-8").splitlines()
        line = next(number for number, text in enumerate(lines) if "dev.py autostart" in text)
        self.assertIn('if "%~1"==""', lines[line])
        self.assertIn("STREAMNEXA_NO_AUTOSTART", lines[line])
        self.assertLess(lines.index(":setup"), line)
        self.assertLess(line, lines.index(":launch"))

    def test_run_bat_never_takes_a_python_that_cannot_start_for_success(self):
        # Server 2012 R2 without the Universal C Runtime: python.exe ends with 0xC0000135, a negative code.
        launcher = (ROOT / "run.bat").read_text(encoding="utf-8")
        commands = [line for line in launcher.splitlines() if not line.startswith("rem")]
        self.assertFalse([line for line in commands if "errorlevel 1" in line.lower()])
        self.assertLess(launcher.index("call :ucrt"), launcher.index("dev.py setup"))
        self.assertIn("KB2999226", launcher)
        self.assertFalse([line for line in commands if "wusa" in line])  # needs a service many VPS disable
        self.assertIn(r"System32\expand.exe", launcher)  # not Git's unrelated expand

    def test_unknown_publisher_root_falls_back_to_the_pinned_archive(self):
        from build import private_runtime
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            archive = root / "python-9.nupkg"
            with zipfile.ZipFile(archive, "w") as package:
                for name in ("python.exe", "pythonw.exe", "include/Python.h", "Lib/venv/__init__.py"):
                    package.writestr(f"tools/{name}", name)
            runtime = private_runtime.PrivateRuntime("9", hashlib.sha256(archive.read_bytes()).hexdigest(), root / "runtime")
            with patch.object(private_runtime.PrivateRuntime, "archive", archive), \
                 patch.object(private_runtime, "RUNTIME_ROOT", root), \
                 patch("devtools.windows.verify_psf_signature", side_effect=RuntimeError("0x800b0109")):
                self.assertEqual(private_runtime.ensure_runtime(runtime), runtime.python)
                runtime.python.write_bytes(b"altered")
                with self.assertRaises(RuntimeError):
                    private_runtime.ensure_runtime(runtime)

    def ffmpeg_archive(self, root: Path) -> tuple[Path, dict[str, str]]:
        source = root / "source.zip"
        hashes = {}
        with zipfile.ZipFile(source, "w") as archive:
            for name in ("ffmpeg.exe", "ffprobe.exe"):
                archive.writestr(f"ffmpeg-build/bin/{name}", name.encode())
                hashes[name] = hashlib.sha256(name.encode()).hexdigest()
        return source, hashes

    def test_ffmpeg_is_fetched_verified_and_never_replaces_a_working_one(self):
        from build import private_ffmpeg
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, hashes = self.ffmpeg_archive(root)
            installed = lambda path: path.is_file() and path.read_bytes() == path.name.encode()

            def download(_url, _sha, destination):
                destination.write_bytes(source.read_bytes())

            with patch.multiple(private_ffmpeg, RUNTIME_ROOT=root, EXECUTABLES=hashes, runs=installed), \
                 patch.object(private_ffmpeg, "fetch", side_effect=download) as fetch:
                self.assertEqual(private_ffmpeg.ensure_ffmpeg(root / "bin"), "installed")
                self.assertEqual(private_ffmpeg.ensure_ffmpeg(root / "bin"), "kept")
                self.assertEqual(fetch.call_count, 1)
            self.assertEqual(sorted(path.name for path in (root / "bin").iterdir()), ["ffmpeg.exe", "ffprobe.exe"])
            self.assertFalse(list(root.glob("ffmpeg-*.zip")))

    def test_altered_ffmpeg_is_refused_and_leaves_nothing_behind(self):
        from build import private_ffmpeg
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source, hashes = self.ffmpeg_archive(root)
            hashes["ffprobe.exe"] = "0" * 64
            with patch.multiple(private_ffmpeg, RUNTIME_ROOT=root, EXECUTABLES=hashes, runs=lambda _path: False), \
                 patch.object(private_ffmpeg, "fetch", side_effect=lambda _u, _s, target: target.write_bytes(source.read_bytes())):
                with self.assertRaisesRegex(RuntimeError, "checksum"):
                    private_ffmpeg.ensure_ffmpeg(root / "bin")
            self.assertEqual(list((root / "bin").iterdir()), [])

    def test_download_retries_and_only_publishes_a_verified_file(self):
        from build import private_runtime
        good = b"package"
        with tempfile.TemporaryDirectory() as temporary, patch.object(private_runtime.time, "sleep"):
            target = Path(temporary) / "package.zip"
            answers = [ConnectionResetError("dropped"), io.BytesIO(b"damaged"), io.BytesIO(good)]
            with patch("urllib.request.urlopen", side_effect=answers):
                private_runtime.fetch("https://example.invalid/x", hashlib.sha256(good).hexdigest(), target)
            self.assertEqual(target.read_bytes(), good)
            target.unlink()
            with patch("urllib.request.urlopen", side_effect=lambda *_a, **_k: io.BytesIO(b"damaged")):
                with self.assertRaises(RuntimeError):
                    private_runtime.fetch("https://example.invalid/x", hashlib.sha256(good).hexdigest(), target)
            self.assertEqual(list(Path(temporary).iterdir()), [])


class ProjectLayoutTests(unittest.TestCase):
    def test_development_data_root_and_ffmpeg_live_in_data_and_bin(self):
        from streamnexa_ui.runtime import RuntimePaths
        with patch.dict("os.environ", {"STREAMNEXA_DATA_ROOT": ""}):
            paths = RuntimePaths.discover(ROOT, None, 39999)
        self.assertEqual(paths.data, (ROOT / "data").resolve())
        self.assertTrue((ROOT / "bin/ffmpeg.exe").is_file())
        self.assertTrue((ROOT / "bin/ffprobe.exe").is_file())
        for legacy in ("streams.json", "engine.token", "ffmpeg.exe", "ffprobe.exe"):
            self.assertFalse((ROOT / legacy).exists(), f"{legacy} should not be at the project root")

    def test_legacy_flat_checkout_moves_once_without_overwriting(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("streams.json", "streams.json.bak", "engine.token", "ffmpeg.exe", "ffprobe.exe"):
                (root / name).write_text(name, encoding="utf-8")
            (root / "logs").mkdir()
            (root / "logs/operations.jsonl").write_text("journal", encoding="utf-8")
            (root / "data").mkdir()
            (root / "data/engine.token").write_text("current", encoding="utf-8")  # already migrated: keep it
            with patch.object(dev, "engine_listening", return_value=False):
                moved = dev.migrate_legacy_layout(root)
                self.assertEqual(dev.migrate_legacy_layout(root), [])  # idempotent
            self.assertEqual(sorted(moved), ["ffmpeg.exe", "ffprobe.exe", "logs", "streams.json", "streams.json.bak"])
            self.assertEqual((root / "data/streams.json").read_text(encoding="utf-8"), "streams.json")
            self.assertEqual((root / "data/logs/operations.jsonl").read_text(encoding="utf-8"), "journal")
            self.assertEqual((root / "bin/ffmpeg.exe").read_text(encoding="utf-8"), "ffmpeg.exe")
            self.assertEqual((root / "data/engine.token").read_text(encoding="utf-8"), "current")
            self.assertTrue((root / "engine.token").exists())  # never overwrites, never deletes

    def test_legacy_layout_is_never_moved_under_a_running_engine(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            (root / "streams.json").write_text("[]", encoding="utf-8")
            with patch.object(dev, "engine_listening", return_value=True), self.assertRaises(RuntimeError):
                dev.migrate_legacy_layout(root)
            self.assertTrue((root / "streams.json").exists())
            self.assertFalse((root / "data").exists())


class ArchitectureCheckerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("architecture_checker", ROOT / "docs/ai-context/check_map.py")
        cls.checker = importlib.util.module_from_spec(spec);spec.loader.exec_module(cls.checker)

    def test_freshness_update_changes_removals_corruption_and_exclusions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary);context = root / "docs/ai-context";context.mkdir(parents=True)
            for name in self.checker.MAPS: (context / name).touch()
            (root / "AGENTS.md").touch()
            source = root / "devtools/tool.py";source.parent.mkdir();source.write_text("value=1\n")
            excluded = root / ".venv/secret.py";excluded.parent.mkdir();excluded.write_text("DO NOT LOAD")
            (root / "streams.json").write_text("DO NOT LOAD")
            with patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(self.checker.check(root), 3)
                self.assertEqual(self.checker.check(root, True), 0)
                self.assertEqual(self.checker.check(root), 0)
                self.assertEqual(list(self.checker.state(root)["files"]), ["devtools/tool.py"])
                source.write_text("value=2\n");self.assertEqual(self.checker.check(root), 2)
                source.unlink();self.assertEqual(self.checker.check(root), 2)
                (context / "audit-manifest.json").write_text("invalid");self.assertEqual(self.checker.check(root), 3)
                (context / self.checker.MAPS[0]).unlink();self.assertEqual(self.checker.check(root), 3)


if __name__ == "__main__": unittest.main()
