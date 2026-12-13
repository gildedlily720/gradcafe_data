"""Settings that cannot work are refused when they are read, with a sentence that names them."""

from __future__ import annotations

import pytest

from insiderdesk.config import Settings


def load(**env: str) -> Settings:
    return Settings.load(env, use_files=False)


def test_the_defaults_load():
    settings = load()
    assert settings.whale_poll_seconds == 60 and settings.whale_window_seconds == 900
    assert settings.whale_top_n >= settings.whale_min_wallets


def test_whales_are_polled_at_most_twice_a_minute():
    assert load(WHALE_POLL_SECONDS="30").whale_poll_seconds == 30
    with pytest.raises(ValueError, match="WHALE_POLL_SECONDS"):
        load(WHALE_POLL_SECONDS="10")


@pytest.mark.parametrize(("poll", "window"), [("60", "60"), ("120", "90"), ("300", "300")])
def test_a_window_no_longer_than_the_poll_interval_is_refused(poll, window):
    # The engine pauses the poll interval after each run, so with such a window every poll would
    # start cold, every row would be history and no whale signal could ever be live.
    with pytest.raises(ValueError, match="WHALE_WINDOW_SECONDS.*longer than WHALE_POLL_SECONDS"):
        load(WHALE_POLL_SECONDS=poll, WHALE_WINDOW_SECONDS=window)


def test_a_window_longer_than_the_poll_interval_is_accepted():
    settings = load(WHALE_POLL_SECONDS="120", WHALE_WINDOW_SECONDS="121")
    assert (settings.whale_poll_seconds, settings.whale_window_seconds) == (120, 121)


def test_a_tracked_list_smaller_than_a_cluster_is_refused():
    with pytest.raises(ValueError, match="WHALE_TOP_N=2 must be at least WHALE_MIN_WALLETS=3"):
        load(WHALE_TOP_N="2", WHALE_MIN_WALLETS="3")
    assert load(WHALE_TOP_N="3", WHALE_MIN_WALLETS="3").whale_top_n == 3
