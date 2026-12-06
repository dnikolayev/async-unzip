"""Shared fixtures."""

import pytest

from async_unzip import unzipper


@pytest.fixture(autouse=True)
def _async_unless_the_test_says_otherwise(monkeypatch):
    """Keep the built extension and the environment from choosing the engine."""
    monkeypatch.setattr(unzipper, "DEFAULT_ENGINE", "async")
    monkeypatch.delenv("ASYNC_UNZIP_ENGINE", raising=False)


@pytest.fixture(params=["async", "threads", "rust"])
def engine(request, monkeypatch):
    """Run the test once per extraction engine, as the default engine."""
    if request.param != "async" and request.node.get_closest_marker(
        "async_engine_only"
    ):
        pytest.skip("drives the async file shims directly")
    if request.param not in unzipper.AVAILABLE_ENGINES:
        pytest.skip("the Rust extension is not built")
    monkeypatch.setattr(unzipper, "DEFAULT_ENGINE", request.param)
    return request.param
