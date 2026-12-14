"""The rubric and the arithmetic. The calibration cases pin the judgement calls the rubric makes,
so a change to scoring.yaml that moves one of them fails loudly instead of silently."""

from __future__ import annotations

import copy
import os
import re
import sys
import time
from dataclasses import replace

import pytest
import yaml

from factories import ARMED_SERVICES_MATCH, as_row, congress_signal, insider_signal, wallet, whale_signal
from insiderdesk.models import DIR_BUY, DIR_SELL
from insiderdesk.scoring import load_rubric, score_signal
from insiderdesk.scoring.evidence import ClusterMember, Evidence
from insiderdesk.scoring.rubric import DEFAULT_RUBRIC_PATH, RubricError, validate
from insiderdesk.scoring.score import money


@pytest.fixture(scope="module")
def rubric():
    return load_rubric()


# Python writes an integer out as text up to this many digits (0: any length, before 3.10.7), and
# YAML builds longer ones from hexadecimal: HUGE has about 5,060.
DIGITS = getattr(sys, "get_int_max_str_digits", lambda: 0)()
HUGE = "0x" + "F" * 4200
LONG = f"an integer of more than {DIGITS:,} digits"
written_out = pytest.mark.skipif(not 0 < DIGITS < 5000, reason="this Python writes integers of any length")


def members(n: int, usd: float = 300_000.0) -> list[ClusterMember]:
    return [
        ClusterMember(f"000170000{i}", f"Insider {i}", "Director", usd, "2026-12-09", "2026-12-09")
        for i in range(n)
    ]


def points(score, code: str) -> float | None:
    for c in score.components:
        if c.code == code:
            return c.points
    return None


# --- rubric file ------------------------------------------------------------------------------------
def test_packaged_rubric_loads_and_is_versioned(rubric):
    assert rubric.threshold == 80
    assert rubric.version
    assert rubric.alert_cooldown_hours == 24 and rubric.realert_min_gain == 10


def test_threshold_env_override(settings):
    settings.convergence_threshold = 90.0
    assert load_rubric(settings).threshold == 90.0


def test_custom_rubric_path(settings, tmp_path):
    raw = yaml.safe_load(DEFAULT_RUBRIC_PATH.read_text())
    raw["threshold"] = 60
    raw["version"] = "custom"
    path = tmp_path / "scoring.yaml"
    path.write_text(yaml.safe_dump(raw))
    settings.scoring_path = path
    loaded = load_rubric(settings)
    assert (loaded.threshold, loaded.version) == (60, "custom")


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda r: r.pop("whale_cluster"), "whale_cluster"),
        (lambda r: r.__setitem__("threshold", 140), "threshold"),
        (lambda r: r["insider_buy"]["size"].reverse(), "descending"),
        (lambda r: r["congress_trade"]["freshness"].reverse(), "ascending"),
        (lambda r: r["insider_buy"].__setitem__("role", [1, 2]), "role"),
    ],
)
def test_malformed_rubric_is_rejected(mutate, message):
    raw = copy.deepcopy(yaml.safe_load(DEFAULT_RUBRIC_PATH.read_text()))
    mutate(raw)
    with pytest.raises(RubricError, match=message):
        validate(raw)


def test_unreadable_rubric(tmp_path):
    with pytest.raises(RubricError, match="cannot read"):
        load_rubric(path=tmp_path / "missing.yaml")
    bad = tmp_path / "bad.yaml"
    bad.write_text("threshold: [unclosed")
    with pytest.raises(RubricError, match="not valid YAML"):
        load_rubric(path=bad)
    latin = tmp_path / "latin.yaml"  # saved in another encoding than UTF-8
    latin.write_bytes(DEFAULT_RUBRIC_PATH.read_bytes() + b"# caf\xe9\n")
    with pytest.raises(RubricError, match="cannot read"):
        load_rubric(path=latin)


@pytest.mark.parametrize(
    "mutate, message",
    [
        (lambda r: r.__setitem__("alert_cooldown_hours", None), "rubric alert_cooldown_hours must be a number of at least 0 and at most 876000; it is empty"),
        (lambda r: r.__setitem__("alert_cooldown_hours", "a day"), "rubric alert_cooldown_hours must be a number of at least 0 and at most 876000; it is 'a day'"),
        (lambda r: r.__setitem__("alert_cooldown_hours", -1), "rubric alert_cooldown_hours must be a number of at least 0 and at most 876000; it is -1"),
        (lambda r: r.__setitem__("realert_min_gain", [10]), "rubric realert_min_gain must be a number of at least 0; it is [10]"),
        (lambda r: r.__setitem__("realert_min_gain", float("nan")), "rubric realert_min_gain must be a number of at least 0; it is nan"),
        (lambda r: r["insider_buy"]["size"][0].__setitem__("min", "lots"), "insider_buy.size: 'min' must be a number; it is 'lots'"),
        (lambda r: r["congress_trade"]["freshness"][1].__setitem__("max", None), "congress_trade.freshness: 'max' must be a number; it is empty"),
        (lambda r: r["whale_cluster"]["wallets"][0].__setitem__("min", True), "whale_cluster.wallets: 'min' must be a number; it is True"),
        (lambda r: r["insider_buy"].__setitem__("conviction", [8]), "insider_buy.conviction.tiers must be a non-empty list"),
        (lambda r: r.__setitem__("threshold", True), "rubric threshold must be a number between 0 and 100"),
        # a cool-down the calendar cannot count back (a billion hours is 114,000 years)
        (lambda r: r.__setitem__("alert_cooldown_hours", 1e9), "rubric alert_cooldown_hours must be a number of at least 0 and at most 876000; it is 1000000000.0"),
        # every other value the scorer reads
        (lambda r: r["insider_buy"]["size"][0].__setitem__("points", ""), "insider_buy.size: 'points' must be a number; it is ''"),
        (lambda r: r["insider_buy"].__setitem__("cluster_min_usd", None), "insider_buy.cluster_min_usd must be a number; it is empty"),
        (lambda r: r["insider_buy"]["conviction"].__setitem__("new_position", "yes"), "insider_buy.conviction.new_position must be a number; it is 'yes'"),
        (lambda r: r["insider_buy"]["role"].__setitem__("ceo", "lots"), "insider_buy.role.ceo must be a number; it is 'lots'"),
        (lambda r: r["insider_buy"].__setitem__("penalties", [-15]), "insider_buy.penalties must map names to points"),
        (lambda r: r["congress_trade"]["owner"].__setitem__("self", None), "congress_trade.owner.self must be a number; it is empty"),
        (lambda r: r["congress_trade"].__setitem__("late", "five"), "congress_trade.late must be a number; it is 'five'"),
        (lambda r: r["whale_cluster"]["tight"].pop("within_seconds"), "whale_cluster.tight must be a mapping with within_seconds, points"),
        (lambda r: r["whale_cluster"]["price_room"]["informative"].__setitem__("high", "ninety"), "whale_cluster.price_room.informative.high must be a number; it is 'ninety'"),
        (lambda r: r["whale_cluster"].__setitem__("price_room", [8]), "whale_cluster.price_room must be a mapping"),
    ],
)  # fmt: skip
def test_a_bad_value_in_an_override_is_a_rubric_error_that_names_the_field(
    settings, tmp_path, mutate, message
):
    """Every caller that handles a bad rubric (CONVERGENCE, BRIEF, ``doctor``, the terminal) catches
    RubricError: a value left empty, text, a list, yes/no or a value that is not finite must not
    surface as another error."""
    raw = copy.deepcopy(yaml.safe_load(DEFAULT_RUBRIC_PATH.read_text()))
    mutate(raw)
    path = tmp_path / "scoring.yaml"
    path.write_text(yaml.safe_dump(raw))
    settings.scoring_path = path
    with pytest.raises(RubricError, match=re.escape(message)):
        load_rubric(settings)


