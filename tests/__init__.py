"""Desktop and packaging tests, independent of backend runtime tests."""

import os as _os
import tempfile as _tempfile
from pathlib import Path as _Path

# Tests never write outside the checkout, however they are started (manage.py or plain unittest).
_TEMP = _Path(__file__).resolve().parents[1] / ".runtime" / "tmp"
_TEMP.mkdir(parents=True, exist_ok=True)
for _name in ("TEMP", "TMP", "TMPDIR"):
    _os.environ[_name] = str(_TEMP)
_tempfile.tempdir = str(_TEMP)
