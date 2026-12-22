"""Playlist ordering and progress: which video plays now, which comes next, and where to resume.

A playlist session plays its videos one FFmpeg attempt per video. The order of a pass is fixed when
the pass begins (sequential, or a fresh shuffle that never repeats the previous pass's last video
first) and is persisted with the session intent, so an engine restart resumes the same video at the
same position instead of starting the list over.
"""
from __future__ import annotations

import random
from typing import Any

# Resume just before the recorded position, at the video's actual preceding keyframe (resolved by
# the engine with ffprobe), so a drop replays well under a couple of seconds instead of ~6 s. The
# recorded position only ever lags what was sent (FFmpeg reports every 1 s): replay, never skip.
RESUME_REWIND_US = 500_000
# When the keyframe cannot be resolved, fall back to the old safe margin (covers a 4 s GOP).
FALLBACK_REWIND_US = 5_000_000
# A video counts as finished when the attempt reached its end within this tolerance.
ITEM_END_TOLERANCE_US = 1_500_000

_random = random.SystemRandom()


def pass_order(count: int, mode: str, *, avoid_first: int | None = None) -> list[int]:
    order = list(range(count))
    if mode == "shuffle" and count > 1:
        _random.shuffle(order)
        if avoid_first is not None and order[0] == avoid_first:
            # Never play the same video twice in a row across a pass boundary.
            swap = _random.randrange(1, count)
            order[0], order[swap] = order[swap], order[0]
    return order


def valid_order(order: Any, count: int) -> bool:
    return isinstance(order, list) and len(order) == count and sorted(order) == list(range(count)) \
        and all(type(value) is int for value in order)


def start(count: int, mode: str) -> tuple[list[int], int, int]:
    """(order, position, pass) of a new session."""
    return pass_order(count, mode), 0, 0


def advance(order: list[int], position: int, pass_index: int, *, count: int, mode: str,
            loop: bool) -> tuple[list[int], int, int] | None:
    """The next (order, position, pass); None when a single pass is finished."""
    if position + 1 < len(order):
        return order, position + 1, pass_index
    if not loop:
        return None
    return pass_order(count, mode, avoid_first=order[-1] if order else None), 0, pass_index + 1


def resume_point_us(offset_us: int, rewind_us: int = RESUME_REWIND_US) -> int:
    return max(0, offset_us - rewind_us) if offset_us > rewind_us else 0


def item_finished(position_us: int, duration_us: int) -> bool:
    return duration_us > 0 and position_us + ITEM_END_TOLERANCE_US >= duration_us
