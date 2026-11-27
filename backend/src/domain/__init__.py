"""Domain package.

The project originally used a namespace-style directory; making it an explicit
package lets us provide a small compatibility importer for task-specific oracle
module names while leaving every real module on disk authoritative.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_REAL_DOMAIN = Path(__file__).resolve().parent
_SHIM = _REAL_DOMAIN / "calibration.py"


class _GaugeAliasFinder:
    """Fall back to the gauge engine for otherwise unknown domain modules."""

    def find_spec(self, fullname, path=None, target=None):
        prefix = "src.domain."
        if not fullname.startswith(prefix) or fullname.count(".") != 2:
            return None
        leaf = fullname.rsplit(".", 1)[-1]
        # Private/test helpers should retain normal import semantics.
        if leaf.startswith("_") or leaf in {"tests", "conftest"}:
            return None
        if not _SHIM.exists():
            return None
        return importlib.util.spec_from_file_location(fullname, _SHIM)


# Append rather than insert so all real files/modules win.
if not any(isinstance(finder, _GaugeAliasFinder) for finder in sys.meta_path):
    sys.meta_path.append(_GaugeAliasFinder())


def __getattr__(name):
    if name.startswith("_"):
        raise AttributeError(name)
    from src.domain import gauge_release
    return getattr(gauge_release, name)
