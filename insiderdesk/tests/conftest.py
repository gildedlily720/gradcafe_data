from __future__ import annotations

from pathlib import Path

import pytest

from helpers import FIXTURES
from insiderdesk.config import Settings
from insiderdesk.store import Store


@pytest.fixture
def fixtures() -> Path:
    return FIXTURES


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Settings that never read the developer's real environment or .env files."""
    return Settings(
        sec_user_agent="Test Operator ops@example.org",
        user_agent="insiderdesk-test/0 (unit tests)",
        db_path=tmp_path / "test.db",
        price_provider="none",
    )


@pytest.fixture
def store(settings: Settings):
    s = Store(settings.db_path)
    yield s
    s.close()


def pytest_collection_modifyitems(config, items):
    """On a Python whose html.parser lacks the fixes of 2025 the Senate source reads no page and its
    feed stays off by design (README, docs/SENATE_AGREEMENT.md). The tests that read Senate pages
    are skipped there, with that reason, instead of failing. A test marked ``any_html_parser`` checks
    what the source does on such a parser, so it runs there too."""
    from insiderdesk.sources.senate import html_parser_problem

    problem = html_parser_problem()
    if problem is None:
        return
    skip = pytest.mark.skip(reason=f"the Senate source does not run on this Python: {problem}")
    for item in items:
        if item.get_closest_marker("any_html_parser"):
            continue
        if item.get_closest_marker("senate_parser") or item.path.name == "test_senate.py":
            item.add_marker(skip)
