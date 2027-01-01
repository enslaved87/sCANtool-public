"""Hide vehicle serial numbers in text that people post."""

from __future__ import annotations

import re

_VIN_SHAPED = re.compile(r"(?<![A-Z0-9])(?=[A-Z0-9]*[A-Z])(?=[A-Z0-9]*[0-9])[A-Z0-9]{17}(?![A-Z0-9])")


def redact_vins(text: str) -> str:
    """Hide the serial part of anything shaped like a VIN.

    2026-12-28: read trace files are what people post when they ask for
    help. The first ten characters (maker, model, year) stay readable.
    """
    return _VIN_SHAPED.sub(lambda m: m.group(0)[:10] + "*" * 7, text or "")
