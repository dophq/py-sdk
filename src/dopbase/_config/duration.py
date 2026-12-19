from __future__ import annotations

import math
import re
from datetime import timedelta

from dopbase.errors import DopbaseConfigError

Duration = float | int | str | timedelta
"""Milliseconds, as in the Node SDK, a ``timedelta``, or a string such as ``'500ms'``, ``'30s'``, ``'5m'``, ``'1h'`` or ``'7d'``."""

_UNITS = {"ms": 0.001, "s": 1.0, "m": 60.0, "h": 3600.0, "d": 86400.0}
_PATTERN = re.compile(r"(\d+(?:\.\d+)?)(ms|s|m|h|d)", re.ASCII)


def parse_duration(value: Duration, option: str) -> float:
    """Returns seconds."""
    # bool is an int subclass; `ttl=True` is a mistake, not one millisecond.
    if isinstance(value, int | float) and not isinstance(value, bool):
        if math.isfinite(value) and value >= 0:
            return value / 1000
    elif isinstance(value, timedelta):
        if value >= timedelta(0):
            return value.total_seconds()
    elif isinstance(value, str):
        match = _PATTERN.fullmatch(value.strip())
        if match:
            return float(match[1]) * _UNITS[match[2]]
    raise DopbaseConfigError(
        f"{option} must be a number of milliseconds or a duration like '30s', '5m' or '1h'."
    )