@pytest.mark.parametrize(
    "old, new, problem",
    [
        ('version: "2026.12-1"', "version: 2026-13-01", "cannot read the value '2026-13-01' (ValueError: month must be in 1..12)"),
        ('version: "2026.12-1"', "version: !!timestamp someday", "cannot read the value 'someday'"),
        ("threshold: 80", "threshold: !!int eighty", "cannot read the value 'eighty'"),
        ("realert_min_gain: 10", "realert_min_gain: !!float ten", "cannot read the value 'ten'"),
        ("realert_min_gain: 10", "realert_min_gain: !!bool maybe", "cannot read the value 'maybe' (KeyError"),
        # still the safe loader: no Python object is ever built from the file
        ("alert_cooldown_hours: 24", 'alert_cooldown_hours: !!python/object/apply:os.system ["true"]', "could not determine a constructor"),
    ],
)  # fmt: skip
def test_yaml_the_parser_cannot_build_is_a_rubric_error_that_names_the_line(tmp_path, old, new, problem):
    """A value the YAML parser itself cannot build (an impossible date, a tag forced on a value that
    does not fit it) is a RubricError naming the value and its line, like any other YAML error: never
    a ValueError or KeyError from inside the parser, which no caller expects."""
    text = DEFAULT_RUBRIC_PATH.read_text(encoding="utf-8")
    assert old in text
    path = tmp_path / "scoring.yaml"
    path.write_text(text.replace(old, new), encoding="utf-8")
    line = next(n for n, row in enumerate(text.splitlines(), 1) if row.startswith(old))
    with pytest.raises(RubricError, match="is not valid YAML") as caught:
        load_rubric(path=path)
    assert problem in str(caught.value) and f"line {line}," in str(caught.value), caught.value


def test_yaml_nested_past_the_parsers_depth_is_a_rubric_error(tmp_path):
    path = tmp_path / "scoring.yaml"
    path.write_text("threshold: " + "[" * 5000 + "]" * 5000 + "\n", encoding="utf-8")
    with pytest.raises(RubricError, match="cannot be read as YAML: RecursionError"):
        load_rubric(path=path)


@pytest.mark.parametrize(
    "old, new, problem",
    [
        ('version: "2026.12-1"', "version: 2026-13-01", "cannot read the value '2026-13-01'"),
        ("alert_cooldown_hours: 24", "alert_cooldown_hours: 1000000000", "at most 876000; it is 1000000000"),
        # values the scorer never reads, but the terminal serves (R6M-01)
        (
            "  base: 35 ",
            '  base: 35\n  logo: !!binary "/w=="\n ',
            "insider_buy.logo is binary data (!!binary)",
        ),
        (
            "  base: 35 ",
            "  base: 35\n  loop: &loop [*loop]\n ",
            "insider_buy.loop contains itself (at insider_buy.loop[0])",
        ),
        # text UTF-8 cannot write, and an integer too long to write out (R8M-01)
        (
            "  base: 35 ",
            '  base: 35\n  "caf\\uD800": 1\n ',
            "a key of insider_buy is text with a lone surrogate (an escape such as \\uD800)",
        ),
        (
            'version: "2026.12-1"',
            'version: "2026.12-\\uD800"',
            "rubric version must be text that can be written out; it is text with a lone surrogate",
        ),
        pytest.param(
            "alert_cooldown_hours: 24",
            f"alert_cooldown_hours: {HUGE}",
            f"alert_cooldown_hours must be a number of at least 0 and at most 876000; it is {LONG}",
            marks=written_out,
        ),
    ],
    ids=["yaml", "value", "binary", "loop", "surrogate-key", "surrogate-version", "long-integer"],
)
def test_doctor_and_the_terminal_report_a_rubric_they_cannot_use(
    settings, store, tmp_path, capsys, old, new, problem
):
    """``doctor`` fails the rubric check with the problem and goes on; the terminal's overview and
    rubric views answer, carrying the problem, never an internal error."""
    from fastapi.testclient import TestClient

    from helpers import run
    from insiderdesk import cli
    from insiderdesk.web import create_app

    path = tmp_path / "scoring.yaml"
    path.write_text(DEFAULT_RUBRIC_PATH.read_text(encoding="utf-8").replace(old, new), encoding="utf-8")
    settings.scoring_path = path
    client = TestClient(create_app(settings, store), base_url="http://127.0.0.1")
    overview, rubric = client.get("/api/overview"), client.get("/api/rubric")
    assert (overview.status_code, rubric.status_code) == (200, 200)
    assert problem in overview.json()["rubric_error"] and overview.json()["rubric_version"] is None
    assert problem in rubric.json()["error"]
    assert run(cli._doctor(settings, offline=True)) == 1
    out = capsys.readouterr().out
    (line,) = [row for row in out.splitlines() if row.split()[:3] == ["FAIL", "scoring", "rubric"]]
    assert problem in line, out


