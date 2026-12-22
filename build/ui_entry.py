"""Nuitka desktop entry point; keep backend packages out of the UI image."""
from streamnexa_ui.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main())
