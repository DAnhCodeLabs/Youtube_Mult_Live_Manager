from __future__ import annotations

import os
from pathlib import Path
from typing import BinaryIO


class EngineInstanceLock:
    """Process-owned lock for one data root, released by the OS on a crash."""

    def __init__(self, data_root: Path) -> None:
        self.path = data_root.resolve() / "engine.lock"
        self.handle: BinaryIO | None = None

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = self.path.open("a+b")
        if handle.tell() == 0:
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            handle.close()
            raise RuntimeError("Streaming engine đã sử dụng thư mục dữ liệu này.") from None
        self.handle = handle

    def close(self) -> None:
        if self.handle is not None:
            self.handle.close()
            self.handle = None