def override(tmp_path, old: str, new: str):
    text = DEFAULT_RUBRIC_PATH.read_text(encoding="utf-8")
    assert text.count(old) == 1, old
    path = tmp_path / "scoring.yaml"
    path.write_text(text.replace(old, new), encoding="utf-8")
    return path


@pytest.mark.parametrize(
    "old, new, problem",
    [
        ("    - {min: 5000000, points: 25}", "    - {min: 5000000, points: 25, logo: !!binary aGVsbG8=}", "insider_buy.size[0].logo is binary data (!!binary), which JSON cannot carry"),
        ("  base: 35 ", "  base: 35\n  ? !!binary /w==\n  : 1\n ", "a key of insider_buy is binary data (!!binary)"),
        ("  base: 35 ", "  base: 35\n  tags: !!set {? !!binary /w==}\n ", "insider_buy.tags[0] is binary data (!!binary)"),
        ("  base: 35 ", "  base: 35\n  notes: .nan\n ", "insider_buy.notes is nan, which JSON cannot carry"),
        ("informative: {low: 0.10, high: 0.90, points: 8}", "informative: {low: 0.10, high: 0.90, points: 8, note: -.inf}", "whale_cluster.price_room.informative.note is -inf"),
        ("  base: 35 ", "  base: 35\n  loop: &m {self: *m}\n ", "insider_buy.loop contains itself (at insider_buy.loop.self) through a YAML alias"),
        ("  base: 35 ", "  base: 35\n  order: &o !!omap [{a: *o}]\n ", "insider_buy.order contains itself (at insider_buy.order[0][1])"),
        ("  base: 40", "  base: 40\n  again: &w [1, [2, *w]]", "whale_cluster.again contains itself (at whale_cluster.again[1][1])"),
        # "\uD800" in double quotes is half a character, which UTF-8 cannot write (R8M-01)
        ("  base: 35 ", '  base: 35\n  note: "caf\\uD800"\n ', "insider_buy.note is text with a lone surrogate (an escape such as \\uD800), which JSON cannot carry"),
        ("  base: 35 ", '  base: 35\n  "\\uDFFF": 1\n ', "a key of insider_buy is text with a lone surrogate"),
        ("    - {min: 5000000, points: 25}", '    - {min: 5000000, points: 25, tags: [ok, "\\uDC00"]}', "insider_buy.size[0].tags[1] is text with a lone surrogate"),
        ('version: "2026.12-1"', 'version: "\\uD800"', "rubric version must be text that can be written out; it is text with a lone surrogate"),
        # YAML builds an integer of any length from hexadecimal; Python writes out only so many digits
        pytest.param("  base: 35 ", f"  base: 35\n  big: {HUGE}\n ", f"insider_buy.big is {LONG}, which JSON cannot carry", marks=written_out),
        pytest.param("    ten_percent_owner: 5\n", f"    ten_percent_owner: 5\n    ? {HUGE}\n    : 1\n", f"a key of insider_buy.role is {LONG}", marks=written_out),
        pytest.param('version: "2026.12-1"', f"version: {HUGE}", f"rubric version must be text that can be written out; it is {LONG}", marks=written_out),
        pytest.param('version: "2026.12-1"', f"version: [2026, {HUGE}]", "it is a list holding an integer too long to write out", marks=written_out),
    ],
    ids=["binary-in-a-tier", "binary-key", "binary-in-a-set", "nan", "inf-in-a-rule", "mapping-loop", "omap-loop", "nested-loop",
         "lone-surrogate", "lone-surrogate-key", "lone-surrogate-in-a-tier", "lone-surrogate-version",
         "integer-too-long", "integer-too-long-key", "integer-too-long-version", "integer-too-long-in-a-version"],
)  # fmt: skip
def test_a_value_json_cannot_carry_is_a_rubric_error_that_names_where_it_is(tmp_path, old, new, problem):
    """The terminal serves every section as it is (/api/rubric), values the scorer never reads
    included: binary data, a number that is not finite or too long to write out, text with a lone
    surrogate or, through an alias, a list or mapping that contains itself is refused when the rubric
    loads, by name, never left to fail as a 500 there. So is a version that cannot be written as text,
    which every score records and the terminal shows."""
    with pytest.raises(RubricError, match=re.escape(problem)):
        load_rubric(path=override(tmp_path, old, new))


@pytest.mark.parametrize(
    "new",
    [
        "  base: 35\n  a: &shared [1, 2]\n  b: *shared\n ",  # an alias used twice contains nothing of itself
        "  base: 35\n  reviewed: 2026-12-01\n  tags: !!set {a, b}\n  note: plain text\n ",
        "  base: 35\n  1: one\n  big: 123456789012345678901234567890\n ",
        "  <<: {base: 35}\n ",
    ],
    ids=["shared-alias", "date-set-text", "number-key-big-int", "merge-key"],
)
def test_plain_values_the_scorer_does_not_read_still_load_and_are_served(settings, store, tmp_path, new):
    from fastapi.testclient import TestClient

    from insiderdesk.web import create_app

    settings.scoring_path = override(tmp_path, "  base: 35 ", new)
    loaded = load_rubric(settings)
    served = TestClient(create_app(settings, store), base_url="http://127.0.0.1").get("/api/rubric")
    assert served.status_code == 200 and "error" not in served.json()
    assert served.json()["insider_buy"]["base"] == loaded.insider_buy["base"] == 35


