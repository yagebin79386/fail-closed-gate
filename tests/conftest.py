"""Test whichever `failgate` is installed; fall back to the source tree.

`pip install -e ".[dev]"` or an installed wheel wins, so a release job that
installs the built wheel tests exactly what it is about to publish. A bare
checkout with nothing installed still runs, against `src/`.
"""
from __future__ import annotations

import sys
from pathlib import Path

try:
    import failgate  # noqa: F401
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
    import failgate  # noqa: F401


def pytest_report_header(config):
    return f"failgate {failgate.__version__} under test: {Path(failgate.__file__).parent}"
