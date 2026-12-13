"""Load and validate the scoring rubric (``data/scoring.yaml`` or a user override)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..config import DATA_DIR, Settings

DEFAULT_RUBRIC_PATH = DATA_DIR / "scoring.yaml"
REQUIRED_SECTIONS = ("insider_buy", "congress_trade", "whale_cluster")


class RubricError(ValueError):
    pass


@dataclass(frozen=True)
class Rubric:
    version: str
    threshold: float
    alert_cooldown_hours: float
    realert_min_gain: float
    insider_buy: dict[str, Any]
    congress_trade: dict[str, Any]
    whale_cluster: dict[str, Any]
    path: str = ""


def _tiers(section: str, name: str, tiers: Any, key: str) -> None:
    if not isinstance(tiers, list) or not tiers:
        raise RubricError(f"{section}.{name} must be a non-empty list of {{{key}, points}} tiers")
    previous: float | None = None
    for tier in tiers:
        if not isinstance(tier, dict) or key not in tier or "points" not in tier:
            raise RubricError(f"{section}.{name}: every tier needs '{key}' and 'points'")
        value = float(tier[key])
        # 'min' tiers must descend and 'max' tiers must ascend, so "first match wins" is well defined.
        if previous is not None and (
            (key == "min" and value >= previous) or (key == "max" and value <= previous)
        ):
            order = "descending" if key == "min" else "ascending"
            raise RubricError(f"{section}.{name}: tiers must be in strictly {order} order of '{key}'")
        previous = value


def validate(raw: dict[str, Any]) -> None:
    for section in REQUIRED_SECTIONS:
        if not isinstance(raw.get(section), dict):
            raise RubricError(f"rubric is missing the '{section}' section")
    threshold = raw.get("threshold")
    if not isinstance(threshold, (int, float)) or not 0 <= float(threshold) <= 100:
        raise RubricError("rubric threshold must be a number between 0 and 100")
    ib, ct, wc = raw["insider_buy"], raw["congress_trade"], raw["whale_cluster"]
    _tiers("insider_buy", "size", ib.get("size"), "min")
    _tiers("insider_buy", "cluster", ib.get("cluster"), "min")
    _tiers("insider_buy", "conviction.tiers", (ib.get("conviction") or {}).get("tiers"), "min")
    if not isinstance(ib.get("role"), dict):
        raise RubricError("insider_buy.role must map role classes to points")
    _tiers("congress_trade", "amount", ct.get("amount"), "min")
    _tiers("congress_trade", "cluster", ct.get("cluster"), "min")
    _tiers("congress_trade", "freshness", ct.get("freshness"), "max")
    for key in ("base", "committee", "owner"):
        if not isinstance(ct.get(key), dict):
            raise RubricError(f"congress_trade.{key} must be a mapping")
    _tiers("whale_cluster", "wallets", wc.get("wallets"), "min")
    _tiers("whale_cluster", "size", wc.get("size"), "min")


def load_rubric(settings: Settings | None = None, path: Path | None = None) -> Rubric:
    """Load the rubric. ``settings.scoring_path`` overrides the packaged file; the environment's
    CONVERGENCE_THRESHOLD overrides the file's ``threshold`` when it differs from the default."""
    source = path or (settings.scoring_path if settings and settings.scoring_path else DEFAULT_RUBRIC_PATH)
    try:
        raw = yaml.safe_load(Path(source).read_text(encoding="utf-8"))
    except OSError as exc:
        raise RubricError(f"cannot read scoring rubric {source}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise RubricError(f"scoring rubric {source} is not valid YAML: {exc}") from exc
    if not isinstance(raw, dict):
        raise RubricError(f"scoring rubric {source} must be a mapping")
    validate(raw)
    threshold = float(raw["threshold"])
    if settings is not None and settings.convergence_threshold != 80.0:
        threshold = float(settings.convergence_threshold)  # explicit environment override
    return Rubric(
        version=str(raw.get("version", "unversioned")),
        threshold=threshold,
        alert_cooldown_hours=float(raw.get("alert_cooldown_hours", 24)),
        realert_min_gain=float(raw.get("realert_min_gain", 10)),
        insider_buy=raw["insider_buy"],
        congress_trade=raw["congress_trade"],
        whale_cluster=raw["whale_cluster"],
        path=str(source),
    )