def test_a_rubric_path_that_is_not_utf8_is_named_with_an_escape(settings, store, tmp_path, capsys):
    """A file name that is not UTF-8 reaches Python with a lone surrogate standing for each byte it
    cannot decode. A rubric error naming that path writes the surrogate as its escape, so the terminal
    can serve it and ``doctor`` can print it."""
    from fastapi.testclient import TestClient

    from helpers import run
    from insiderdesk import cli
    from insiderdesk.web import create_app

    if os.name != "posix" or sys.platform == "darwin":
        pytest.skip("only a POSIX file system other than macOS keeps file names as bytes")
    path = tmp_path / "caf\udce9.yaml"  # the bytes b"caf\xe9.yaml": Latin-1, not UTF-8
    path.write_text("threshold: [80\n", encoding="utf-8")
    assert os.fsencode(path).endswith(b"caf\xe9.yaml")
    settings.scoring_path = path
    client = TestClient(create_app(settings, store), base_url="http://127.0.0.1")
    overview, rubric = client.get("/api/overview"), client.get("/api/rubric")
    assert (overview.status_code, rubric.status_code) == (200, 200)
    with pytest.raises(RubricError) as caught:
        load_rubric(settings)
    assert str(caught.value).startswith(f"scoring rubric {tmp_path}{os.sep}caf\\udce9.yaml is not valid YAML")
    assert overview.json()["rubric_error"] == rubric.json()["error"] == str(caught.value)
    assert run(cli._doctor(settings, offline=True)) == 1
    assert "caf\\udce9.yaml is not valid YAML" in capsys.readouterr().out


def test_aliases_that_expand_past_any_hand_written_rubric_are_refused_quickly(tmp_path):
    """Aliases can repeat a part of the file without end in sight (a million values from six lines
    here). The check that walks every value stops at 100,000 (MAX_SECTION_VALUES) instead of serving
    them all."""
    lines = ["  l0: &l0 [x, x, x, x, x, x, x, x, x, x]"]
    lines += [f"  l{n}: &l{n} [{', '.join([f'*l{n - 1}'] * 10)}]" for n in range(1, 6)]
    path = override(tmp_path, "  base: 35 ", "  base: 35\n" + "\n".join(lines) + "\n ")
    started = time.monotonic()
    with pytest.raises(RubricError, match="insider_buy holds more than 100,000 values once its YAML aliases"):
        load_rubric(path=path)
    assert time.monotonic() - started < 10


def test_a_number_yaml_reads_as_text_is_still_a_number(tmp_path):
    """YAML reads 5e6 as text; the scorer reads it as a number, and so does the check of an override."""
    text = DEFAULT_RUBRIC_PATH.read_text().replace("{min: 5000000,", "{min: 5e6,")
    path = tmp_path / "scoring.yaml"
    path.write_text(text.replace("alert_cooldown_hours: 24", 'alert_cooldown_hours: "36"'))
    loaded = load_rubric(path=path)
    assert (loaded.insider_buy["size"][0]["min"], loaded.alert_cooldown_hours) == ("5e6", 36.0)
    score = score_signal(as_row(insider_signal(amount=6_000_000)), Evidence(), loaded)
    assert [c.points for c in score.components if c.code == "size"] == [25.0]


# --- FORM 4 calibration -----------------------------------------------------------------------------
def test_lone_ceo_million_dollar_buy_filed_on_time_passes(rubric):
    score = score_signal(as_row(insider_signal(amount=1_000_000)), Evidence(), rubric)
    assert score.total == 85 and score.passed
    assert [c.code for c in score.components] == ["base", "size", "role", "timely"]


def test_lone_cfo_million_dollar_buy_sits_exactly_on_the_threshold(rubric):
    score = score_signal(
        as_row(insider_signal(amount=1_000_000, role_class="cfo", role="CFO")), Evidence(), rubric
    )
    assert score.total == 80 and score.passed


def test_lone_director_does_not_pass(rubric):
    row = as_row(insider_signal(amount=300_000, role_class="director", role="Director"))
    score = score_signal(row, Evidence(), rubric)
    assert score.total == 55 and not score.passed


def test_lone_ceo_small_buy_does_not_pass(rubric):
    score = score_signal(as_row(insider_signal(amount=300_000)), Evidence(), rubric)
    assert score.total == 70 and not score.passed


def test_three_directors_buying_together_pass_two_do_not(rubric):
    row = as_row(insider_signal(amount=300_000, role_class="director", role="Director"))
    three = score_signal(row, Evidence(cluster=members(3), cluster_window_days=14), rubric)
    two = score_signal(row, Evidence(cluster=members(2), cluster_window_days=14), rubric)
    assert three.total == 80 and three.passed
    assert two.total == 70 and not two.passed
    assert "3 insiders bought within 14 days" in next(
        c.reason for c in three.components if c.code == "cluster"
    )


def test_late_filing_costs_points_and_unknown_timing_scores_nothing(rubric):
    on_time = score_signal(as_row(insider_signal()), Evidence(), rubric)
    late = score_signal(as_row(insider_signal(late=True)), Evidence(), rubric)
    unknown = score_signal(as_row(insider_signal(late=None)), Evidence(), rubric)
    assert on_time.total - late.total == 15
    assert points(late, "late") == -10 and points(late, "timely") is None
    assert points(unknown, "late") is None and points(unknown, "timely") is None


def test_a_late_reason_names_the_purchase_that_was_late(rubric):
    one = score_signal(as_row(insider_signal(late=True, business_days_to_file=5)), Evidence(), rubric)
    several = insider_signal(
        late=True, business_days_to_file=9, rows=2, first_tx_date="2026-11-30", event_time="2026-12-10"
    )
    two = score_signal(as_row(several), Evidence(), rubric)
    reason = {c.code: c.reason for c in one.components}["late"]
    assert reason == "filed late (5 business days after the trade; 2 allowed)"
    reason = {c.code: c.reason for c in two.components}["late"]
    assert reason == "filed late (9 business days after the purchase of 2026-11-30; 2 allowed)"


