"""Regression checks for the benchmark's comparisons and timing boundary."""

import asyncio
import json
import runpy
import sys
import time
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import pytest

from async_unzip import unzipper

BENCHMARK = Path(__file__).resolve().parents[1] / "scripts" / "bench_async_metrics.py"


def test_compares_real_engines_to_one_stdlib_baseline(tmp_path, monkeypatch, capsys):
    """Emit the actual codec and check all runs against the same output."""
    archive = tmp_path / "small.zip"
    with ZipFile(archive, "w", ZIP_DEFLATED) as source:
        source.writestr("a/data", b"sample" * 100)
        source.writestr("empty/", b"")
    engines = ["threads"]
    if "rust" in unzipper.AVAILABLE_ENGINES:
        engines.append("rust")
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "benchmark",
            "--archives",
            str(archive),
            "--workers",
            "1",
            "2",
            "--engine",
            *engines,
            "--samples",
            "1",
        ],
    )
    runpy.run_path(str(BENCHMARK), run_name="__main__")
    rows = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    expected = [("stdlib", "zlib", 1), ("threads", "zlib", 1), ("threads", "zlib", 2)]
    if "rust" in engines:
        expected.extend([("rust", "zlib-rs", 1), ("rust", "zlib-rs", 2)])
    assert [
        (row["engine"], row["backend"], row["max_workers"]) for row in rows
    ] == expected
    assert all(len(row["samples"]) == 1 and row["avg_seconds"] > 0 for row in rows)


def test_same_size_corrupt_output_fails_the_comparison(tmp_path, monkeypatch):
    """Names and sizes alone would miss this output mismatch."""
    benchmark = runpy.run_path(str(BENCHMARK))["_benchmark"]
    archive = tmp_path / "small.zip"
    with ZipFile(archive, "w") as source:
        source.writestr("data", b"first")
    _, reference = benchmark(archive, "stdlib", 1, None, 1, None)

    async def wrong_bytes(_archive, path, **_kwargs):
        (path / "data").write_bytes(b"other")

    monkeypatch.setattr(unzipper, "unzip", wrong_bytes)
    with pytest.raises(RuntimeError, match="output differs"):
        benchmark(archive, "threads", 1, None, 1, reference)


def test_loop_lag_captures_a_stall_at_extraction_end():
    """The last missed heartbeat still counts when no callback could run."""
    measured = runpy.run_path(str(BENCHMARK))

    async def stall():
        time.sleep(4 * measured["HEARTBEAT_SECONDS"])

    _, _, lag = asyncio.run(measured["_timed_extract"](stall()))
    assert lag >= 2 * measured["HEARTBEAT_SECONDS"] * 1000
