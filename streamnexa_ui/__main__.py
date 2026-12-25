from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

from PySide2.QtCore import QLockFile, QMimeData, QStandardPaths, QTimer, Qt
from PySide2.QtGui import QFont, QIcon
from PySide2.QtNetwork import QLocalServer, QLocalSocket
from PySide2.QtWidgets import QApplication, QLineEdit, QMessageBox

from .app import BATCH, MainWindow
from .bridge import EngineBridge
from .client import EngineClient
from .monitor import MachineWindow, place_beside
from .runtime import RuntimePaths, confine_to_project, ensure_engine
from .theme import STYLE
from .dialogs import NetworkSettingsDialog, PlaylistDialog, StreamDialog


class SingleInstance:
    def __init__(self, paths: RuntimePaths, focus) -> None:
        identity = f"{getpass.getuser()}:{str(paths.data).casefold()}:{paths.port}"
        name = "StreamNexa-Qt-" + hashlib.sha256(identity.encode()).hexdigest()[:24]
        # Development: <project>/.runtime/tmp (confine_to_project); packaged: the user's temp folder.
        self.lock = QLockFile(str(Path(QStandardPaths.writableLocation(QStandardPaths.TempLocation)) / (name + ".lock")))
        self.lock.setStaleLockTime(0)
        self.server = QLocalServer()
        self.server.setSocketOptions(QLocalServer.UserAccessOption)
        # Windows named pipes can allow multiple servers with the same name;
        # QLocalServer.listen alone does not establish exclusive UI ownership.
        self.primary = self.lock.tryLock(0)
        self.focus = focus
        if self.primary:
            if not self.server.listen(name):
                self.lock.unlock()
                raise RuntimeError("Không tạo được kênh điều phối giao diện local.")
            self.server.newConnection.connect(self.accept)
        else:
            client = QLocalSocket()
            client.connectToServer(name)
            if not client.waitForConnected(2000):
                raise RuntimeError("Một phiên giao diện đang giữ khóa nhưng chưa phản hồi. Hãy kiểm tra phiên đang mở.")
            client.write(b"focus\n")
            client.waitForBytesWritten(1000)
            client.disconnectFromServer()

    def accept(self) -> None:
        while self.server.hasPendingConnections():
            client = self.server.nextPendingConnection()
            # This local endpoint exposes focus only, no data/commands/credentials.
            self.focus()
            client.disconnectFromServer()
            client.deleteLater()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="LiveSolis native Qt desktop")
    parser.add_argument("--project-root", type=Path)
    parser.add_argument("--data-root", type=Path)
    parser.add_argument("--port", type=int)
    parser.add_argument("--smoke-result", type=Path)
    parser.add_argument("--screenshot", type=Path)
    args = parser.parse_args(argv)
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    app = QApplication(sys.argv[:1])
    app.setApplicationName("LiveSolis")
    app.setOrganizationName("LiveSolis")
    app.setStyle("Fusion")
    app.setFont(QFont("Segoe UI", 9))
    app.setStyleSheet(STYLE)
    try:
        paths = RuntimePaths.discover(args.project_root, args.data_root, args.port)
        confine_to_project(paths)
        if args.smoke_result and args.data_root is None:
            raise ValueError("Smoke mode requires an explicit isolated --data-root.")
        app.setWindowIcon(QIcon(str(paths.icon())))
        bridge = EngineBridge(EngineClient(paths.data / "engine.token", port=paths.port))
        window = MainWindow(bridge, paths)
        machine = MachineWindow(paths, window.machine_lives, network=not args.smoke_result)
        focused = {"count": 0}

        def focus() -> None:
            focused["count"] += 1
            if window.isMinimized():
                window.showNormal()
            machine.reveal(activate=False)
            window.show()
            window.raise_()
            window.activateWindow()

        instance = SingleInstance(paths, focus)
        if not instance.primary:
            bridge.close()
            return 0
        window.show()
        window.machine = machine
        machine.start()
        place_beside(window, machine)
        if args.smoke_result:
            args.smoke_result.parent.mkdir(parents=True, exist_ok=True)
            args.smoke_result.with_suffix(".listening").write_text("ready", encoding="utf-8")

        def initialize() -> None:
            try:
                ensure_engine(paths)
            except Exception as exc:
                bridge.mailbox.post("protocol-error", {"message": str(exc)})
            finally:
                # A slow/restarting daemon may become ready after the launch
                # timeout. Keep authenticated reconnect alive without UI restart.
                bridge.start()
        threading.Thread(target=initialize, name="qt-engine-start", daemon=True).start()

        ui_errors = []
        def exception_hook(exc_type, reason, traceback) -> None:
            ui_errors.append(exc_type.__name__)
            # Do not persist arbitrary stack locals, which may contain credentials.
            if not window.closing:
                window.show_error(f"Giao diện gặp lỗi ({exc_type.__name__}). Hãy đóng và mở lại giao diện; Engine tiếp tục hoạt động.")
        sys.excepthook = exception_hook
        if args.smoke_result:
            started = time.monotonic()
            timer = QTimer(window)

            def smoke() -> None:
                if not window.online or window.pending or not focused["count"]:
                    if time.monotonic() - started < 35:
                        return
                    result = {"ok": False, "error": "UI/engine did not become ready"}
                else:
                    # Exercise Python virtual model methods and native slots in
                    # the compiled Qt image too, not only an empty startup view.
                    try:
                        window.set_jobs({"jobs": [{"clientId": "smoke-job", "status": "downloading", "input": {"name": "Synthetic Drive"}}]})
                        window.stream_table.selectRow(0)
                        window.handle_event("download-progress", {"downloadId": "smoke-job", "downloadedBytes": 50, "totalBytes": 100})
                        if window.stream_model.data(window.stream_model.index(0, 4)) != "Đang tải 50%":
                            raise RuntimeError("Compiled Qt model/progress contract failed")
                        if window.selected(window.stream_table, window.stream_model)["key"] != "job:smoke-job":
                            raise RuntimeError("Compiled Qt selection contract failed")
                        window.jobs[0]["status"] = "finalizing"
                        window.render_streams()
                        if window.delete_button.isEnabled():
                            raise RuntimeError("Compiled finalization action guard failed")
                        submissions = []
                        dialog = StreamDialog(window, lambda *values: submissions.append(values))
                        if dialog.key.echoMode() != QLineEdit.Password:
                            raise RuntimeError("Credential field is not masked")
                        dialog.playback.setCurrentIndex(dialog.playback.findData("once"))
                        if dialog.duration.isEnabled() or not dialog.recovery.isEnabled() or not dialog.save_activate.isVisibleTo(dialog):
                            raise RuntimeError("Compiled single-pass form contract failed")
                        dialog.schedule.setChecked(True)
                        if not dialog.start_at.isEnabled():
                            raise RuntimeError("Compiled schedule signal failed")
                        dialog.name.setText("Synthetic form")
                        dialog.key.setText("SYNTHETIC_KEY")
                        dialog.local.setText(str(args.smoke_result.with_suffix(".listening")))
                        dialog.save.click()
                        if len(submissions) != 1 or submissions[0][3] is not False or submissions[0][1]["playbackMode"] != "once":
                            raise RuntimeError("Compiled save button dispatch failed")
                        dialog.set_busy(False)
                        dialog.save_activate.click()
                        if len(submissions) != 2 or submissions[1][3] is not True:
                            raise RuntimeError("Compiled activation button dispatch failed")
                        dialog.key.clear()
                        # Playlist form, editor and network settings in the compiled image (signals included).
                        dialog.source.setCurrentIndex(dialog.source.findData("playlist"))
                        if not dialog.edit_playlist_button.isVisibleTo(dialog) or dialog.local.isVisibleTo(dialog):
                            raise RuntimeError("Compiled playlist source switch failed")
                        listed = [str(args.smoke_result.with_suffix(".listening"))] * 2
                        dialog.playlist_items, dialog.playlist_order = listed, "shuffle"
                        dialog.render_playlist_summary()
                        dialog.set_busy(False)
                        dialog.key.setText("SYNTHETIC_KEY")
                        dialog.save.click()
                        dialog.key.clear()
                        if len(submissions) != 3 or submissions[2][1].get("playlist") != listed:
                            raise RuntimeError("Compiled playlist save dispatch failed")
                        dialog.deleteLater()
                        editor = PlaylistDialog(window, listed, "sequential", {}, None,
                                                inspector=lambda target, _video, generation: target.apply_inspection(
                                                    generation, result={"durationMs": 60_000, "media": {}}))
                        editor.select_row(1)
                        editor.move(-1)
                        editor.order.button(1).click()
                        if not editor.done_button.isEnabled() or editor.order.currentData() != "shuffle":
                            raise RuntimeError("Compiled playlist editor contract failed")
                        editor.deleteLater()
                        # Pasting Drive links starts their download at once (custom signal, compiled).
                        fetches = []

                        def fetch(command, params, success, _failure, _key):
                            fetches.append((command, params))
                            if command == "drive-fetch-add":
                                success({"items": [{"id": f"s{index}", "status": "checking"}
                                                   for index, _url in enumerate(params["urls"])]})
                            return True

                        drive_editor = PlaylistDialog(window, [], "sequential", {}, None, requester=fetch)
                        links = QMimeData()
                        links.setText("https://drive.google.com/file/d/SMOKEAAAAAAA/view\n"
                                      "https://drive.google.com/file/d/SMOKEBBBBBBB/view")
                        drive_editor.links.insertFromMimeData(links)
                        app.processEvents()
                        drive_editor.apply_fetch_state([
                            {"id": f"s{index}", "status": "ready", "path": listed[0], "durationMs": 1000, "media": {}}
                            for index in range(2)])
                        if (not fetches or fetches[0][0] != "drive-fetch-add" or len(fetches[0][1]["urls"]) != 2
                                or not drive_editor.done_button.isEnabled()):
                            raise RuntimeError("Compiled Drive playlist paste failed")
                        drive_editor.deleteLater()
                        network = NetworkSettingsDialog(window, 25.0, "auto")
                        network.mode.button(1).click()
                        if network.mode.currentData() != "warn" or network.upload_value() != 25.0:
                            raise RuntimeError("Compiled network settings contract failed")
                        network.deleteLater()
                        # The machine window opened with the app, measures and writes its log.
                        if not machine.isVisible() or not machine.shown or not machine.monitor.logged or machine.monitor.log.error:
                            raise RuntimeError(f"Machine window is not measuring ({machine.monitor.failure or machine.monitor.log.error})")
                        machine.close()
                        window.machine_button.click()
                        if not machine.isVisible():
                            raise RuntimeError("Machine window did not reopen")
                        # The batch table in the compiled image: typing, choices, engine checks and the draft.
                        batch = window.batch
                        if not batch.loaded:
                            raise RuntimeError("Batch draft did not load")
                        window.show_page(BATCH)
                        app.processEvents()
                        batch.type_into(0, 1, "Synthetic batch")
                        batch.type_into(0, 4, "Phát một lượt")
                        batch.type_into(1, 1, "Second")
                        batch.type_into(1, 6, "01/01/2099 20:00")
                        if (batch.rows[0]["mode"] != "once" or batch.rows[1]["startAt"] != "01-01-2099 20:00:00"
                                or batch.table.verticalScrollBar().maximum() or batch.table.horizontalScrollBar().maximum()):
                            raise RuntimeError("Compiled batch table contract failed")
                        batch.save()
                        until = time.monotonic() + 8
                        while not batch.entry(batch.rows[0]) and time.monotonic() < until:
                            app.processEvents()
                            time.sleep(0.02)
                        if batch.entry(batch.rows[0]).get("level") != "todo" or batch.schedule_button.isEnabled():
                            raise RuntimeError("Compiled batch check failed")
                        if args.screenshot:
                            window.grab().save(str(args.screenshot.with_name(args.screenshot.stem + "-batch.png")))
                        # Excel in the compiled image: write a workbook, read it on the preview's own thread.
                        from .import_dialog import ImportDialog
                        from .schedule_book import example_rows, write_schedule
                        path = write_schedule(batch.excel_folder(), "smoke", example_rows(datetime.now()), paths.icon())
                        preview = ImportDialog(window, path, batch.library(), lambda: 0, batch.plan_import, lambda: "")
                        preview.show()
                        until = time.monotonic() + 8
                        while preview.plan is None and time.monotonic() < until:
                            app.processEvents()
                            time.sleep(0.02)
                        if preview.plan is None or len(preview.plan.lines) != 4 or len(preview.table.rows_model.rows) != 4:
                            raise RuntimeError("Compiled Excel import failed: " + preview.message.text())
                        preview.reject()
                        batch.select([0, 1])
                        batch.delete_rows()
                        window.show_page(0)
                        for number in range(window.pages.count()):
                            window.pages.setCurrentIndex(number)
                        window.pages.setCurrentIndex(0)
                    except Exception as exc:
                        ui_errors.append(str(exc))
                    result = {"ok": not ui_errors, "uiErrors": ui_errors, "qt": "5.15.2", "pages": window.pages.count(), "online": window.online,
                              "commandsPending": len(window.pending), "focusRequests": focused["count"]}
                    if args.screenshot:
                        window.grab().save(str(args.screenshot))
                        machine.grab().save(str(args.screenshot.with_name(args.screenshot.stem + "-machine.png")))
                args.smoke_result.parent.mkdir(parents=True, exist_ok=True)
                args.smoke_result.write_text(json.dumps(result), encoding="utf-8")
                timer.stop()
                window.close()
            timer.timeout.connect(smoke)
            timer.start(1500)
        app.aboutToQuit.connect(bridge.close)
        result = app.exec_()
        instance.server.close()
        instance.lock.unlock()
        return result
    except Exception as exc:
        if args.smoke_result:
            args.smoke_result.parent.mkdir(parents=True, exist_ok=True)
            args.smoke_result.write_text(json.dumps({"ok": False, "error": str(exc)}), encoding="utf-8")
        else:
            QMessageBox.critical(None, "Không thể mở LiveSolis", str(exc))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