def test_conviction_tiers(rubric):
    new = score_signal(
        as_row(insider_signal(new_position=True, holding_increase_pct=None)), Evidence(), rubric
    )
    doubled = score_signal(as_row(insider_signal(holding_increase_pct=140.0)), Evidence(), rubric)
    modest = score_signal(as_row(insider_signal(holding_increase_pct=12.0)), Evidence(), rubric)
    trivial = score_signal(as_row(insider_signal(holding_increase_pct=2.0)), Evidence(), rubric)
    assert (points(new, "conviction"), points(doubled, "conviction"), points(modest, "conviction")) == (
        8,
        8,
        3,
    )
    assert points(trivial, "conviction") is None


def test_insider_penalties(rubric):
    entity = score_signal(
        as_row(insider_signal(is_entity=True, role_class="ten_percent_owner", role="10% Owner")),
        Evidence(),
        rubric,
    )
    assert points(entity, "entity_owner") == -15
    offering = score_signal(
        as_row(insider_signal(footnote_flags=["offering_hint", "weighted_average"])), Evidence(), rubric
    )
    assert points(offering, "footnote_caution") == -20
    informational = score_signal(
        as_row(insider_signal(footnote_flags=["weighted_average"])), Evidence(), rubric
    )
    assert points(informational, "footnote_caution") is None
    penny = score_signal(as_row(insider_signal(amount=1_000_000, shares=2_000_000)), Evidence(), rubric)
    assert points(penny, "penny_stock") == -10
    shell = score_signal(as_row(insider_signal(sic="6770")), Evidence(), rubric)
    assert points(shell, "fund_or_shell") == -15


def test_congress_overlap_on_insider_buy(rubric):
    buyer = ClusterMember(
        "W000901", "Hon. Dana Whitfield", "Rep. TX-07", None, "2026-12-03", "2026-12-03", amount_min=100_001.0
    )
    plain = score_signal(as_row(insider_signal()), Evidence(overlap=[buyer]), rubric)
    matched = score_signal(
        as_row(insider_signal()), Evidence(overlap=[buyer], overlap_committee_match=True), rubric
    )
    assert points(plain, "congress_overlap") == 5 and points(plain, "congress_committee_overlap") is None
    assert points(matched, "congress_committee_overlap") == 10 and points(matched, "congress_overlap") is None


def test_score_is_clamped_to_0_100(rubric):
    best = insider_signal(amount=9_000_000, new_position=True)
    buyer = ClusterMember("W000901", "Hon. Dana Whitfield", None, None, None, None)
    top = score_signal(
        as_row(best),
        Evidence(cluster=members(5), cluster_window_days=14, overlap=[buyer], overlap_committee_match=True),
        rubric,
    )
    assert top.total == 100
    worst = insider_signal(amount=250_000, shares=1_000_000, role_class="other", role=None, late=True, is_entity=True,
                           footnote_flags=["plan_hint"], sic="6726")  # fmt: skip
    assert score_signal(as_row(worst), Evidence(), rubric).total == 0


# --- CONGRESS calibration ---------------------------------------------------------------------------
def test_congress_committee_match_fresh_sizeable_purchase_passes(rubric):
    row = as_row(congress_signal(committee_match=ARMED_SERVICES_MATCH))
    score = score_signal(row, Evidence(), rubric)
    assert score.total == 80 and score.passed
    assert [c.code for c in score.components] == ["base", "amount", "committee", "freshness", "owner"]


def test_congress_size_alone_never_alerts(rubric):
    row = as_row(congress_signal(amount_min=1_000_001, amount_max=5_000_000, lag_days=3))
    score = score_signal(row, Evidence(), rubric)
    assert score.total == 65 and not score.passed  # 20 base + 25 amount + 15 fresh + 5 self


def test_congress_typical_stale_small_trade_scores_low(rubric):
    row = as_row(congress_signal(amount_min=15_001, amount_max=50_000, lag_days=38, owner="spouse"))
    score = score_signal(row, Evidence(), rubric)
    assert score.total == 25
    assert points(score, "freshness") is None  # 31-45 days is worth nothing, and a zero is not shown


def test_congress_late_disclosure_is_penalised(rubric):
    late = score_signal(as_row(congress_signal(lag_days=61)), Evidence(), rubric)
    assert points(late, "late") == -5 and "45 allowed" in next(
        c.reason for c in late.components if c.code == "late"
    )


def test_congress_cluster_and_overlap(rubric):
    cluster = [
        ClusterMember(f"M{i}", f"Member {i}", None, None, "2026-12-01", "2026-12-03") for i in range(4)
    ]
    insider = ClusterMember("0001700001", "Vance Eleanor R.", "CEO", 1_200_000.0, "2026-12-01", "2026-12-01")
    row = as_row(congress_signal())
    score = score_signal(row, Evidence(cluster=cluster, cluster_window_days=30, overlap=[insider]), rubric)
    assert points(score, "cluster") == 25 and points(score, "insider_overlap") == 10
    assert "Vance Eleanor R. $1.20M" in next(
        c.reason for c in score.components if c.code == "insider_overlap"
    )


def test_congress_sale_scores_lower_and_never_gets_buy_only_bonuses(rubric):
    insider = ClusterMember("0001700001", "Vance Eleanor R.", "CEO", 1_200_000.0, None, None)
    sale = congress_signal(direction=DIR_SELL, committee_match=ARMED_SERVICES_MATCH, asset_type="option")
    score = score_signal(as_row(sale), Evidence(overlap=[insider]), rubric)
    assert points(score, "base") == 10
    assert points(score, "option") is None and points(score, "insider_overlap") is None
    assert score.total == 70


