"""The documentation, and the words the command line prints, are checked against the code, so they
cannot drift.

Every worked example in docs/SCORING.md carries a marker ``<!-- score:<name>=<total> -->``. Each
name is rebuilt here as a real signal and scored by the real rubric; the totals must agree.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
import respx

from factories import (
    ARMED_SERVICES_MATCH,
    as_row,
    congress_signal,
    form4_filing,
    house_filing,
    insider_signal,
    wallet,
    whale_signal,
)
from helpers import no_sleep, run
from insiderdesk import cli, config
from insiderdesk.bots import brief as brief_module
from insiderdesk.bots import congress
from insiderdesk.bots.base import Context
from insiderdesk.bots.convergence import DATE_PRECISION_SLACK_HOURS, Convergence
from insiderdesk.bots.form4 import Form4Watch
from insiderdesk.bots.whales import POLL_OVERLAP_SECONDS
from insiderdesk.briefing import build_brief, plain
from insiderdesk.cli import build_parser
from insiderdesk.config import ENV_VARS, settings_markdown
from insiderdesk.http import RETRY_STATUSES, Http
from insiderdesk.models import DIR_SELL, KILL_REASONS, KILLED, Score, ScoreComponent
from insiderdesk.scoring import load_rubric, score_signal
from insiderdesk.scoring.evidence import ClusterMember, Evidence, gather
from insiderdesk.sources import prices
from insiderdesk.store import Store
from insiderdesk.timeutil import iso

TESTS = Path(__file__).resolve().parent
DOCS = TESTS.parent / "docs"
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


# The reasons CONVERGENCE kills or holds back a signal for (the source bots' codes carry a prefix).
SIGNAL_KILLS = [code for code in KILL_REASONS if not code.startswith(("f4_", "ptr_", "pm_"))]


@pytest.mark.parametrize("doc", ["SCORING.md", "ARCHITECTURE.md"])
def test_every_way_convergence_ends_a_signal_is_documented(doc):
    text = (DOCS / doc).read_text()
    missing = [code for code in SIGNAL_KILLS if f"`{code}`" not in text]
    assert not missing, f"docs/{doc} does not say when a signal ends as {', '.join(missing)}"


def test_the_way_brief_ends_a_signal_is_documented_and_named():
    """BRIEF parks a passed signal whose brief cannot be formatted as score_error too (R3H-11)."""
    written = set(re.findall(r'SIG_KILLED, "([a-z_]+)"', Path(brief_module.__file__).read_text()))
    assert written == {"score_error"}
    stated = {
        "ARCHITECTURE.md": "A passed signal whose brief cannot be formatted is parked as `killed` / "
        "`score_error` as well, counted as an error of BRIEF's pass, and the duplicates it held back are "
        "scored again.",
        "SCORING.md": "BRIEF ends a passed signal the same way when it cannot format its brief, and the "
        "duplicates that signal held back are scored again",
    }
    for doc, sentence in stated.items():
        assert sentence in _prose(DOCS / doc), doc
    assert "briefed" in KILL_REASONS["score_error"] and "briefed" in cli._CANDIDATE_KILLS["score_error"]


def test_readme_settings_table_is_generated_from_the_code():
    text = README.read_text()
    start, end = "<!-- settings:start -->\n", "<!-- settings:end -->"
    block = text[text.index(start) + len(start) : text.index(end)]
    assert block == settings_markdown(), "regenerate the table: see config.settings_markdown()"
    assert all(name in block for name in ENV_VARS)


def test_the_congress_cluster_setting_says_its_window_reaches_both_sides_of_the_trade(settings, store):
    """R3X-03: CONGRESS_CLUSTER_DAYS was described as a look-back window, yet a member's trade 29 days
    after the signal's counts toward its cluster, as a later purchase does for FORM4_CLUSTER_DAYS. A
    trade on the other side of the ticker does not count."""
    later = {"tx_date": "2027-01-01", "published_at": "2027-01-05T00:00:00Z"}  # 29 days after the signal's
    store.save_filing(house_filing())  # bought on 2026-12-03, the signal's trade
    store.save_filing(house_filing(doc_id="20039030", member="Hon. Luis Ortega", bioguide="O000902", **later))
    seller = {"member": "Hon. Seller", "bioguide": "S000904", "tx_code": "sale_full"}
    store.save_filing(house_filing(doc_id="20039031", **seller, **later))
    signal_id, _ = store.upsert_signal(congress_signal())
    cluster = gather(store.get_signal(signal_id), store, settings).cluster
    assert sorted(member.name for member in cluster) == ["Hon. Dana Whitfield", "Hon. Luis Ortega"]
    for name, trade in (("FORM4_CLUSTER_DAYS", "a purchase"), ("CONGRESS_CLUSTER_DAYS", "a trade")):
        assert ENV_VARS[name][1].startswith(f"Days either side of {trade} for counting distinct "), name
    assert "the same way" in ENV_VARS["CONGRESS_CLUSTER_DAYS"][1]


def test_readme_documents_every_command():
    text = README.read_text()
    parser = build_parser()
    commands = next(a for a in parser._actions if a.dest == "command").choices
    missing = [name for name in commands if f"`insiderdesk {name}" not in text and name != "version"]
    assert not missing, f"README.md does not document: {', '.join(missing)}"


def test_readme_names_the_credentials_the_desk_keeps():
    """S28: the README said the desk "holds no keys", but it keeps a Discord webhook URL, may keep a
    keyed Polygon RPC address and keeps the Senate eFD session cookie in its database."""
    opening = " ".join(README.read_text().split("## Read this first")[0].split())
    assert "holds no keys" not in opening
    for kept in ("Discord webhook URL", "Polygon RPC address", "eFD session cookie"):
        assert kept in opening, kept


def test_readme_links_point_at_files_that_exist():
    text = README.read_text()
    for target in re.findall(r"\]\(([^)#]+)\)", text):
        if "://" in target:
            continue
        assert (README.parent / target).exists(), f"README.md links to a missing file: {target}"


def test_the_always_on_guide_links_files_and_names_real_commands_and_settings():
    """docs/ALWAYS_ON.md is the step-by-step version of the README's "Running it all day": its links,
    the commands it tells people to type and the numbers it quotes must stay true to the code."""
    guide = DOCS / "ALWAYS_ON.md"
    text = guide.read_text()
    assert "docs/ALWAYS_ON.md" in README.read_text()
    for target in re.findall(r"\]\(([^)#]+)\)", text):
        if "://" not in target:
            assert (guide.parent / target).exists(), f"docs/ALWAYS_ON.md links to a missing file: {target}"
    commands = next(a for a in build_parser()._actions if a.dest == "command").choices
    named = set(re.findall(r"insiderdesk ([a-z][a-z-]*)", text))
    assert {"service", "doctor", "test-brief", "config", "run"} <= named
    assert named <= set(commands), f"docs/ALWAYS_ON.md names unknown commands: {named - set(commands)}"
    for action in ("install", "status", "uninstall"):
        assert f"insiderdesk service {action}" in text
    assert "--send" in commands["test-brief"]._option_string_actions
    assert "--stay-awake" in commands["run"]._option_string_actions
    prose = _prose(guide)
    assert f"`ALERT_MAX_AGE_HOURS` ({ENV_VARS['ALERT_MAX_AGE_HOURS'][0]} hours)" in prose
    compose = (DOCS.parent / "deploy" / "docker-compose.yml").read_text()
    assert "restart: unless-stopped" in compose and "`restart: unless-stopped`" in prose
    assert '"127.0.0.1:8765:8765"' in compose and "ssh -L 8766:127.0.0.1:8765" in text


def _prose(path: Path) -> str:
    """A document's text with its line breaks undone, so that a phrase is found across them."""
    return " ".join(path.read_text().split())


