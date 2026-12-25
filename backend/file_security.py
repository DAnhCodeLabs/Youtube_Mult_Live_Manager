"""Native Windows ACL hardening for sensitive LiveSolis data files.

Sensitive files (stream configuration with stream keys, Drive jobs, recovery
journal, calibration and Telegram settings) receive a *protected* DACL:
SYSTEM, Administrators, the engine's own account and the account that owns the
data directory. Nothing is inherited from a permissive parent such as
ProgramData. The engine authentication token is additionally readable by
interactive users when the engine runs as SYSTEM, because the desktop UI runs
in the operator's session and must authenticate to the loopback engine.

Every operation is fail-open: a filesystem without ACL support must never stop
livestreams. Callers receive a boolean and may log the outcome.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path

SYSTEM_SID = "S-1-5-18"
ADMINISTRATORS_SID = "S-1-5-32-544"
INTERACTIVE_SID = "S-1-5-4"
FILE_LIST_READ = "0x1200a9"   # read/list/traverse/read attributes
FILE_MODIFY = "0x1301bf"      # modify without changing permissions/ownership
SENSITIVE_FILE_NAMES = (
    "streams.json", "streams.json.bak",
    "runtime-state.json", "runtime-state.json.bak",
    "drive-jobs.json", "drive-jobs.json.bak",
    "duration-calibration.json", "duration-calibration.json.bak",
    "telegram-settings.json", "telegram-settings.json.bak",
    "batch-draft.json", "batch-draft.json.bak",
)
TOKEN_FILE_NAME = "engine.token"

_SE_FILE_OBJECT = 1
_OWNER_SECURITY_INFORMATION = 0x1
_DACL_SECURITY_INFORMATION = 0x4
_PROTECTED_DACL_SECURITY_INFORMATION = 0x80000000
_TOKEN_QUERY = 0x8
_TOKEN_USER = 1

if os.name == "nt":
    from ctypes import wintypes

    _advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.ULONG)]
    _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL
    _advapi32.GetSecurityDescriptorDacl.argtypes = [
        ctypes.c_void_p, ctypes.POINTER(wintypes.BOOL), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wintypes.BOOL)]
    _advapi32.GetSecurityDescriptorDacl.restype = wintypes.BOOL
    _advapi32.SetNamedSecurityInfoW.argtypes = [
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    _advapi32.SetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.GetNamedSecurityInfoW.argtypes = [
        wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p)]
    _advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR), ctypes.POINTER(wintypes.ULONG)]
    _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    _advapi32.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.LPWSTR)]
    _advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
    _advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
    _advapi32.OpenProcessToken.restype = wintypes.BOOL
    _advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    _advapi32.GetTokenInformation.restype = wintypes.BOOL
    _kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    _kernel32.LocalFree.restype = ctypes.c_void_p


def _sid_to_string(sid: int | None) -> str:
    text = wintypes.LPWSTR()
    if not sid or not _advapi32.ConvertSidToStringSidW(sid, ctypes.byref(text)):
        raise OSError(ctypes.get_last_error(), "ConvertSidToStringSidW failed")
    try:
        return str(text.value)
    finally:
        _kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))


def current_user_sid() -> str:
    if os.name != "nt":
        return ""
    token = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(_kernel32.GetCurrentProcess(), _TOKEN_QUERY, ctypes.byref(token)):
        raise OSError(ctypes.get_last_error(), "OpenProcessToken failed")
    try:
        needed = wintypes.DWORD()
        _advapi32.GetTokenInformation(token, _TOKEN_USER, None, 0, ctypes.byref(needed))
        buffer = ctypes.create_string_buffer(max(needed.value, 64))
        if not _advapi32.GetTokenInformation(token, _TOKEN_USER, buffer, len(buffer), ctypes.byref(needed)):
            raise OSError(ctypes.get_last_error(), "GetTokenInformation failed")
        # TOKEN_USER starts with SID_AND_ATTRIBUTES { PSID Sid; DWORD Attributes; }.
        return _sid_to_string(ctypes.cast(buffer, ctypes.POINTER(ctypes.c_void_p))[0])
    finally:
        _kernel32.CloseHandle(token)


def running_as_system() -> bool:
    try:
        return current_user_sid() == SYSTEM_SID
    except OSError:
        return False


def owner_sid(path: Path) -> str:
    if os.name != "nt":
        return ""
    owner = ctypes.c_void_p()
    descriptor = ctypes.c_void_p()
    error = _advapi32.GetNamedSecurityInfoW(str(path), _SE_FILE_OBJECT, _OWNER_SECURITY_INFORMATION,
                                            ctypes.byref(owner), None, None, None, ctypes.byref(descriptor))
    if error:
        raise OSError(error, f"GetNamedSecurityInfoW failed for {path}")
    try:
        return _sid_to_string(owner.value)
    finally:
        _kernel32.LocalFree(descriptor)


def describe_dacl(path: Path) -> str:
    """Return the DACL in SDDL form (diagnostics and tests)."""
    descriptor = ctypes.c_void_p()
    dacl = ctypes.c_void_p()
    error = _advapi32.GetNamedSecurityInfoW(str(path), _SE_FILE_OBJECT, _DACL_SECURITY_INFORMATION,
                                            None, None, ctypes.byref(dacl), None, ctypes.byref(descriptor))
    if error:
        raise OSError(error, f"GetNamedSecurityInfoW failed for {path}")
    try:
        text = wintypes.LPWSTR()
        if not _advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                descriptor, 1, _DACL_SECURITY_INFORMATION, ctypes.byref(text), None):
            raise OSError(ctypes.get_last_error(), "ConvertSecurityDescriptorToStringSecurityDescriptorW failed")
        try:
            return str(text.value)
        finally:
            _kernel32.LocalFree(ctypes.cast(text, ctypes.c_void_p))
    finally:
        _kernel32.LocalFree(descriptor)


def apply_sddl(path: Path, sddl: str) -> None:
    """Replace the DACL of an existing file/directory with a protected one."""
    descriptor = ctypes.c_void_p()
    if not _advapi32.ConvertStringSecurityDescriptorToSecurityDescriptorW(sddl, 1, ctypes.byref(descriptor), None):
        raise OSError(ctypes.get_last_error(), "Invalid security descriptor")
    try:
        present = wintypes.BOOL()
        defaulted = wintypes.BOOL()
        dacl = ctypes.c_void_p()
        if not _advapi32.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(dacl), ctypes.byref(defaulted)):
            raise OSError(ctypes.get_last_error(), "GetSecurityDescriptorDacl failed")
        error = _advapi32.SetNamedSecurityInfoW(str(path), _SE_FILE_OBJECT,
                                                _DACL_SECURITY_INFORMATION | _PROTECTED_DACL_SECURITY_INFORMATION,
                                                None, None, dacl, None)
        if error:
            raise OSError(error, f"SetNamedSecurityInfoW failed for {path}")
    finally:
        _kernel32.LocalFree(descriptor)


def _trusted_sids(directory: Path) -> list[str]:
    sids = [SYSTEM_SID, ADMINISTRATORS_SID]
    for resolve in (current_user_sid, lambda: owner_sid(directory)):
        try:
            sid = resolve()
        except OSError:
            continue
        if sid and sid not in sids:
            sids.append(sid)
    return sids


def private_sddl(directory: Path) -> str:
    return "D:P" + "".join(f"(A;;FA;;;{sid})" for sid in _trusted_sids(directory))


def token_sddl(directory: Path, *, engine_is_system: bool | None = None) -> str:
    sddl = private_sddl(directory)
    if running_as_system() if engine_is_system is None else engine_is_system:
        # The packaged UI runs in the operator's (interactive or RDP) session.
        sddl += f"(A;;FR;;;{INTERACTIVE_SID})"
    return sddl


def _secure(path: Path, sddl_factory) -> bool:
    if os.name != "nt":
        try:
            os.chmod(path, 0o600)
            return True
        except OSError:
            return False
    try:
        apply_sddl(path, sddl_factory(path.parent))
        return True
    except OSError:
        return False


def secure_private_file(path: Path) -> bool:
    return _secure(path, private_sddl)


def secure_token_file(path: Path) -> bool:
    return _secure(path, token_sddl)


def secure_existing_data_files(data_root: Path) -> list[str]:
    """Re-protect sensitive files written by older versions; returns failures."""
    failures: list[str] = []
    for name in SENSITIVE_FILE_NAMES:
        candidate = data_root / name
        if candidate.is_file() and not secure_private_file(candidate):
            failures.append(name)
    token = data_root / TOKEN_FILE_NAME
    if token.is_file() and not secure_token_file(token):
        failures.append(TOKEN_FILE_NAME)
    return failures


def harden_data_root(data_root: Path) -> list[str]:
    """Packaged SYSTEM engine only: replace the legacy Users-write ACL.

    Root: SYSTEM/Administrators full, interactive users may list it.
    videos/: interactive users may add/replace their own source videos.
    logs/: interactive users may read redacted diagnostics.
    """
    if os.name != "nt":
        return []
    failures: list[str] = []
    base = f"(A;OICI;FA;;;{SYSTEM_SID})(A;OICI;FA;;;{ADMINISTRATORS_SID})"
    # Children first: they become protected, so the root's propagation below
    # leaves them alone, and the root is locked only after they exist.
    layout = (
        (data_root / "videos", f"D:P{base}(A;OICI;{FILE_MODIFY};;;{INTERACTIVE_SID})"),
        (data_root / "logs", f"D:P{base}(A;OICI;{FILE_LIST_READ};;;{INTERACTIVE_SID})"),
        (data_root, f"D:P{base}(A;;{FILE_LIST_READ};;;{INTERACTIVE_SID})"),
    )
    for directory, sddl in layout:
        try:
            directory.mkdir(parents=True, exist_ok=True)
            apply_sddl(directory, sddl)
        except OSError:
            failures.append(directory.name or str(directory))
    failures.extend(secure_existing_data_files(data_root))
    return failures
