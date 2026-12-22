"""Conservative static PE checks; actual target Windows execution is still required."""
from __future__ import annotations

import hashlib
from pathlib import Path
from build.legacy_ucrt import LEGACY_UCRT_HASHES

WINDOWS10_ONLY_IMPORTS = {
    "SetThreadDescription", "GetThreadDescription", "GetDpiForWindow", "GetDpiForSystem",
    "SetThreadDpiAwarenessContext", "GetSystemMetricsForDpi", "AdjustWindowRectExForDpi",
    "GetTempPath2W", "GetTempPath2A", "IsWow64Process2", "VirtualAlloc2", "VirtualAlloc2FromApp",
}


def check_header(machine: int, os_version: tuple[int, int], subsystem_version: tuple[int, int], imports: set[str], label: str,
                 *, pinned_ucrt_bridge: bool = False) -> None:
    if machine != 0x8664:
        raise RuntimeError(f"Non-x64 PE payload: {label}")
    if not pinned_ucrt_bridge and (os_version > (6, 3) or subsystem_version > (6, 3)):
        raise RuntimeError(f"PE minimum Windows exceeds Server 2012 R2: {label}")
    unavailable = imports & WINDOWS10_ONLY_IMPORTS
    if unavailable:
        raise RuntimeError(f"Windows 10-only hard imports in {label}: {sorted(unavailable)}")


def validate_pe_tree(root: Path) -> dict:
    import pefile
    checked = 0
    unique = set()
    max_os = (0, 0)
    bridge_count = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in {".exe", ".dll", ".pyd"}:
            continue
        checked += 1
        with path.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        if digest in unique:
            continue
        unique.add(digest)
        image = pefile.PE(str(path), fast_load=True)
        try:
            image.parse_data_directories(directories=[pefile.DIRECTORY_ENTRY["IMAGE_DIRECTORY_ENTRY_IMPORT"]])
            imports = {item.name.decode("ascii") for entry in getattr(image, "DIRECTORY_ENTRY_IMPORT", [])
                       for item in entry.imports if item.name}
            header = image.OPTIONAL_HEADER
            os_version = (header.MajorOperatingSystemVersion, header.MinorOperatingSystemVersion)
            subsystem = (header.MajorSubsystemVersion, header.MinorSubsystemVersion)
            bridge = LEGACY_UCRT_HASHES.get(path.name.lower()) == digest
            check_header(image.FILE_HEADER.Machine, os_version, subsystem, imports, path.relative_to(root).as_posix(),
                         pinned_ucrt_bridge=bridge)
            if bridge: bridge_count += 1
            else: max_os = max(max_os, os_version, subsystem)
        finally:
            image.close()
    if not checked:
        raise RuntimeError("No PE payload to validate")
    return {"peFiles": checked, "uniquePeFiles": len(unique), "maxNonBridgeDeclaredWindows": list(max_os),
            "uniquePinnedUcrtBridges": bridge_count,
            "scope": "x64, selected hard imports, non-bridge PE versions; 41 hash-pinned official downlevel UCRT DLLs have PE 10.0 headers; not a complete API proof"}
