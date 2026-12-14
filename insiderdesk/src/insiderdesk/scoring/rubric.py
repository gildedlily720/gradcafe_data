"""Load and validate the scoring rubric (``data/scoring.yaml`` or a user override)."""

from __future__ import annotations

import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from ..config import DATA_DIR, Settings

DEFAULT_RUBRIC_PATH = DATA_DIR / "scoring.yaml"
REQUIRED_SECTIONS = ("insider_buy", "congress_trade", "whale_cluster")
# A cool-down longer than this is no different in practice, and the date arithmetic that counts it
# back from a signal's first record must stay inside the calendar.
MAX_COOLDOWN_HOURS = 876_000.0  # 100 years

# What the scorer (and CONVERGENCE) read from each section besides its tier lists. A plain number
# may be left out (it counts 0 then, or its default), but one that is there must be a number.
NUMBERS = {
    "insider_buy": (
        "base", "cluster_min_usd", "timely", "late", "congress_overlap", "congress_committee_overlap"
    ),
    "congress_trade": ("leadership", "late", "option", "insider_overlap"),
    "whale_cluster": ("base",),
}  # fmt: skip
# Mappings of names to points: (name, whether the scorer needs it).
POINT_MAPS = {
    "insider_buy": (("role", True), ("penalties", False)),
    "congress_trade": (("base", True), ("committee", True), ("owner", True)),
    "whale_cluster": (("rank", False),),
}
# Whale rules the scorer applies only when they are set, and the numbers each one then needs.
WHALE_RULES = {
    "price_room.informative": ("low", "high", "points"),
    "price_room.near_certain": ("above", "points"),
    "price_room.long_shot": ("below", "points"),
    "tight": ("within_seconds", "points"),
    "every_wallet_meaningful": ("min_usd", "points"),
    "opposing": ("per_wallet", "floor"),
    "thin_market": ("below_liquidity_usd", "points"),
    "dissolved": ("points",),
    "contradicted_on_chain": ("points",),
}
# The terminal serves each section as it is (/api/rubric), and an alias can repeat a part of it any
# number of times: more values than this, counting every repeat, is no rubric anyone wrote by hand.
MAX_SECTION_VALUES = 100_000
_NOT_JSON = "which JSON cannot carry (the terminal serves the rubric as JSON)"


class RubricError(ValueError):
    """A rubric that cannot be used, and why. A lone surrogate in the message (from a file name that
    is not UTF-8, say) is written as its escape, so that the message can always be printed and served."""

    def __init__(self, message: str = "") -> None:
        super().__init__(message.encode("utf-8", "backslashreplace").decode("utf-8"))


class _Loader(yaml.SafeLoader):
    """``yaml.safe_load``'s loader, except that a value the parser cannot build (an impossible date
    such as 2026-13-01, ``!!float ten``, ``!!bool maybe``) is a YAML error naming its line, not a
    ValueError or KeyError from inside the parser."""

    def construct_object(self, node: yaml.Node, deep: bool = False) -> Any:
        try:
            return super().construct_object(node, deep=deep)
        except (yaml.YAMLError, RecursionError):
            raise
        except Exception as exc:
            what = f"the value {node.value!r}" if isinstance(node, yaml.ScalarNode) else f"this {node.id}"
            raise yaml.constructor.ConstructorError(
                None, None, f"cannot read {what} ({type(exc).__name__}: {exc})", node.start_mark
            ) from exc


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


def _number(value: Any, field: str, *, minimum: float | None = None, maximum: float | None = None) -> float:
    """A numeric field of the rubric as a float. An empty field, text that is not a number, a list,
    yes/no or a value that is not finite (or outside ``minimum`` and ``maximum``) raises RubricError
    naming the field: the error every caller that handles a bad rubric expects (CONVERGENCE, BRIEF,
    ``doctor``, the terminal). A number YAML reads as text, such as 1e6, is still a number, as it is
    to the scorer."""
    number = math.nan
    if isinstance(value, (int, float, str)) and not isinstance(value, bool):
        try:
            number = float(value)
        except (ValueError, OverflowError):  # text that is not a number; an integer too large for a float
            pass
    bounds = []
    if minimum is not None:
        bounds.append(f"at least {minimum:g}")
    if maximum is not None:
        bounds.append(f"at most {maximum:g}")
    outside = (minimum is not None and number < minimum) or (maximum is not None and number > maximum)
    if not math.isfinite(number) or outside:
        bound = f" of {' and '.join(bounds)}" if bounds else ""
        raise RubricError(
            f"{field} must be a number{bound}; it is {'empty' if value is None else _shown(value)}"
        )
    return number


_TEN_TO: dict[int, int] = {}  # 10 to the power of a digit limit, computed once per limit


