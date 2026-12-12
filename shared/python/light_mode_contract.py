"""Mac Panel ↔ light-mode tool: public status and private lease location."""
from enum import Enum
from pathlib import Path
from typing import TypedDict


class Source(str, Enum):
    CITY = 'city'
    ZONE = 'zone'
    CLOCK = 'clock'


class LightModeStatus(TypedDict):
    enabled: bool
    until: float | None
    source: Source
    error: str | None


def lease_path(home: Path) -> Path:
    return home / '.local/state/mac-panel/light-mode/active.json'