def test_readme_names_the_commands_without_a_db_option():
    commands = next(a for a in build_parser()._actions if a.dest == "command").choices
    without = sorted(name for name, p in commands.items() if "--db" not in p._option_string_actions)
    names = " and ".join(f"`{name}`" for name in without)
    assert f"Every command except {names} takes `--db PATH`" in _prose(README)


def test_the_terminal_section_says_which_host_names_a_proxy_needs():
    """A proxy that passes on its own name gets 400 on every page unless that name is allowed
    (tests/test_web.py shows both answers)."""
    terminal = " ".join(README.read_text().split("## The terminal")[1].split("\n## ")[0].split())
    assert "authenticating proxy in front of it" in terminal
    assert (
        "A proxy that passes on the name it is reached by needs that name in `INSIDERDESK_ALLOWED_HOSTS`; "
        "any other Host header gets 400." in terminal
    )
    assert "Any other Host header gets 400" in ENV_VARS["INSIDERDESK_ALLOWED_HOSTS"][1]


# Claims the documents once made that the code contradicts.
RETIRED = {
    "first-start": (
        "README.md",
        "Only records published after the desk opened can become briefs",
        "a record published within ALERT_MAX_AGE_HOURS before the first start is news (Form4Watch._is_history)",
    ),
    "prices": (
        "README.md",
        "used only for the paper ledger",
        "CONGRESS RADAR uses the price helper too: the entry reference of a congressional brief",
    ),
    "rescore": (
        "docs/SCORING.md",
        "can pass a week later",
        "a re-score never briefs old news: Convergence.decide checks the age before the threshold",
    ),
    "contradicted-cluster": (
        "docs/ARCHITECTURE.md",
        "contradicts before it is emitted is never emitted",
        "WHALE TRACKER checks such a cluster again while its window is open (tests/test_whales_bot.py)",
    ),
    "real-filings": (
        "docs/sources/sec.md",
        "are to be written",
        "tests/test_form4_real.py runs the Form 4 code over tests/fixtures/sec/real",
    ),
    "contradicted-cluster-emitted": (
        "docs/ARCHITECTURE.md",
        "if a later check finds every fill, it is emitted then",
        "it is emitted once no fill is contradicted, with onchain_verified null while one is unchecked",
    ),
    "prices-filters": (
        "src/insiderdesk/sources/prices.py",
        "It never feeds the filters",
        "CONGRESS RADAR kills a row the price data lists as a fund or ETF (ptr_fund_or_etf)",
    ),
    "price-condition": (
        "src/insiderdesk/bots/congress.py",
        "a price is context, never a condition",
        "the price data's instrument type is fund evidence: it can kill a row",
    ),
    "killed-revived": (
        "src/insiderdesk/store.py",
        "may be revived by new evidence",
        "a re-score never revives a signal older than ALERT_MAX_AGE_HOURS (Convergence.decide)",
    ),
    "whale-first-poll": (
        "README.md",
        "fills made before the desk started watching a wallet are always history",
        "a fill made before the first poll but served by a later poll is live (whales.POLL_OVERLAP_SECONDS)",
    ),
}


