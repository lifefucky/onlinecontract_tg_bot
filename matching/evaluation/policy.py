"""Routes shared by production and replay."""

from __future__ import annotations

import hashlib
import json
import os
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from matching.config import DATA_DIR, REPO_ROOT

Route = Literal["drop", "judge", "auto"]


def canonical_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def sku_id(name: str, ean: str | None, sheet: str, category: str) -> str:
    return digest([name, ean, sheet, category])[:24]


def storage_path() -> Path:
    return Path(os.environ.get("DATA_DIR") or DATA_DIR) / "matches" / "evaluation.sqlite3"


DELIVERY_POLICY_PATH = REPO_ROOT / "config" / "matching.toml"


@dataclass(frozen=True)
class DeliveryPolicy:
    version: str
    thresholds: Thresholds | None
    calls_per_poll: int | None


def load_delivery_policy(path: Path) -> DeliveryPolicy:
    try:
        raw = path.read_bytes()
    except OSError:
        raise ValueError("config/matching.toml is missing or unreadable") from None
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except ValueError:
        raise ValueError("config/matching.toml is not valid UTF-8 TOML") from None
    if type(data.get("schema_version")) is not int or data["schema_version"] != 1:
        raise ValueError("config/matching.toml requires schema_version = 1")
    version = hashlib.sha256(raw).hexdigest()
    if data.get("mode") == "legacy" and data.keys() == {"schema_version", "mode"}:
        return DeliveryPolicy(version, None, None)
    required = {"schema_version", "mode", "gray", "calls_per_poll"}
    if data.get("mode") != "cascade" or not required <= data.keys() <= required | {"black"}:
        raise ValueError("config/matching.toml must define a valid cascade or explicit legacy policy")
    gray, black, budget = data["gray"], data.get("black"), data["calls_per_poll"]
    if type(gray) not in (int, float) or (black is not None and type(black) not in (int, float)):
        raise ValueError("gray and black must be numbers")
    if type(budget) is not int or budget < 1:
        raise ValueError("calls_per_poll must be a positive integer")
    return DeliveryPolicy(version, Thresholds(gray, black), budget)


@dataclass(frozen=True)
class Thresholds:
    gray: float
    black: float | None = None

    def __post_init__(self) -> None:
        if not -1 <= self.gray <= 1 or (self.black is not None and not self.gray < self.black <= 1):
            raise ValueError("thresholds must satisfy -1 <= gray < black <= 1 (black may be disabled)")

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
