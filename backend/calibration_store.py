from __future__ import annotations

import hashlib
import json
import os
import platform
import statistics
from datetime import datetime
from pathlib import Path
from typing import Any

from .atomic_store import backup_path_for, cleanup_stale_temps, json_document_is, write_json_atomic


MAX_SAMPLES = 20
ESTIMATOR_WINDOW = 9
# Giới hạn 35 giây để còn 15 giây ngân sách cho đóng RTMPS mềm và sai số scheduler/VPS.
MAX_COMPENSATION_MS = 35_000


class CalibrationError(ValueError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _machine_fingerprint() -> str:
    # MachineGuid chỉ tham gia phép hash; giá trị gốc không được ghi vào calibration store hay trả
    # về renderer.
    if os.name == "nt":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
                value, _ = winreg.QueryValueEx(key, "MachineGuid")
                if value:
                    return str(value)
        except (OSError, ImportError):
            pass
    return os.environ.get("COMPUTERNAME") or platform.node() or "streamnexa-machine"


class CalibrationStore:
    """Atomic, secret-free duration compensation profiles for one installation."""

    def __init__(self, path: Path, *, machine_fingerprint: str | None = None) -> None:
        self.path = path
        self.backup_path = backup_path_for(path)
        self.machine_fingerprint = machine_fingerprint or _machine_fingerprint()
        self.profiles = self._load()

    def profile_id(self, stream_key: str) -> str:
        material = f"{self.machine_fingerprint}\0{stream_key.strip()}".encode("utf-8")
        return hashlib.sha256(material).hexdigest()[:24]

    @staticmethod
    def _safe_int(value: Any, default: int = 0) -> int:
        try:
            return int(value)
        except (TypeError, ValueError, OverflowError):
            return default

    def compensation_us(self, stream_key: str) -> int:
        profile = self.profiles.get(self.profile_id(stream_key), {})
        milliseconds = self._safe_int(profile.get("compensationMs"))
        return max(-MAX_COMPENSATION_MS, min(MAX_COMPENSATION_MS, milliseconds)) * 1_000

    def summary(self, stream_key: str) -> dict[str, Any]:
        profile_id = self.profile_id(stream_key)
        profile = self.profiles.get(profile_id, {})
        samples = profile.get("samples") if isinstance(profile.get("samples"), list) else []
        errors = [self._safe_int(item.get("errorMs")) for item in samples if isinstance(item, dict) and isinstance(item.get("errorMs"), int)]
        compensation_ms = self._safe_int(profile.get("compensationMs"))
        dispersion_ms = self._median_absolute_deviation(errors[-ESTIMATOR_WINDOW:])
        sample_count = len(errors)
        confidence = "stable" if sample_count >= 5 and dispersion_ms <= 2_000 else "learning" if sample_count else "none"
        return {
            "profileId": profile_id,
            "compensationMs": compensation_ms,
            "sampleCount": sample_count,
            "dispersionMs": dispersion_ms,
            "confidence": confidence,
            "updatedAt": str(profile.get("updatedAt") or ""),
            "eligible": isinstance(profile.get("pending"), dict),
            "requestedDurationMs": (
                self._safe_int(profile["pending"].get("requestedMs"))
                if isinstance(profile.get("pending"), dict)
                else None
            ),
        }

    def mark_pending(
        self,
        stream_key: str,
        *,
        requested_ms: int,
        applied_compensation_ms: int,
        session_id: str,
    ) -> None:
        profile = self.profiles.setdefault(self.profile_id(stream_key), {"samples": []})
        profile["pending"] = {
            "sessionId": session_id,
            "requestedMs": requested_ms,
            "appliedCompensationMs": applied_compensation_ms,
            "createdAt": datetime.now().isoformat(timespec="seconds"),
        }
        profile["updatedAt"] = datetime.now().isoformat(timespec="seconds")
        self._save()

    def record_pending(self, stream_key: str, *, actual_ms: int) -> dict[str, Any]:
        profile = self.profiles.get(self.profile_id(stream_key), {})
        pending = profile.get("pending") if isinstance(profile.get("pending"), dict) else None
        if not pending:
            raise CalibrationError("CALIBRATION_NOT_ELIGIBLE", "Không có phiên hoàn thành nào đang chờ hiệu chỉnh.")
        summary = self.record(
            stream_key,
            requested_ms=self._safe_int(pending.get("requestedMs")),
            actual_ms=actual_ms,
            applied_compensation_ms=self._safe_int(pending.get("appliedCompensationMs")),
            session_id=str(pending.get("sessionId") or ""),
            persist=False,
        )
        profile = self.profiles.get(self.profile_id(stream_key), {})
        profile.pop("pending", None)
        self._save()
        return {**summary, "eligible": False, "requestedDurationMs": None}

    def record(
        self,
        stream_key: str,
        *,
        requested_ms: int,
        actual_ms: int,
        applied_compensation_ms: int,
        session_id: str,
        persist: bool = True,
    ) -> dict[str, Any]:
        if requested_ms <= 0 or actual_ms <= 0:
            raise CalibrationError("CALIBRATION_DURATION_INVALID", "Thời lượng hiệu chỉnh phải lớn hơn 0.")
        residual_ms = requested_ms - actual_ms
        recommended_ms = applied_compensation_ms + residual_ms
        if abs(residual_ms) > MAX_COMPENSATION_MS or abs(recommended_ms) > MAX_COMPENSATION_MS:
            raise CalibrationError(
                "CALIBRATION_OUTLIER",
                "Sai lệch vượt 35 giây; phiên này có thể bị gián đoạn và không an toàn để học hệ số bù.",
            )
        profile_id = self.profile_id(stream_key)
        profile = self.profiles.setdefault(profile_id, {"samples": []})
        samples = profile.get("samples")
        if not isinstance(samples, list):
            samples = []
            profile["samples"] = samples
        if any(isinstance(item, dict) and item.get("sessionId") == session_id for item in samples):
            raise CalibrationError("CALIBRATION_DUPLICATE", "Phiên livestream này đã được hiệu chỉnh.")
        samples.append(
            {
                "sessionId": session_id,
                "requestedMs": requested_ms,
                "actualMs": actual_ms,
                "residualMs": residual_ms,
                "errorMs": recommended_ms,
                "createdAt": datetime.now().isoformat(timespec="seconds"),
            }
        )
        del samples[:-MAX_SAMPLES]
        recent_errors = [
            self._safe_int(item.get("errorMs"))
            for item in samples[-ESTIMATOR_WINDOW:]
            if isinstance(item, dict) and isinstance(item.get("errorMs"), int)
        ]
        estimate = round(statistics.median(recent_errors)) if recent_errors else 0
        profile["compensationMs"] = max(-MAX_COMPENSATION_MS, min(MAX_COMPENSATION_MS, estimate))
        profile["updatedAt"] = datetime.now().isoformat(timespec="seconds")
        if persist:
            self._save()
        return self.summary(stream_key)

    @staticmethod
    def _median_absolute_deviation(values: list[int]) -> int:
        if not values:
            return 0
        center = statistics.median(values)
        return round(statistics.median(abs(value - center) for value in values))

    def _load(self) -> dict[str, dict[str, Any]]:
        cleanup_stale_temps(self.path)
        for candidate in (self.path, self.backup_path):
            if not candidate.is_file():
                continue
            try:
                payload = json.loads(candidate.read_text(encoding="utf-8-sig"))
                profiles = payload.get("profiles") if isinstance(payload, dict) else None
                if isinstance(profiles, dict):
                    return {str(key): value for key, value in profiles.items() if isinstance(value, dict)}
            except (OSError, json.JSONDecodeError, TypeError, ValueError):
                continue
        return {}

    def _save(self) -> None:
        write_json_atomic(self.path, {"version": 1, "profiles": self.profiles},
                          backup_validator=_valid_profiles_document)


_valid_profiles_document = json_document_is(
    lambda payload: isinstance(payload, dict) and isinstance(payload.get("profiles"), dict))