@pytest.mark.parametrize("name", sorted(RETIRED))
def test_a_retired_claim_stays_out_of_the_documents(name):
    path, claim, why = RETIRED[name]
    assert claim not in _prose(DOCS.parent / path), f"{path}: {why}"


def test_first_start_history_is_decided_by_age_as_the_readme_says(settings, store):
    hours = float(ENV_VARS["ALERT_MAX_AGE_HOURS"][0])
    dated = hours + DATE_PRECISION_SLACK_HOURS
    stated = f"`ALERT_MAX_AGE_HOURS` ({hours:g} hours; {dated:g} for one stamped with a date only)"
    assert stated in _prose(README)
    assert "ALERT_MAX_AGE_HOURS" in ENV_VARS["CONGRESS_BACKFILL_DAYS"][1]
    # On an empty database (a first start) the rule is the record's age, and nothing else.
    bot = Form4Watch(Context(settings=settings, store=store, http=Http(settings, store, sleep=no_sleep)))
    now = datetime(2026, 12, 10, 22, 30, tzinfo=timezone.utc)
    limit = settings.alert_max_age_hours
    assert not bot._is_history(iso(now - timedelta(hours=limit - 1)), None, now)
    assert bot._is_history(iso(now - timedelta(hours=limit + 1)), None, now)
    # A 4/A counts from the original it amends (the date it gives for it, with a day's slack).
    assert "(a 4/A counts from the original it amends, so the amendment of an older filing is history)" in (
        _prose(README)
    )
    old, recent = (SimpleNamespace(date_of_original_submission=d) for d in ("2026-11-19", "2026-12-10"))
    assert bot._original_is_history(old, now) and not bot._original_is_history(recent, now)
    # Polymarket: what the first poll of a wallet returns is history; a later poll reads back a little.
    looks_back = f"(each poll reads back to {POLL_OVERLAP_SECONDS} s before the previous one)"
    for doc in (README, DOCS / "ARCHITECTURE.md"):
        assert "the first poll after a gap longer than" in _prose(doc) and looks_back in _prose(doc), doc.name


