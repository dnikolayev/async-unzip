"""Shared fixtures."""

import pytest

from async_unzip import unzipper


@pytest.fixture(params=["async", "threads"])
def engine(request, monkeypatch):
    """Run the test once per extraction engine, as the default engine."""
    if request.param != "async" and request.node.get_closest_marker(
        "async_engine_only"
    ):
        pytest.skip("drives the async file shims directly")
    monkeypatch.setattr(unzipper, "DEFAULT_ENGINE", request.param)
    return request.param
