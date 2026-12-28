"""Load shipped JSON register maps from inside the package."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

_MAP_DIR = Path(__file__).parent.parent / "registers"


def load(map_id: str) -> Mapping[str, Any]:
    path = _MAP_DIR / f"{map_id}.json"
    if not path.is_file():
        available = ", ".join(sorted(p.stem for p in _MAP_DIR.glob("*.json"))) or "(none)"
        raise FileNotFoundError(f"no built-in map {map_id!r}; available: {available}")
    result: Mapping[str, Any] = json.loads(path.read_text())
    return result


def ids() -> list[str]:
    return sorted(p.stem for p in _MAP_DIR.glob("*.json"))
