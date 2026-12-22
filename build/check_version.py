from __future__ import annotations

import re
from build.metadata import ROOT, get_version


def main() -> None:
    version = get_version()
    if re.fullmatch(r"\d+\.\d+\.\d+", version) is None:
        raise RuntimeError("Invalid version in pyproject.toml")
    if 'Version="$(var.ProductVersion)"' not in (ROOT / "build/installer.wxs").read_text(encoding="utf-8"):
        raise RuntimeError("MSI version must be supplied by pyproject.toml")
    for relative in ("build/build_engine.py", "build/build_ui.py"):
        if "get_version" not in (ROOT / relative).read_text(encoding="utf-8"):
            raise RuntimeError(f"Version is not centralized: {relative}")
    print(f"VERSION_GATE_GREEN: {version}")


if __name__ == "__main__":
    main()
