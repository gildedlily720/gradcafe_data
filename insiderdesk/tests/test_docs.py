"""The documentation is checked against the code, so it cannot drift.

Every worked example in docs/SCORING.md carries a marker ``<!-- score:<name>=<total> -->``. Each
name is rebuilt here as a real signal and scored by the real rubric; the totals must agree.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from factories import ARMED_SERVICES_MATCH, as_row, congress_signal, insider_signal, wallet, whale_signal
from insiderdesk.cli import build_parser
from insiderdesk.config import ENV_VARS, settings_markdown
from insiderdesk.models import DIR_SELL, KILL_REASONS
from insiderdesk.scoring import load_rubric, score_signal
from insiderdesk.scoring.evidence import ClusterMember, Evidence

DOCS = Path(__file__).resolve().parent.parent / "docs"
README = DOCS.parent / "README.md"
MARKER = re.compile(r"<!--\s*score:([a-z0-9_]+)=(\d+)\s*-->")


def _insiders(n: int) -> Evidence:
    members = [
        ClusterMember(f"000170000{i}", f"Insider {i}", "Director", 300_000.0, "2026-12-09", "2026-12-09")
        for i in range(n)
    ]
    return Evidence(cluster=members, cluster_window_days=14)


def _members(n: int) -> Evidence:
    members = [
        ClusterMember(f"M00000{i}", f"Member {i}", "Rep.", None, "2026-12-03", "2026-12-03", None, 50_001.0)
        for i in range(n)
    ]
    return Evidence(cluster=members, cluster_window_days=30)


def _wallets(*pairs: tuple[int, float], price: float) -> list[dict]:
    return [wallet(rank, usd, price=price) for rank, usd in pairs]


EXAMPLES = {
    # --- insider buys
    "ceo_1m_alone": lambda: (insider_signal(amount=1_200_000), Evidence()),
    "director_300k_alone": lambda: (
        insider_signal(amount=300_000, role_class="director", role="Director"),
        Evidence(),
    ),
    "director_300k_cluster3": lambda: (
        insider_signal(amount=300_000, role_class="director", role="Director"),
        _insiders(3),
    ),
    "cfo_600k_late": lambda: (
        insider_signal(amount=600_000, role_class="cfo", role="Chief Financial Officer", late=True),
        Evidence(),
    ),
    "fund_6m": lambda: (
        insider_signal(
            amount=6_000_000,
            role_class="ten_percent_owner",
            role="10% Owner",
            owner="Example Capital LP",
            is_entity=True,
        ),
        Evidence(),
    ),  # fmt: skip
    "ceo_1m_offering_hint": lambda: (
        insider_signal(amount=1_200_000, footnote_flags=["offering_hint"]),
        Evidence(),
    ),
    # --- congress trades
    "member_100k_no_committee": lambda: (
        congress_signal(amount_min=100_001, amount_max=250_000, lag_days=28),
        Evidence(),
    ),
    "member_250k_committee_fresh": lambda: (
        congress_signal(
            amount_min=250_001, amount_max=500_000, lag_days=6, committee_match=ARMED_SERVICES_MATCH
        ),
        Evidence(),
    ),
    "member_50k_committee_cluster3": lambda: (
        congress_signal(
            amount_min=50_001,
            amount_max=100_000,
            lag_days=20,
            owner="spouse",
            committee_match=ARMED_SERVICES_MATCH,
        ),
        _members(3),
    ),  # fmt: skip
    "member_sale_1m": lambda: (
        congress_signal(
            direction=DIR_SELL,
            amount_min=1_000_001,
            amount_max=5_000_000,
            lag_days=40,
            committee_match=ARMED_SERVICES_MATCH,
        ),
        Evidence(),
    ),  # fmt: skip
    # --- whale clusters
    "three_wallets_small": lambda: (
        whale_signal(
            wallets=_wallets((14, 2_000), (22, 2_000), (41, 2_000), price=0.55), price=0.55, span_seconds=600
        ),
        Evidence(),
    ),
    "five_wallets_150k": lambda: (
        whale_signal(
            wallets=_wallets((3, 40_000), (8, 35_000), (14, 30_000), (22, 25_000), (41, 20_000), price=0.42),
            price=0.42,
            span_seconds=240,
        ),
        Evidence(),
    ),  # fmt: skip
    "six_wallets_near_certain": lambda: (
        whale_signal(
            wallets=_wallets(
                (11, 100_000),
                (12, 100_000),
                (13, 100_000),
                (14, 100_000),
                (15, 100_000),
                (16, 100_000),
                price=0.985,
            ),
            price=0.985,
            span_seconds=600,
        ),
        Evidence(),
    ),  # fmt: skip
}


def _documented() -> dict[str, int]:
    return {name: int(total) for name, total in MARKER.findall((DOCS / "SCORING.md").read_text())}


def test_every_worked_example_is_checked_and_every_check_is_documented():
    assert set(_documented()) == set(EXAMPLES)


@pytest.mark.parametrize("name", sorted(EXAMPLES))
def test_worked_example_matches_the_real_scorer(name):
    signal, evidence = EXAMPLES[name]()
    score = score_signal(as_row(signal), evidence, load_rubric())
    assert score.total == _documented()[name], [(c.code, c.points) for c in score.components]


def test_scoring_doc_states_the_threshold_and_the_rubric_file_in_effect():
    text = (DOCS / "SCORING.md").read_text()
    rubric = load_rubric()
    assert f"default **{rubric.threshold:g}**" in text
    for code in ("stale_at_first_sight", "score_below_threshold", "duplicate_recent_alert"):
        assert code in text and code in KILL_REASONS


def test_readme_settings_table_is_generated_from_the_code():
    text = README.read_text()
    start, end = "<!-- settings:start -->\n", "<!-- settings:end -->"
    block = text[text.index(start) + len(start) : text.index(end)]
    assert block == settings_markdown(), "regenerate the table: see config.settings_markdown()"
    assert all(name in block for name in ENV_VARS)


def test_readme_documents_every_command():
    text = README.read_text()
    parser = build_parser()
    commands = next(a for a in parser._actions if a.dest == "command").choices
    missing = [name for name in commands if f"`insiderdesk {name}" not in text and name != "version"]
    assert not missing, f"README.md does not document: {', '.join(missing)}"


def test_readme_links_point_at_files_that_exist():
    text = README.read_text()
    for target in re.findall(r"\]\(([^)#]+)\)", text):
        if "://" in target:
            continue
        assert (README.parent / target).exists(), f"README.md links to a missing file: {target}"
