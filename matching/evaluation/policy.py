"""Routes shared by production and replay."""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from matching.config import DATA_DIR

Route = Literal["drop", "judge", "auto"]


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def sku_id(name: str, ean: str | None, sheet: str, category: str) -> str:
    return digest([name, ean, sheet, category])[:24]


def storage_path() -> Path:
    return Path(os.environ.get("DATA_DIR") or DATA_DIR) / "matches" / "evaluation.sqlite3"


@dataclass(frozen=True)
class Thresholds:
    gray: float
    black: float | None = None

    def __post_init__(self) -> None:
        if not -1 <= self.gray <= 1 or (self.black is not None and not self.gray < self.black <= 1):
            raise ValueError("thresholds must satisfy -1 <= gray < black <= 1 (black may be disabled)")

    @classmethod
    def from_env(cls) -> Thresholds | None:
        gray = os.environ.get("MATCH_GRAY_THRESHOLD", "").strip()
        black = os.environ.get("MATCH_BLACK_THRESHOLD", "").strip()
        if black and not gray:
            raise ValueError("MATCH_BLACK_THRESHOLD requires MATCH_GRAY_THRESHOLD")
        return cls(float(gray), float(black) if black else None) if gray else None

    def route(self, line: dict) -> Route:
        candidates = line.get("candidates") or []
        if not candidates:
            return "drop"
        score = line.get("primary_score")
        primary = candidates[0]
        if score is None:
            return "judge"
        if score < self.gray:
            return "drop"
        if (
            self.black is not None and score >= self.black
            and not line.get("catalog_exclusion")
            and primary["status"] == "match"
            and not primary["differences"] and not primary["missing"]
        ):
            return "auto"
        return "judge"
