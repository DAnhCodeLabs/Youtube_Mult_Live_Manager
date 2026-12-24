"""FFmpeg failure vocabulary shared by the stream manager and its mixins."""
from __future__ import annotations

import re


PERMANENT_FFMPEG_ERRORS = (
    "authentication failed",
    "invalid stream key",
    "server error: 403",
    "unknown encoder",
    "decoder not found",
    "could not find codec parameters",
    "matches no streams",
    "error initializing output stream",
    "error opening input",
)
# These texts describe a source, an ingest or a single bad packet alike: they condemn the session only
# on a line that says the source itself could not be read.
SOURCE_FAILURE_REASONS = (
    "no such file or directory",
    "invalid data found when processing input",
    "permission denied",
)
FFMPEG_ERROR_CLASSES = tuple((name, re.compile(pattern)) for name, pattern in (
    ("NETWORK_CONNECTION_RESET", r"-10054|-10053|connection reset|connection aborted|session has been invalidated"),
    ("NETWORK_TIMEOUT", r"timed out|-10060|\btimeout\b"),
    ("NETWORK_UNREACHABLE", r"-10061|-10065|-10051|connection refused|could not resolve|failed to resolve|"
                            r"no route to host|network is unreachable|host is unreachable"),
    ("STREAM_AUTH_REJECTED", r"authentication failed|invalid stream key|server error: 403"),
    ("SOURCE_FILE_ERROR", r"no such file|error opening input|invalid data found"),
    ("STORAGE_ERROR", r"permission denied|no space left|\bdisk\b"),
    ("FFMPEG_STALLED", r"watchdog|\btreo\b"),
    ("MEMORY_PRESSURE", r"resource guard|\bram\b|out of memory|cannot allocate memory"),
    ("PROCESS_START_FAILED", r"tạo tiến trình|\bstart(?:ing)? failed\b|failed to start"),
))
RTMP_SECRET_PATTERN = re.compile(r"(rtmps?://[^\s/]+(?:/[^\s/]+)*/)[^\s]+", re.IGNORECASE)
PACING_LOG_PATTERN = re.compile(
    r"Resumed reading at pts\s+([0-9.]+)\s+with rate\s+([0-9.]+)\s+after a lag of\s+([0-9.]+)s",
    re.IGNORECASE,
)


class BusinessError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def is_permanent_ffmpeg_error(lines: list[str], *, media_sent: bool = False, strict_decode: bool = False) -> bool:
    """Whether retrying is pointless.

    `lines` is the tail of the whole attempt, so it may hold warnings that are hours old and harmless.
    Once media has been sent, the key, the source and the options were all accepted: only a source that
    became unreadable is final, anything else is retried and the next attempt judges it from scratch.
    `strict_decode` is for single pass (`-xerror`), where a decode error is what ended FFmpeg.
    """
    for line in lines:
        text = line.casefold()
        if not media_sent and any(marker in text for marker in PERMANENT_FFMPEG_ERRORS):
            return True
        source_line = "error during demuxing" in text or (strict_decode and "opening output" not in text)
        if source_line and any(reason in text for reason in SOURCE_FAILURE_REASONS):
            return True
    return False


def classify_ffmpeg_error(lines: list[str], reason: str) -> str:
    text = ("\n".join(lines) + "\n" + reason).casefold()
    # Word-boundary matches, in priority order; the first class that matches wins.
    for error_class, pattern in FFMPEG_ERROR_CLASSES:
        if pattern.search(text):
            return error_class
    return "FFMPEG_EXIT"
