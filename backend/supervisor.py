from __future__ import annotations

import logging
import msvcrt
import os
import subprocess
import sys
import time
from logging.handlers import RotatingFileHandler
from pathlib import Path

if __package__ in {None, ""}:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from backend.file_security import harden_data_root, running_as_system
from backend.resource_guard import ENGINE_BREACH_SAMPLES, MIB, process_memory
from backend.notifications import format_engine_restart
from backend.telegram import TelegramService


PRODUCT_DATA_DIRECTORY = "StreamNexa"
DEFAULT_ENGINE_PORT = "39765"
SUPERVISOR_POLL_SECONDS = 5.0
MEMORY_SAMPLE_SECONDS = 15.0
HEARTBEAT_STARTUP_GRACE_SECONDS = 120.0
HEARTBEAT_STALE_SECONDS = 45.0
ENGINE_RESTART_PRIVATE_BYTES = 512 * MIB


def resource_root() -> Path:
    """Return Electron's resources directory in packaged and source modes."""
    executable = Path(sys.executable).resolve()
    if "supervisor" in {part.lower() for part in executable.parts}:
        return executable.parent.parent
    return Path(__file__).resolve().parent.parent


def data_root() -> Path:
    override = os.environ.get("STREAMNEXA_DATA_ROOT", "").strip()
    if override:
        return Path(override).resolve()
    program_data = os.environ.get("ProgramData", "").strip()
    if not program_data:
        program_data = str(Path(sys.executable).resolve().parent)
    return Path(program_data, PRODUCT_DATA_DIRECTORY).resolve()


def engine_port() -> str:
    configured = os.environ.get("STREAMNEXA_ENGINE_PORT", DEFAULT_ENGINE_PORT).strip()
    try:
        value = int(configured)
    except ValueError:
        return DEFAULT_ENGINE_PORT
    return str(value) if 1024 <= value <= 65535 else DEFAULT_ENGINE_PORT


def configure_logging(root: Path) -> logging.Logger:
    log_dir = root / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(
        log_dir / "supervisor.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=2,
        encoding="utf-8",
    )
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger = logging.getLogger("streamnexa-supervisor")
    logger.setLevel(logging.INFO)
    logger.addHandler(handler)
    return logger


def acquire_single_instance(root: Path):
    """Use a process-owned file lock; Windows releases it after a crash."""
    root.mkdir(parents=True, exist_ok=True)
    handle = (root / "supervisor.lock").open("a+b")
    if handle.tell() == 0:
        handle.write(b"0")
        handle.flush()
    handle.seek(0)
    try:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        handle.close()
        return None
    return handle


def heartbeat_is_stale(path: Path, *, started_at: float, now: float | None = None) -> bool:
    """Fail closed only after startup grace; missing/stale heartbeat means deadlock."""
    current = time.time() if now is None else now
    if current - started_at < HEARTBEAT_STARTUP_GRACE_SECONDS:
        return False
    try:
        return current - path.stat().st_mtime > HEARTBEAT_STALE_SECONDS
    except OSError:
        return True


def send_telegram_alert(root: Path, message: str) -> None:
    try:
        TelegramService(root / "telegram-settings.json").send_configured(message)
    except Exception:
        # Cảnh báo là best-effort; Telegram không bao giờ được giữ supervisor.
        return


def stop_engine(process: subprocess.Popen[bytes], logger: logging.Logger, root: Path, reason: str) -> None:
    logger.error("Controlled engine restart: %s", reason)
    # Cùng contract ngắn, chỉ rõ trạng thái và hành động tự phục hồi.
    send_telegram_alert(root, format_engine_restart(reason))
    try:
        process.kill()
        process.wait(timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        logger.exception("Could not stop unhealthy engine cleanly")


def main() -> int:
    root = data_root()
    lock = acquire_single_instance(root)
    if lock is None:
        return 0
    logger = configure_logging(root)
    # Supervisor SYSTEM thay DACL dữ liệu trước khi chạy engine; chỉ thư mục videos/logs còn mở cho
    # người dùng tương tác.
    if running_as_system():
        failures = harden_data_root(root)
        if failures:
            logger.warning("Data ACL hardening incomplete: %s", ", ".join(failures))
    resources = resource_root()
    engine = resources / "engine" / "streamnexa-engine.exe"
    ffmpeg = resources / "bin" / "ffmpeg.exe"
    required = (engine, ffmpeg, resources / "bin" / "ffprobe.exe")
    missing = [str(path) for path in required if not path.is_file()]
    if missing:
        logger.error("Runtime missing: %s", "; ".join(missing))
        return 2

    args = [
        str(engine),
        "--config", str(root / "streams.json"),
        "--ffmpeg", str(ffmpeg),
        "--logs", str(root / "logs"),
        "--token-file", str(root / "engine.token"),
        "--port", engine_port(),
        "--heartbeat-file", str(root / "engine.heartbeat"),
    ]
    creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    # Version thuộc metadata của EXE/MSI; log chỉ ghi lifecycle.
    logger.info("Supervisor started")
    try:
        while True:
            started = time.monotonic()
            try:
                process = subprocess.Popen(
                    args,
                    cwd=str(resources),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creation_flags,
                    env={**os.environ, "PYTHONUTF8": "1"},
                )
                # Poll heartbeat + Private Bytes; vi phạm liên tục mới controlled restart, tránh
                # phản ứng với spike ngắn.
                heartbeat = root / "engine.heartbeat"
                heartbeat.unlink(missing_ok=True)
                started_wall = time.time()
                baseline: int | None = None
                breaches = 0
                last_memory_sample = 0.0
                while process.poll() is None:
                    time.sleep(SUPERVISOR_POLL_SECONDS)
                    if heartbeat_is_stale(heartbeat, started_at=started_wall):
                        stop_engine(process, logger, root, "Engine không cập nhật heartbeat")
                        break
                    monotonic_now = time.monotonic()
                    if monotonic_now - last_memory_sample < MEMORY_SAMPLE_SECONDS:
                        continue
                    last_memory_sample = monotonic_now
                    try:
                        sample = process_memory(process.pid)
                    except (OSError, ProcessLookupError):
                        continue
                    baseline = sample.private_bytes if baseline is None else min(baseline, sample.private_bytes)
                    limit = max(ENGINE_RESTART_PRIVATE_BYTES, baseline * 3)
                    breaches = breaches + 1 if sample.private_bytes > limit else 0
                    if breaches >= ENGINE_BREACH_SAMPLES:
                        stop_engine(
                            process,
                            logger,
                            root,
                            f"Engine dùng {sample.private_bytes // MIB} MB RAM liên tục vượt ngưỡng",
                        )
                        break
                code = process.poll()
                logger.warning("Engine exited with code %s", code)
            except OSError as exc:
                logger.error("Could not start engine: %s", type(exc).__name__)
            # Native supervisor giữ engine sống nhưng chặn crash-loop, phù hợp khi chạy dưới SYSTEM
            # trên VPS một máy.
            elapsed = time.monotonic() - started
            time.sleep(max(1.0, 3.0 - elapsed))
    except KeyboardInterrupt:
        logger.info("Supervisor interrupted")
        return 0
    finally:
        lock.close()


if __name__ == "__main__":
    raise SystemExit(main())
