#!/usr/bin/env python3
"""Compatibility shim for the canonical metrics CLI in ``metrics/``."""

from __future__ import annotations

import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
if str(REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(REPOSITORY_ROOT))

from metrics.architecture_metrics import (  # noqa: E402
    CSV_HEADER,
    ModuleMetrics,
    calculate_metrics,
    main,
    render_csv,
    render_html,
    render_svg,
)

__all__ = [
    "CSV_HEADER",
    "ModuleMetrics",
    "calculate_metrics",
    "main",
    "render_csv",
    "render_html",
    "render_svg",
]

if __name__ == "__main__":
    raise SystemExit(main())