def test_congress_committee_rank_leadership_broad_and_option(rubric):
    chair = dict(ARMED_SERVICES_MATCH, chair_or_ranking=True, title="Chair")
    ranked = score_signal(
        as_row(
            congress_signal(
                committee_match=chair,
                leadership="House Majority Whip",
                asset_type="option",
                option_kind="call",
            )
        ),
        Evidence(),
        rubric,
    )
    assert (
        points(ranked, "committee_rank") == 5
        and points(ranked, "leadership") == 8
        and points(ranked, "option") == 5
    )
    broad = {
        "level": "broad",
        "committee": "HSAP",
        "committee_name": "House Appropriations",
        "chair_or_ranking": True,
    }
    wide = score_signal(as_row(congress_signal(committee_match=broad)), Evidence(), rubric)
    assert points(wide, "committee") == 8 and points(wide, "committee_rank") is None


def reason(score, code: str) -> str:
    return next(c.reason for c in score.components if c.code == code)


def test_congress_base_says_what_the_member_did_in_the_reports_own_terms(rubric):
    stock = score_signal(as_row(congress_signal()), Evidence(), rubric)
    assert reason(stock, "base") == "stock purchase by a member of Congress, from the official report"
    kind_unknown = score_signal(as_row(congress_signal(asset_type="option")), Evidence(), rubric)
    assert reason(kind_unknown, "base").startswith("option purchase by a member")
    # A record without call or put gets no option points: the side of the bet cannot be read.
    assert points(kind_unknown, "option") is None


def test_a_put_bought_is_a_bet_on_a_fall_and_never_earns_the_buy_side_points(rubric):
    insider = ClusterMember("0001700001", "Vance Eleanor R.", "CEO", 1_200_000.0, None, None)
    put = congress_signal(direction=DIR_SELL, tx_type="purchase", asset_type="option", option_kind="put")
    score = score_signal(as_row(put), Evidence(overlap=[insider]), rubric)
    assert points(score, "base") == 10
    assert reason(score, "base") == (
        "put option purchase (a bet on a fall) by a member of Congress, from the official report"
    )
    assert points(score, "option") is None and points(score, "insider_overlap") is None


def test_a_put_sold_is_on_the_buy_side_but_is_not_a_leveraged_bet(rubric):
    insider = ClusterMember("0001700001", "Vance Eleanor R.", "CEO", 1_200_000.0, None, None)
    put = congress_signal(direction=DIR_BUY, tx_type="sale_full", asset_type="option", option_kind="put")
    score = score_signal(as_row(put), Evidence(overlap=[insider]), rubric)
    assert points(score, "base") == 20 and points(score, "insider_overlap") == 10
    assert reason(score, "base").startswith("put option sale (a bet against a fall)")
    assert points(score, "option") is None


def test_only_a_call_bought_earns_the_option_points(rubric):
    call = congress_signal(asset_type="option", option_kind="call")
    score = score_signal(as_row(call), Evidence(), rubric)
    assert points(score, "option") == 5
    assert reason(score, "option") == "call option bought (a leveraged bet on a rise)"
    sold = congress_signal(direction=DIR_SELL, asset_type="option", option_kind="call")
    assert points(score_signal(as_row(sold), Evidence(), rubric), "option") is None


def test_a_cluster_with_puts_in_it_is_described_by_side_not_as_buying(rubric):
    cluster = [
        ClusterMember(f"M{i}", f"Member {i}", None, None, "2026-12-01", "2026-12-03") for i in range(3)
    ]
    plain = score_signal(as_row(congress_signal()), Evidence(cluster=cluster, cluster_window_days=30), rubric)
    assert reason(plain, "cluster").startswith("3 members bought within 30 days: ")
    mixed = Evidence(cluster=cluster, cluster_window_days=30, cluster_has_puts=True)
    buy_side = score_signal(as_row(congress_signal()), mixed, rubric)
    assert reason(buy_side, "cluster").startswith(
        "3 members on the same side within 30 days (a purchase, or a put sold): "
    )
    sell_side = score_signal(as_row(congress_signal(direction=DIR_SELL)), mixed, rubric)
    assert reason(sell_side, "cluster").startswith(
        "3 members on the same side within 30 days (a sale, or a put bought): "
    )
    assert points(buy_side, "cluster") == points(plain, "cluster") == 20


def test_congress_open_ended_range_and_missing_amount(rubric):
    top = score_signal(as_row(congress_signal(amount_min=50_000_001, amount_max=None)), Evidence(), rubric)
    assert points(top, "amount") == 25 and "$50,000,001+" in next(
        c.reason for c in top.components if c.code == "amount"
    )
    none = score_signal(as_row(congress_signal(amount_min=None, amount_max=None)), Evidence(), rubric)
    assert points(none, "amount") is None


# --- WHALE calibration ------------------------------------------------------------------------------
def test_four_whales_at_real_size_pass(rubric):
    score = score_signal(as_row(whale_signal()), Evidence(), rubric)
    # base 40 + 4 wallets 10 + $120K 14 + one top-10 5 + open outcome 8 + tight 5 + all meaningful 4
    assert score.total == 86 and score.passed


def test_three_whales_at_small_size_do_not_pass(rubric):
    wallets = [wallet(12, 12_000), wallet(18, 10_000), wallet(33, 8_000)]
    score = score_signal(as_row(whale_signal(wallets=wallets)), Evidence(), rubric)
    assert score.total == 65 and not score.passed


def test_three_very_large_whales_pass(rubric):
    wallets = [wallet(2, 250_000), wallet(7, 200_000), wallet(30, 150_000)]
    score = score_signal(as_row(whale_signal(wallets=wallets)), Evidence(), rubric)
    assert score.total == 87 and points(score, "rank") == 10


