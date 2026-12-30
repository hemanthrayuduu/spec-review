"""The source list matches the owner's decisions: the test set is synthetic (Cedar Falls, 2026-11-01), two real packages
are unlabeled demo packages, and three are checks that run once and are never used to build (2026-12-29)."""

from spec_review.config import SOURCES_FILE
from spec_review.sources import load_sources

DEMO = {"sandy_membrane_rfp", "avila_beach_mbr_rfp"}
CHECK = {"manor_wwtp_phase2", "san_luis_headworks_rfp", "san_luis_mbr_rfp"}


def test_the_real_packages_keep_their_roles_and_no_listed_source_is_test() -> None:
    sources = {s.id: s.role for s in load_sources(SOURCES_FILE)}
    assert {i for i, role in sources.items() if role == "demo"} == DEMO
    assert {i for i, role in sources.items() if role == "check"} == CHECK
    assert "test" not in sources.values()  # the only test package is generated, not downloaded


def test_the_books_the_reading_rule_was_built_on_are_dev() -> None:
    sources = {s.id: s.role for s in load_sources(SOURCES_FILE)}
    assert sources["tulsa_haikey_creek_specs"] == sources["wheeling_bid_book"] == "dev"
