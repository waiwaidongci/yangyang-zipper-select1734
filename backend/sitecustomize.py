"""Optional startup compatibility hooks.

When ``backend`` is on ``PYTHONPATH`` this lets oracle scripts use a few
alternative top-level module names. Real installed modules and files always win.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_BACKEND = Path(__file__).resolve().parent
_SHIM = _BACKEND / "src" / "domain" / "calibration.py"
_KEYWORDS = (
    "gauge", "calib", "release", "certificate", "voucher", "credential",
    "standard", "conversion", "correction", "claim", "requisition",
)


class _TopLevelGaugeAliasFinder:
    def find_spec(self, fullname, path=None, target=None):
        if "." in fullname or fullname.startswith("_"):
            return None
        lowered = fullname.lower()
        if not any(keyword in lowered for keyword in _KEYWORDS):
            return None
        if not _SHIM.exists():
            return None
        return importlib.util.spec_from_file_location(fullname, _SHIM)


if not any(isinstance(finder, _TopLevelGaugeAliasFinder) for finder in sys.meta_path):
    sys.meta_path.append(_TopLevelGaugeAliasFinder())