def _long_integer(value: Any) -> str | None:
    """What an integer too long to write out as text is (Python writes at most
    ``sys.get_int_max_str_digits()`` digits; YAML builds longer ones from hexadecimal), else None.
    It is compared with a power of ten rather than written out, which is slow for a long one, and a
    rubric can repeat one through aliases tens of thousands of times."""
    if isinstance(value, int) and not isinstance(value, bool):
        digits = getattr(sys, "get_int_max_str_digits", lambda: 0)()  # 0: no limit (before 3.10.7)
        if digits and digits not in _TEN_TO:
            _TEN_TO[digits] = 10**digits
        if digits and abs(value) >= _TEN_TO[digits]:
            return f"an integer of more than {digits:,} digits"
    return None


def _shown(value: Any) -> str:
    """A value as a message quotes it: its repr, or what it is when it has none."""
    kind = "mapping" if isinstance(value, dict) else type(value).__name__
    try:
        return repr(value)
    except RecursionError:
        return f"a {kind} nested too deep to write out"
    except ValueError:  # an integer too long to write out, or a list or mapping holding one
        return _long_integer(value) or f"a {kind} holding an integer too long to write out"


def _points(section: str, name: str, value: Any, *, required: bool) -> None:
    """A mapping of names to points (role classes, owners, penalties, ...)."""
    if not value and not required:
        return  # left out: none of its points apply
    if not isinstance(value, dict):
        what = "role classes" if name == "role" else "names"
        raise RubricError(f"{section}.{name} must map {what} to points")
    for key, points in value.items():
        _number(points, f"{section}.{name}.{key}")


def _rule(section: str, name: str, value: Any, fields: tuple[str, ...]) -> None:
    """A rule the scorer applies only when it is set; then it needs every one of its numbers."""
    if not value:
        return  # left out: the rule is off
    if not isinstance(value, dict) or any(field not in value for field in fields):
        raise RubricError(f"{section}.{name} must be a mapping with {', '.join(fields)}")
    for field in fields:
        _number(value[field], f"{section}.{name}.{field}")


def _tiers(section: str, name: str, tiers: Any, key: str) -> None:
    if not isinstance(tiers, list) or not tiers:
        raise RubricError(f"{section}.{name} must be a non-empty list of {{{key}, points}} tiers")
    previous: float | None = None
    for tier in tiers:
        if not isinstance(tier, dict) or key not in tier or "points" not in tier:
            raise RubricError(f"{section}.{name}: every tier needs '{key}' and 'points'")
        value = _number(tier[key], f"{section}.{name}: '{key}'")
        _number(tier["points"], f"{section}.{name}: 'points'")
        # 'min' tiers must descend and 'max' tiers must ascend, so "first match wins" is well defined.
        if previous is not None and (
            (key == "min" and value >= previous) or (key == "max" and value <= previous)
        ):
            order = "descending" if key == "min" else "ascending"
            raise RubricError(f"{section}.{name}: tiers must be in strictly {order} order of '{key}'")
        previous = value


def _unservable(value: Any) -> str | None:
    """What a single YAML value is when JSON has no form for it, else None."""
    if isinstance(value, (bytes, bytearray)):
        return "binary data (!!binary)"
    if isinstance(value, float) and not math.isfinite(value):
        return repr(value)  # nan, inf, -inf
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError:  # "\uD800" in double quotes: half a character, which UTF-8 cannot write
            return "text with a lone surrogate (an escape such as \\uD800)"
    return _long_integer(value)


def _plain(section: str, root: Any) -> None:
    """Every value in a section, including those the scorer does not read, must be something JSON
    can carry: text, a finite number, true or false, empty, a date, or a list or mapping of those.
    YAML can also build binary data (``!!binary``), numbers that are not finite or too long to write
    out, text with a lone surrogate and, through an alias, a list or mapping that contains itself.
    Each raises RubricError naming where it is."""
    seen = 0
    inside: dict[int, str] = {}  # the lists and mappings that hold the value at hand, and where
    todo: list[tuple[bool, Any, str, str]] = [(False, root, section, "")]  # no recursion: any depth
    while todo:
        leaving, value, parent, step = todo.pop()
        if leaving:
            del inside[id(value)]
            continue
        seen += 1
        if seen > MAX_SECTION_VALUES:
            raise RubricError(
                f"{section} holds more than {MAX_SECTION_VALUES:,} values once its YAML aliases are "
                "expanded, more than the terminal serves"
            )
        problem = _unservable(value)
        if problem:
            raise RubricError(f"{parent}{step} is {problem}, {_NOT_JSON}")
        if not isinstance(value, (dict, list, tuple, set, frozenset)):
            continue
        where = parent + step
        if id(value) in inside:
            raise RubricError(
                f"{inside[id(value)]} contains itself (at {where}) through a YAML alias, {_NOT_JSON}"
            )
        inside[id(value)] = where
        todo.append((True, value, where, ""))
        if isinstance(value, dict):
            for key, item in value.items():
                problem = _unservable(key)
                if problem:
                    raise RubricError(f"a key of {where} is {problem}, {_NOT_JSON}")
                todo.append((False, item, where, f".{key}"))
        else:
            todo.extend((False, item, where, f"[{n}]") for n, item in enumerate(value))