def test_the_price_helper_is_documented_where_congress_radar_uses_it():
    ref = {"date": "2026-12-03", "close": 101.25, "last": 104.5, "source": "yahoo"}
    detail = {"components": [], "threshold": 80, "total": 85}
    brief = plain(build_brief(as_row(congress_signal(ref_price=ref), score=85.0, score_detail=detail)))
    assert "entry ref $101.25 close on 2026-12-03" in brief  # a figure the report does not give
    for text in (ENV_VARS["PRICE_PROVIDER"][1], _prose(README), " ".join(prices.__doc__.split())):
        assert "CONGRESS RADAR" in text and "fund or ETF" in text
    assert "used only" not in ENV_VARS["PRICE_PROVIDER"][1]
    assert "a closing price and the instrument type (optional; a fund or ETF kills the row)" in " ".join(
        congress.__doc__.split()
    )


def test_insider_overlap_counts_only_purchases_form4_watch_kept(settings, tmp_path):
    def overlap(disposition: str, reason: str | None) -> bool:
        settings.db_path = tmp_path / f"{disposition}.db"
        store = Store(settings.db_path)
        # The issuer's CEO bought on the open market two days before the member's purchase.
        store.save_filing(
            form4_filing(
                tx_date="2026-12-01",
                published_at="2026-12-02T21:05:00Z",
                disposition=disposition,
                kill_reason=reason,
            )
        )
        signal_id = store.upsert_signal(congress_signal())[0]
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        http = Http(settings, store, sleep=no_sleep)
        run(Convergence(Context(settings=settings, store=store, http=http, now=lambda: now)).run_once())
        components = store.get_signal(signal_id)["score_detail"]["components"]
        store.close()
        return any(c["code"] == "insider_overlap" for c in components)

    assert overlap("kept", None)
    assert not overlap(KILLED, "f4_below_threshold")  # the insider cluster counts it; the overlap does not
    row = next(
        line
        for line in (DOCS / "SCORING.md").read_text().splitlines()
        if line.startswith("| insider overlap")
    )
    assert "that FORM 4 WATCH kept" in row


def test_no_document_says_the_http_layer_retries_a_429():
    """http.py retries 5xx answers (and Discord's 429); any other 429 pauses the host at once."""
    assert 429 not in RETRY_STATUSES

    def sentences(text: str) -> list[str]:  # table rows, and the sentences of everything else
        out: list[str] = []
        for block in re.split(r"\n\s*\n", text):
            lines = block.splitlines()
            out += [line for line in lines if line.lstrip().startswith("|")]
            prose = " ".join(line.strip() for line in lines if not line.lstrip().startswith("|"))
            out += re.split(r"(?<=[.!?])\s+(?=[-*(`A-Z])", prose)
        return out

    wrong = [
        f"{path.relative_to(DOCS.parent)}: {line}"
        for path in [README, *sorted(DOCS.rglob("*.md"))]
        for line in sentences(path.read_text())
        if "429" in line
        and re.search(r"\bretr(?:y|ies|ied|ying)\b", line)
        and re.search(r"http\.py|HTTP layer|\bHttp\b", line)
        and "Discord" not in line
        and not re.search(r"\b(?:not|no longer|neither|never|nor)\b", line)
    ]
    assert not wrong, "\n".join(wrong)


def test_sec_notes_name_the_test_of_the_real_filings():
    assert "`tests/test_form4_real.py` runs the Form 4 code" in _prose(DOCS / "sources" / "sec.md")
    assert (TESTS / "test_form4_real.py").exists()


