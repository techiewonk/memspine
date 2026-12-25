"""Put ``scripts/verification`` on the path so each file here also runs on its own."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "scripts/verification"))
