"""Read-only bounded source freshness checker; explicit atomic manifest update."""
from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

ROOTS = ("backend", "streamnexa_ui", "tests", "build", "devtools")
MAPS = ("README.md", "SYSTEM-MAP.md", "MODULE-MAP.md", "DEPENDENCY-MAP.md", "DATA-FLOW.md",
        "BUILD-TEST-MAP.md", "AUDIT-WORKFLOW.md", "VALIDATION.md", "validate-map.py")
EXTENSIONS = {".py", ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".css", ".json", ".mjs",
              ".cjs", ".ps1", ".wxs", ".toml", ".yaml", ".yml", ".bat", ".cmd", ".vbs"}
EXCLUDED = re.compile(r"^(\.git|\.venv|node_modules|\.runtime|dist|dist-electron|artifacts|chromium|data|bin|logs|videos|temp|assets|__pycache__|.*\.egg-info|bdist\..*|.*cache.*)$", re.I)
DATA_FILES = {name + ".json" for name in ("streams", "runtime-state", "drive-jobs", "duration-calibration", "telegram-settings")}


def _is_link(path: Path) -> bool:
    """Symlink or NTFS junction; Path.is_junction exists only on Python >= 3.12."""
    if path.is_symlink():
        return True
    checker = getattr(path, "is_junction", None)
    if checker is not None:
        return checker()
    try:
        return bool(getattr(os.lstat(path), "st_reparse_tag", 0) == 0xA0000003)
    except OSError:
        return False


def source_files(root: Path) -> list[Path]:
    selected = set()
    for entry in root.iterdir():
        if entry.is_file() and not entry.is_symlink() and (entry.name in {".gitignore", "README.txt", "requirements-ui.txt"}
                or entry.suffix.lower() in EXTENSIONS - {".json"}):
            selected.add(entry)
    for name in ROOTS:
        base = root / name
        if not base.is_dir() or _is_link(base):
            continue
        for directory, names, files in os.walk(base, followlinks=False):
            parent = Path(directory)
            names[:] = [name for name in names if not EXCLUDED.fullmatch(name)
                        and not _is_link(parent / name)]
            for name in files:
                path = parent / name
                if path.suffix.lower() in EXTENSIONS and name not in DATA_FILES and not path.is_symlink():
                    selected.add(path)
    return sorted(selected, key=lambda path: path.relative_to(root).as_posix().encode("utf-16-be"))


def state(root: Path) -> dict:
    files = {path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest() for path in source_files(root)}
    signature = "\n".join(f"{name}={digest}" for name, digest in files.items())
    return {"sourceFileCount": len(files), "aggregateSha256": hashlib.sha256(signature.encode()).hexdigest(), "files": files}


def check(root: Path, update: bool = False) -> int:
    root = root.resolve()
    context = root / "docs/ai-context"
    missing = [name for name in MAPS if not (context / name).is_file()]
    if not (root / "AGENTS.md").is_file():
        missing.append("../../AGENTS.md")
    if missing:
        print("ARCHITECTURE_MAP_INCOMPLETE")
        for name in missing: print("MISSING " + name)
        return 3
    current = state(root)
    path = context / "audit-manifest.json"
    if update:
        payload = {"schemaVersion": 1, "auditedAt": datetime.now().astimezone().date().isoformat(),
                   "description": "Architecture-relevant source baseline; excludes generated artifacts, binaries, dependencies, secrets and runtime data.", **current}
        descriptor, temporary = tempfile.mkstemp(prefix=".audit-manifest.", suffix=".tmp", dir=context)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2)
                handle.write("\n"); handle.flush(); os.fsync(handle.fileno())
            os.replace(temporary, path)
        finally:
            Path(temporary).unlink(missing_ok=True)
        print("ARCHITECTURE_MANIFEST_UPDATED")
        print(f"files={current['sourceFileCount']} aggregate={current['aggregateSha256']}")
        return 0
    if not path.is_file():
        print("ARCHITECTURE_MAP_MISSING_MANIFEST"); return 3
    try:
        previous = json.loads(path.read_text(encoding="utf-8-sig"))
        files = previous["files"]
        if (previous["schemaVersion"] != 1 or not isinstance(files, dict) or len(files) != previous["sourceFileCount"]
                or re.fullmatch("[a-f0-9]{64}", previous["aggregateSha256"]) is None
                or any(not isinstance(v, str) or re.fullmatch("[a-f0-9]{64}", v) is None for v in files.values())):
            raise ValueError("Invalid manifest")
    except (ValueError, KeyError, TypeError):
        print("ARCHITECTURE_MAP_INVALID_MANIFEST"); return 3
    if files == current["files"] and previous["aggregateSha256"] == current["aggregateSha256"]:
        print("ARCHITECTURE_MAP_CURRENT")
        print(f"auditedAt={previous['auditedAt']} files={len(files)} aggregate={current['aggregateSha256']}")
        return 0
    print("ARCHITECTURE_MAP_STALE")
    for kind, names in (("ADDED", current["files"].keys() - files.keys()),
                        ("CHANGED", [name for name in files.keys() & current["files"].keys() if files[name] != current["files"][name]]),
                        ("REMOVED", files.keys() - current["files"].keys())):
        for name in sorted(names): print(kind + " " + name)
    print(f"baselineAggregate={previous['aggregateSha256']} currentAggregate={current['aggregateSha256']}")
    return 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--update-manifest", action="store_true")
    args = parser.parse_args()
    try:
        return check(args.root, args.update_manifest)
    except OSError as exc:
        print(f"ARCHITECTURE_MAP_CHECK_FAILED: {type(exc).__name__}")
        return 3


if __name__ == "__main__":
    raise SystemExit(main())