def test_real_filings_manifest_agrees_with_their_test():
    from test_form4_real import CODE_DISAGREES

    text = _prose(TESTS / "fixtures" / "sec" / "real" / "MANIFEST.md")
    assert ("`CODE_DISAGREES` is empty" in text) == (not CODE_DISAGREES)
    if CODE_DISAGREES:
        assert all(file in text for file in CODE_DISAGREES)
    else:
        assert not re.search(r"marks [^.]*`xfail", text), "the manifest names an xfail the test does not have"


# --- the words the command line prints -------------------------------------------------------------
@pytest.fixture
def desk(tmp_path, monkeypatch):
    """The command line on a private database, with no .env file and no inherited setting."""
    monkeypatch.setattr(config, "_env_files", lambda cwd=None: [])
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    db = tmp_path / "desk.db"
    monkeypatch.setenv("INSIDERDESK_DB", str(db))
    monkeypatch.setenv("PRICE_PROVIDER", "none")
    monkeypatch.setenv("POLYGON_RPC_URL", "none")
    return db


def _scored(store: Store, signal, status: str, reason: str | None = None, *, total=50.0, veto=False) -> int:
    signal_id = store.upsert_signal(signal)[0]
    parts = [ScoreComponent("dissolved", -100.0, "the cluster dissolved")] if veto else []
    store.save_score(
        signal_id, Score(total, parts, 80.0, "test", vetoed=veto), status=status, kill_reason=reason
    )
    return signal_id


def test_stats_says_why_each_killed_candidate_died(desk, capsys):
    """Only the candidates under the threshold are called that: the rest of the killed ones are
    counted by their stored reason, as the terminal's funnel does, and unscored ones are shown."""
    store = Store(desk)
    for n in (1, 2):
        _scored(store, insider_signal(accession=f"0000999001-26-00011{n}"), KILLED, "score_below_threshold")
    old = _scored(store, insider_signal(accession="0000999001-26-000113"), KILLED, "score_below_threshold")
    store.execute(
        "UPDATE signals SET created_at = ? WHERE id = ?",
        (iso(datetime.now(timezone.utc) - timedelta(days=3)), old),
    )
    _scored(store, whale_signal(), KILLED, "score_below_threshold", total=0.0, veto=True)
    _scored(
        store, insider_signal(accession="0000999001-26-000114"), KILLED, "stale_at_first_sight", total=85.0
    )
    broken = store.upsert_signal(insider_signal(accession="0000999001-26-000115"))[0]
    store.set_signal_status(broken, KILLED, "score_error")
    store.upsert_signal(insider_signal(accession="0000999001-26-000116"))  # waiting for CONVERGENCE
    _scored(store, insider_signal(accession="0000999001-26-000117"), "passed", total=85.0)
    _scored(store, congress_signal(), "suppressed", "duplicate_recent_alert", total=85.0)
    history = insider_signal(accession="0000999001-26-000118", is_backfill=True)
    _scored(store, history, KILLED, "stale_at_first_sight")
    store.close()

    assert cli.main(["stats"]) == 0
    out = capsys.readouterr().out
    assert "candidates 9 · killed 6 · not yet scored 1 · passed 1 · suppressed duplicates 1 ·" in out
    breakdown = "1 vetoed · 1 too old to brief when scored · 1 could not be scored or briefed\n"
    assert f"killed candidates: 3 below the threshold · {breakdown}" in out
    assert cli.main(["stats", "--window", "24h"]) == 0  # the window rule is the funnel's
    out = capsys.readouterr().out
    assert (
        "candidates 8 · killed 5 ·" in out
        and f"killed candidates: 2 below the threshold · {breakdown}" in out
    )


def test_once_keeps_failed_requests_out_of_the_unread_column(desk, capsys):
    """A failed request is an error, not a record that could not be read."""
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=httpx.Response(400, text="bad request"))
        assert cli.main(["once", "--bots", "whales", "--log-level", "CRITICAL"]) == 0
    lines = capsys.readouterr().out.splitlines()
    names = next(line for line in lines if line.startswith("bot ")).split()
    cells = next(line for line in lines if line.startswith("WHALE TRACKER")).split()
    counts = dict(zip(names[2:8], cells[3:9], strict=True))  # after the two-word title and the run state
    assert counts == {
        "scanned": "0",
        "kept": "0",
        "killed": "0",
        "unread": "0",
        "errors": "1",
        "signals": "0",
    }
