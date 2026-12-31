"""Search results are read on demand, never added to the archive."""

from __future__ import annotations

from dtk.worker import registry
from dtk.worker.main import _archives_result


def test_searches_do_not_land_in_the_library() -> None:
    assert _archives_result(registry.Capability.SEARCH_POSTS) is False
    assert _archives_result(registry.Capability.SEARCH_AUTHORS) is False


def test_profile_and_timeline_results_are_still_archived() -> None:
    assert _archives_result(registry.Capability.AUTHOR_PROFILE) is True
    assert _archives_result(registry.Capability.AUTHOR_POSTS) is True
    assert _archives_result(registry.Capability.CONTENT_DETAIL) is True