def test_rank_bonus_counts_places_in_the_tracked_list_not_on_the_board(rubric):
    """Dormant wallets and market makers are skipped, so a wallet ranked 27 on the board can be
    the most profitable wallet the desk tracks. The bonus goes by its place in the tracked list."""
    wallets = [wallet(27, 250_000), wallet(40, 200_000), wallet(188, 150_000)]
    for place, w in enumerate(wallets, start=1):
        w["list_rank"] = place
    score = score_signal(as_row(whale_signal(wallets=wallets)), Evidence(), rubric)
    assert points(score, "rank") == 10
    reason = next(c.reason for c in score.components if c.code == "rank")
    assert reason == "3 of the wallets are among the 10 most profitable tracked wallets"
    # ... and a low place in the list earns nothing, whatever the board rank says.
    wallets = [wallet(3, 250_000), wallet(7, 200_000), wallet(9, 150_000)]
    for place, w in enumerate(wallets, start=11):
        w["list_rank"] = place
    score = score_signal(as_row(whale_signal(wallets=wallets)), Evidence(), rubric)
    assert points(score, "rank") is None
    # Records without a list place (older ones) fall back to the board rank; a bad value earns nothing.
    wallets = [wallet(2, 250_000), wallet(30, 200_000), wallet(31, 150_000)]
    assert points(score_signal(as_row(whale_signal(wallets=wallets)), Evidence(), rubric), "rank") == 5
    wallets[0]["list_rank"] = "first"
    assert points(score_signal(as_row(whale_signal(wallets=wallets)), Evidence(), rubric), "rank") is None


def test_a_cluster_that_fell_below_the_minimum_is_killed_whatever_else_it_scores(rubric):
    wallets = [wallet(1, 400_000), wallet(2, 300_000)]  # the third wallet sold out again
    for place, w in enumerate(wallets, start=1):
        w["list_rank"] = place
    left = whale_signal(wallets=wallets, min_wallets=3)
    score = score_signal(as_row(left), Evidence(), rubric)
    assert points(score, "dissolved") == -100 and score.total == 0 and not score.passed
    reason = next(c.reason for c in score.components if c.code == "dissolved")
    assert reason == "only 2 wallet(s) are still net buyers; a cluster needs 3"
    # A veto: the total is held at 0 and the signal fails whatever the threshold, even for six
    # strong wallets whose other components sum past the cap.
    assert score.vetoed and score.to_dict()["vetoed"] is True
    assert not score_signal(as_row(left), Evidence(), replace(rubric, threshold=0.0)).passed
    strong = [wallet(rank, 300_000) for rank in (1, 2, 3, 4, 5, 6)]
    for place, w in enumerate(strong, start=1):
        w["list_rank"] = place
    big = score_signal(as_row(whale_signal(wallets=strong, min_wallets=7)), Evidence(), rubric)
    assert big.total == 0 and big.vetoed and not big.passed
    assert sum(c.points for c in big.components) > 0  # without the veto the -100 would leave points
    # The same two wallets under a minimum of two are a cluster; and a record that does not state
    # the minimum (an older one) is scored without the rule.
    assert (
        points(
            score_signal(as_row(whale_signal(wallets=wallets, min_wallets=2)), Evidence(), rubric),
            "dissolved",
        )
        is None
    )
    assert (
        points(score_signal(as_row(whale_signal(wallets=wallets)), Evidence(), rubric), "dissolved") is None
    )


def test_a_cluster_the_chain_contradicts_is_killed_whatever_else_it_scores(rubric):
    wallets = [wallet(rank, 300_000) for rank in (1, 2, 3, 4, 5, 6)]
    strong = score_signal(as_row(whale_signal(wallets=wallets)), Evidence(), rubric)
    assert strong.passed and points(strong, "contradicted_on_chain") is None
    contradicted = whale_signal(wallets=wallets, onchain_verified=False, onchain_reason="no such fill")
    score = score_signal(as_row(contradicted), Evidence(), rubric)
    assert points(score, "contradicted_on_chain") == -100 and score.total == 0 and not score.passed
    assert score.vetoed and score.to_dict()["vetoed"] is True
    # The veto holds whatever the threshold: even a rubric that passes everything cannot brief it.
    assert not score_signal(as_row(contradicted), Evidence(), replace(rubric, threshold=0.0)).passed
    # Not checked (null) and confirmed (true) are not contradictions.
    for verdict in (None, True):
        unchecked = score_signal(
            as_row(whale_signal(wallets=wallets, onchain_verified=verdict)), Evidence(), rubric
        )
        assert points(unchecked, "contradicted_on_chain") is None


def test_near_certain_outcome_is_not_information(rubric):
    score = score_signal(as_row(whale_signal(price=0.985)), Evidence(), rubric)
    assert points(score, "price_room") == -25 and not score.passed


def test_whale_long_shot_opposition_and_thin_market(rubric):
    long_shot = score_signal(as_row(whale_signal(price=0.02)), Evidence(), rubric)
    assert points(long_shot, "price_room") == -10
    edge = score_signal(as_row(whale_signal(price=0.93)), Evidence(), rubric)
    assert points(edge, "price_room") is None  # between "open" and "near certain": no points either way
    opposed = score_signal(as_row(whale_signal(opposing=1)), Evidence(), rubric)
    assert points(opposed, "opposing") == -8
    heavily = score_signal(as_row(whale_signal(opposing=5)), Evidence(), rubric)
    assert points(heavily, "opposing") == -20  # floored
    thin = score_signal(as_row(whale_signal(liquidity=4_000)), Evidence(), rubric)
    assert points(thin, "thin_market") == -10


def test_whale_slow_cluster_and_dust_wallet_lose_their_bonuses(rubric):
    slow = score_signal(as_row(whale_signal(span_seconds=700)), Evidence(), rubric)
    assert points(slow, "tight") is None
    wallets = [wallet(3, 60_000), wallet(14, 40_000), wallet(22, 30_000), wallet(41, 400)]
    dusty = score_signal(as_row(whale_signal(wallets=wallets)), Evidence(), rubric)
    assert points(dusty, "meaningful") is None


