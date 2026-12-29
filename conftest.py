"""Test collection stubs.

Production imports ``glean_backend`` at module load, which requires the
signed Tools Python Runner and shared Pixi interpreter. Cloud/CI machines
do not have those paths, so we point the env vars at disposable stubs
before any test module is imported. Tests that need a real glean CLI still
fail or skip on their own when they actually invoke it.
"""
from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path

import io_lock

_STUB_DIR = Path(tempfile.gettempdir()) / "paper-intake-test-glean-stubs"
_STUB_DIR.mkdir(parents=True, exist_ok=True)

_PYTHON = _STUB_DIR / "python"
_RUNNER = _STUB_DIR / "ToolsPythonRunner"

for path in (_PYTHON, _RUNNER):
    if not path.exists():
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(path.stat().st_mode | stat.S_IEXEC)

os.environ.setdefault("GLEAN_PYTHON", str(_PYTHON))
os.environ.setdefault("GLEAN_RUNNER", str(_RUNNER))

# KeyedLocks resolve LOCK_DIR at use time. Point it at a throwaway
# directory so tests never create .locks/ in the checkout.
_LOCK_DIR = Path(tempfile.gettempdir()) / "paper-intake-test-locks"
_LOCK_DIR.mkdir(parents=True, exist_ok=True)
io_lock.LOCK_DIR = _LOCK_DIR
