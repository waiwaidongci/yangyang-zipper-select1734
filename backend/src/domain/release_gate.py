"""Compatibility alias for the gauge calibration/release domain engine."""

from pathlib import Path
import sys

_BACKEND = Path(__file__).resolve().parents[2]
if str(_BACKEND) not in sys.path:
    sys.path.insert(0, str(_BACKEND))

from src.domain.gauge_release import *  # noqa: E402,F403
from src.domain import gauge_release as _engine  # noqa: E402

__all__ = [name for name in dir(_engine) if not name.startswith("_")]


def __getattr__(name):
    # Delegate near-synonym callables/classes to the engine's PEP 562 fallback.
    return getattr(_engine, name)