# --- shared -----------------------------------------------------------------------------------------
def test_every_component_carries_a_reason(rubric):
    for signal in (insider_signal(), congress_signal(committee_match=ARMED_SERVICES_MATCH), whale_signal()):
        score = score_signal(as_row(signal), Evidence(), rubric)
        assert all(c.reason and isinstance(c.points, float) for c in score.components)
        detail = score.to_dict()
        assert (
            detail["total"] == score.total
            and detail["threshold"] == 80
            and detail["rubric_version"] == rubric.version
        )
        assert sum(c["points"] for c in detail["components"]) == score.total


def test_unknown_kind_is_an_error(rubric):
    with pytest.raises(ValueError, match="no scorer"):
        score_signal({"kind": "ufo_sighting"}, Evidence(), rubric)


@pytest.mark.parametrize(
    "value, text",
    [
        (None, "n/a"),
        (950, "$950"),
        (9_999, "$9,999"),
        (250_000, "$250K"),
        (1_250_000, "$1.25M"),
        (3_400_000_000, "$3.40B"),
    ],
)
def test_money(value, text):
    assert money(value) == text


@pytest.mark.parametrize(
    "value, text",
    [
        (999_499, "$999K"),
        (999_500, "$1.00M"),
        (999_999, "$1.00M"),
        (9_999.6, "$10K"),
        (999_999_999, "$1.00B"),
        (-1_500_000, "$-1.50M"),
    ],
)
def test_money_picks_the_unit_after_rounding(value, text):
    # $999,999 is $1.00M, never "$1000K".
    assert money(value) == text


def test_a_reason_never_shows_a_number_past_the_boundary_it_was_scored_against(rubric):
    # $999,700 earns the $500K tier: "$1.00M paid" (or "$1000K") next to it would claim the $1M one.
    under_1m = score_signal(as_row(insider_signal(amount=999_700, shares=9_997)), Evidence(), rubric)
    assert points(under_1m, "size") == 10 and reason(under_1m, "size") == "$999K paid ($500K+ tier)"
    under_5m = score_signal(as_row(insider_signal(amount=4_999_990, shares=49_999.9)), Evidence(), rubric)
    assert points(under_5m, "size") == 20 and reason(under_5m, "size") == "$4.99M paid ($1.00M+ tier)"
    almost_doubled = score_signal(as_row(insider_signal(holding_increase_pct=99.6)), Evidence(), rubric)
    assert points(almost_doubled, "conviction") == 5
    assert reason(almost_doubled, "conviction") == "holding increased 99%"
    # $99,999.70 of net buying earns the $25K tier, not the $100K one.
    wallets = [wallet(3, 40_000), wallet(14, 35_000), wallet(22, 24_999.7)]
    combined = score_signal(as_row(whale_signal(wallets=wallets)), Evidence(), rubric)
    assert points(combined, "size") == 8 and reason(combined, "size") == "$99K net buying combined"
    thin = score_signal(as_row(whale_signal(liquidity=9_999.6)), Evidence(), rubric)
    assert reason(thin, "thin_market") == "thin market ($9,999 liquidity)"  # under $10,000
    # Above 0.97 is near-certain and below 0.03 a long shot: "entry 0.970" or "0.030" would not be.
    near = score_signal(as_row(whale_signal(price=0.9704)), Evidence(), rubric)
    assert reason(near, "price_room") == "entry 0.971: outcome is already priced as near-certain"
    long_shot = score_signal(as_row(whale_signal(price=0.0299)), Evidence(), rubric)
    assert reason(long_shot, "price_room") == "entry 0.029: a long shot"
    exact = score_signal(
        as_row(congress_signal(amount_min=50_000.7, amount_max=50_000.7)), Evidence(), rubric
    )
    assert points(exact, "amount") == 5 and reason(exact, "amount") == "disclosed range $50,000-$50,000"


def test_the_penny_stock_reason_shows_a_sub_cent_price(rubric):
    score = score_signal(
        as_row(insider_signal(amount=270_000, shares=60_000_000, price=0.0045)), Evidence(), rubric
    )
    assert reason(score, "penny_stock") == "paid $0.0045 a share (under $1)"
    score = score_signal(
        as_row(insider_signal(amount=450_000, shares=1_000_000, price=0.45)), Evidence(), rubric
    )
    assert reason(score, "penny_stock") == "paid $0.45 a share (under $1)"


def test_a_broken_number_reads_as_missing_in_every_reason(rubric):
    inf, nan = float("inf"), float("nan")
    assert money(inf) == "n/a" and money(-inf) == "n/a" and money(nan) == "n/a"
    whale = whale_signal(price=inf, liquidity=-inf)
    whale.amount_usd = inf
    insider = insider_signal(holding_increase_pct=inf)
    reasons = [
        c.reason
        for signal in (whale, insider)
        for c in score_signal(as_row(signal), Evidence(), rubric).components
    ]
    assert "n/a net buying combined" in reasons and "holding increased n/a" in reasons
    assert not any(re.search(r"\b(?:inf|nan)\b", text, re.IGNORECASE) for text in reasons), reasons


@written_out
def test_an_integer_is_too_long_exactly_when_it_has_more_digits_than_python_writes_out():
    """The check compares with a power of ten instead of writing the integer out: the longest integer
    Python writes is accepted, one digit more is refused, and so is its negative."""
    from insiderdesk.scoring.rubric import _long_integer

    assert _long_integer(10**DIGITS - 1) is None and _long_integer(-(10**DIGITS - 1)) is None
    assert _long_integer(10**DIGITS) == LONG and _long_integer(-(10**DIGITS)) == LONG
    assert _long_integer(True) is None and _long_integer(2.5) is None


def test_a_nul_in_the_rubric_path_is_a_rubric_error(tmp_path):
    """Made up: INSIDERDESK_SCORING holding a NUL byte, which only a .env file can carry. Reading the
    path raises a plain ValueError, which must be a RubricError like any rubric that cannot be read, so
    that the terminal answers with the reason rather than a 500."""
    with pytest.raises(RubricError, match=r"cannot read scoring rubric '.*x\\x00y\.yaml'"):
        load_rubric(path=tmp_path / "x\x00y.yaml")