def validate(raw: dict[str, Any]) -> None:
    for section in REQUIRED_SECTIONS:
        if not isinstance(raw.get(section), dict):
            raise RubricError(f"rubric is missing the '{section}' section")
    # Every value at all first, read or not: a rubric that loads can then be served, and no message
    # below quotes a key or a value that cannot be written out.
    for section in REQUIRED_SECTIONS:
        _plain(section, raw[section])
    version = raw.get("version", "unversioned")  # every score records it as text; the terminal shows it
    try:
        str(version).encode("utf-8")
    except (ValueError, RecursionError):  # a lone surrogate (UnicodeEncodeError); an integer too long
        what = _unservable(version) or _shown(version)
        raise RubricError(f"rubric version must be text that can be written out; it is {what}") from None
    threshold = raw.get("threshold")
    if isinstance(threshold, bool) or not isinstance(threshold, (int, float)) or not 0 <= threshold <= 100:
        raise RubricError("rubric threshold must be a number between 0 and 100")
    ib, ct, wc = raw["insider_buy"], raw["congress_trade"], raw["whale_cluster"]
    _tiers("insider_buy", "size", ib.get("size"), "min")
    _tiers("insider_buy", "cluster", ib.get("cluster"), "min")
    conviction = ib.get("conviction") if isinstance(ib.get("conviction"), dict) else {}
    _tiers("insider_buy", "conviction.tiers", conviction.get("tiers"), "min")
    if "new_position" in conviction:
        _number(conviction["new_position"], "insider_buy.conviction.new_position")
    _tiers("congress_trade", "amount", ct.get("amount"), "min")
    _tiers("congress_trade", "cluster", ct.get("cluster"), "min")
    _tiers("congress_trade", "freshness", ct.get("freshness"), "max")
    _tiers("whale_cluster", "wallets", wc.get("wallets"), "min")
    _tiers("whale_cluster", "size", wc.get("size"), "min")
    # Every other value the scorer reads, so that a rubric that loads can score every signal.
    for section in REQUIRED_SECTIONS:
        for name, required in POINT_MAPS[section]:
            _points(section, name, raw[section].get(name), required=required)
        for key in NUMBERS[section]:
            if key in raw[section]:
                _number(raw[section][key], f"{section}.{key}")
    room = wc.get("price_room") or {}
    if not isinstance(room, dict):
        raise RubricError("whale_cluster.price_room must be a mapping")
    for name, fields in WHALE_RULES.items():
        parent, _, part = name.rpartition(".")
        _rule("whale_cluster", name, (room if parent else wc).get(part), fields)


def load_rubric(settings: Settings | None = None, path: Path | None = None) -> Rubric:
    """Load the rubric. ``settings.scoring_path`` overrides the packaged file; the environment's
    CONVERGENCE_THRESHOLD overrides the file's ``threshold`` when it differs from the default.
    Anything in it that cannot be used, the YAML itself or a value, raises RubricError."""
    source = path or (settings.scoring_path if settings and settings.scoring_path else DEFAULT_RUBRIC_PATH)
    try:
        text = Path(source).read_text(encoding="utf-8")
    except (OSError, ValueError) as exc:  # ValueError: not UTF-8, or a NUL in the path (from a .env)
        raise RubricError(f"cannot read scoring rubric {str(source)!r}: {exc}") from exc
    try:
        raw = yaml.load(text, Loader=_Loader)  # a SafeLoader: no Python objects are built
    except yaml.YAMLError as exc:
        raise RubricError(f"scoring rubric {source} is not valid YAML: {exc}") from exc
    except Exception as exc:  # the parser's own limits, such as nesting too deep
        raise RubricError(
            f"scoring rubric {source} cannot be read as YAML: {type(exc).__name__}: {exc}"
        ) from exc
    if not isinstance(raw, dict):
        raise RubricError(f"scoring rubric {source} must be a mapping")
    validate(raw)
    threshold = float(raw["threshold"])
    if settings is not None and settings.convergence_threshold != 80.0:
        threshold = float(settings.convergence_threshold)  # explicit environment override
    return Rubric(
        version=str(raw.get("version", "unversioned")),
        threshold=threshold,
        alert_cooldown_hours=_number(
            raw.get("alert_cooldown_hours", 24),
            "rubric alert_cooldown_hours",
            minimum=0,
            maximum=MAX_COOLDOWN_HOURS,
        ),
        realert_min_gain=_number(raw.get("realert_min_gain", 10), "rubric realert_min_gain", minimum=0),
        insider_buy=raw["insider_buy"],
        congress_trade=raw["congress_trade"],
        whale_cluster=raw["whale_cluster"],
        path=str(source),
    )
