#!/usr/bin/env python3
"""Compatibility entry point; the implementation lives in chofam-deploy/gcp."""
from pathlib import Path
import runpy
import sys

_CANONICAL = Path(__file__).resolve().parents[2] / "chofam-deploy/gcp/registry_budget.py"
if not _CANONICAL.is_file():
    raise RuntimeError("chofam-deploy/gcp/registry_budget.py is required")
_exports = runpy.run_path(str(_CANONICAL))
globals().update({key: value for key, value in _exports.items() if not key.startswith("__")})

if __name__ == "__main__":
    sys.exit(main())
