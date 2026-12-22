"""Prepare the private PSF Python 3.10 UI runtime without installing system Python."""
from __future__ import annotations

import subprocess
import sys

from build.private_runtime import ROOT, UI, ensure_runtime, local_environment


def main() -> None:
    interpreter = ensure_runtime(UI)
    environment = local_environment()
    # pip runs from the backend venv and targets the separate UI interpreter.
    subprocess.run([sys.executable, "-m", "pip", "--python", str(interpreter), "install", "--quiet", "--no-warn-script-location", "--upgrade", "pip==26.3"],
                   check=True, env=environment)
    subprocess.run([sys.executable, "-m", "pip", "--python", str(interpreter), "install", "--quiet", "--no-warn-script-location",
                    "-r", str(ROOT / "requirements-ui.txt")], check=True, env=environment)
    print("UI_RUNTIME_READY: Python 3.10.11 / PySide2 5.15.2.1")


if __name__ == "__main__":
    main()
