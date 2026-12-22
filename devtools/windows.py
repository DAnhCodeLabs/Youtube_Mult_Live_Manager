"""Windows trust and COM operations without shell-language scripts."""
from __future__ import annotations

import ctypes
from ctypes import wintypes as w
from pathlib import Path
import subprocess
import uuid


def verify_authenticode(path: Path, expected_publisher: str) -> None:
    class FileInfo(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("path", w.LPCWSTR), ("handle", w.HANDLE), ("subject", ctypes.c_void_p)]
    class TrustData(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("policy", ctypes.c_void_p), ("sip", ctypes.c_void_p),
                    ("ui", w.DWORD), ("revocation", w.DWORD), ("choice", w.DWORD),
                    ("file", ctypes.POINTER(FileInfo)), ("action", w.DWORD), ("state", w.HANDLE),
                    ("url", w.LPCWSTR), ("flags", w.DWORD), ("context", w.DWORD), ("settings", ctypes.c_void_p)]
    trust = ctypes.WinDLL("wintrust", use_last_error=True)
    trust.WinVerifyTrust.argtypes = [w.HWND, ctypes.c_void_p, ctypes.POINTER(TrustData)]
    trust.WinVerifyTrust.restype = w.LONG
    action = ctypes.create_string_buffer(uuid.UUID("00AAC56B-CD44-11D0-8CC2-00C04FC295EE").bytes_le)
    file = FileInfo(ctypes.sizeof(FileInfo), str(path.resolve()), None, None)
    data = TrustData(size=ctypes.sizeof(TrustData), ui=2, choice=1, file=ctypes.pointer(file), action=1)
    try:
        result = trust.WinVerifyTrust(None, action, ctypes.byref(data))
        if result != 0:
            raise RuntimeError(f"Runtime Authenticode trust failed: 0x{result & 0xffffffff:08x}")
        # The archive is independently checksum-pinned. Verify publisher from
        # the trusted provider's primary signer certificate, not arbitrary certs.
        trust.WTHelperProvDataFromStateData.argtypes = [w.HANDLE]
        trust.WTHelperProvDataFromStateData.restype = ctypes.c_void_p
        class Signer(ctypes.Structure):
            _fields_ = [("size", w.DWORD), ("time", w.FILETIME), ("count", w.DWORD), ("chain", ctypes.c_void_p)]
        class Certificate(ctypes.Structure):
            _fields_ = [("size", w.DWORD), ("context", ctypes.c_void_p)]
        trust.WTHelperGetProvSignerFromChain.argtypes = [ctypes.c_void_p, w.DWORD, w.BOOL, w.DWORD]
        trust.WTHelperGetProvSignerFromChain.restype = ctypes.POINTER(Signer)
        signer = trust.WTHelperGetProvSignerFromChain(trust.WTHelperProvDataFromStateData(data.state), 0, False, 0)
        if not signer or not signer.contents.count:
            raise RuntimeError("Runtime signer certificate missing")
        certificate = ctypes.cast(signer.contents.chain, ctypes.POINTER(Certificate)).contents
        crypto = ctypes.WinDLL("crypt32", use_last_error=True)
        crypto.CertGetNameStringW.argtypes = [ctypes.c_void_p, w.DWORD, w.DWORD, ctypes.c_void_p, w.LPWSTR, w.DWORD]
        crypto.CertGetNameStringW.restype = w.DWORD
        publisher = ctypes.create_unicode_buffer(512)
        crypto.CertGetNameStringW(certificate.context, 4, 0, None, publisher, len(publisher))
        if publisher.value != expected_publisher:
            raise RuntimeError(f"Unexpected runtime publisher: {publisher.value}")
    finally:
        data.action = 2  # WTD_STATEACTION_CLOSE, including a failed verify.
        trust.WinVerifyTrust(None, action, ctypes.byref(data))


def verify_psf_signature(path: Path) -> None:
    verify_authenticode(path, "Python Software Foundation")


def shell_execute_elevated(executable: Path, arguments: list[str], directory: Path) -> int | None:
    """Run one command as administrator and wait; None when the user refuses the Windows prompt."""
    class ExecuteInfo(ctypes.Structure):
        _fields_ = [("size", w.DWORD), ("mask", w.ULONG), ("window", w.HWND), ("verb", w.LPCWSTR), ("file", w.LPCWSTR),
                    ("parameters", w.LPCWSTR), ("directory", w.LPCWSTR), ("show", ctypes.c_int), ("instance", w.HINSTANCE),
                    ("id_list", ctypes.c_void_p), ("class_name", w.LPCWSTR), ("class_key", w.HKEY), ("hot_key", w.DWORD),
                    ("icon", w.HANDLE), ("process", w.HANDLE)]
    shell = ctypes.WinDLL("shell32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    shell.ShellExecuteExW.argtypes = [ctypes.POINTER(ExecuteInfo)]
    shell.ShellExecuteExW.restype = w.BOOL
    kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
    kernel.GetExitCodeProcess.argtypes = [w.HANDLE, ctypes.POINTER(w.DWORD)]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    info = ExecuteInfo(size=ctypes.sizeof(ExecuteInfo), mask=0x40 | 0x100, verb="runas", file=str(executable),  # keep handle, no async
                       parameters=subprocess.list2cmdline(arguments), directory=str(directory), show=0)
    if not shell.ShellExecuteExW(ctypes.byref(info)):
        error = ctypes.get_last_error()
        if error == 1223:  # ERROR_CANCELLED
            return None
        raise ctypes.WinError(error)
    try:
        code = w.DWORD(1)
        if kernel.WaitForSingleObject(info.process, 120_000) == 0:
            kernel.GetExitCodeProcess(info.process, ctypes.byref(code))
        return int(code.value)
    finally:
        kernel.CloseHandle(info.process)


def validate_task_xml(xml: str) -> None:
    from comtypes.client import CreateObject
    service = CreateObject("Schedule.Service", dynamic=True)
    service.Connect()
    definition = service.NewTask(0)
    definition.XmlText = xml  # In-memory parsing only; never register a task.


def msi_property(path: Path, name: str) -> str:
    if name not in {"ProductName", "ProductVersion"}:
        raise ValueError("Unsupported MSI property")
    from comtypes.client import CreateObject
    installer = CreateObject("WindowsInstaller.Installer", dynamic=True)
    database = installer.OpenDatabase(str(path.resolve()), 0)
    view = database.OpenView(f"SELECT `Value` FROM `Property` WHERE `Property`='{name}'")
    try:
        view.Execute()
        record = view.Fetch()
        if record is None:
            raise RuntimeError(f"MSI property missing: {name}")
        return str(record.StringData[1])
    finally:
        view.Close()
