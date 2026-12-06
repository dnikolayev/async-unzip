"""Shared fixtures."""

import pytest

from async_unzip import unzipper


@pytest.fixture(autouse=True)
def _async_unless_the_test_says_otherwise(monkeypatch):
    """Keep an installed async-unzip-rs from choosing the engine under test."""
    monkeypatch.setattr(unzipper, "DEFAULT_ENGINE", "async")


@pytest.fixture(params=["async", "threads", "rust"])
def engine(request, monkeypatch):
    """Run the test once per extraction engine, as the default engine."""
    if request.param != "async" and request.node.get_closest_marker(
        "async_engine_only"
    ):
        pytest.skip("drives the async file shims directly")
    if request.param not in unzipper.AVAILABLE_ENGINES:
        pytest.skip("async-unzip-rs is not installed")
    monkeypatch.setattr(unzipper, "DEFAULT_ENGINE", request.param)
    return request.param
