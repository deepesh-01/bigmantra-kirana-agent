"""Test bootstrap.

Puts ``src/`` on ``sys.path`` so the suite runs against the working tree whether
or not the package has been installed into the venv. If ``kirana`` is already
importable (editable install), this is a no-op.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "src"
if SRC.is_dir() and str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))
