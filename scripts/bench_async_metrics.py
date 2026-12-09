"""Measure ZIP extraction and verify each output tree against the stdlib."""

import argparse
import asyncio
import hashlib
import json
import tempfile
import threading
import time
from pathlib import Path
from statistics import fmean
from typing import Iterable, Tuple
from zipfile import ZipFile

import psutil

from async_unzip import unzipper

HEARTBEAT_SECONDS = 0.01


def _positive_int(value):
    count = int(value)
    if count < 1:
        raise argparse.ArgumentTypeError("must be at least one")
    return count


def _parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--archives",
        nargs="+",
        required=True,
        help="List of ZIP paths to benchmark. Use label:path to override labels.",
    )
    parser.add_argument(
        "--workers",
        nargs="+",
        type=_positive_int,
        default=[1, 2, 4],
        help="Worker counts to test (default: 1 2 4).",
    )
    parser.add_argument(
        "--engine",
        nargs="+",
        choices=("stdlib", *unzipper.AVAILABLE_ENGINES),
        help="Engines to measure (default: installed default). A stdlib baseline "
        "always runs once per sample and archive.",
    )
    parser.add_argument(
        "--backend",
        choices=unzipper.AVAILABLE_BACKENDS,
        help="Decompressor for Python engines (default: stdlib zlib).",
    )
    parser.add_argument("--samples", type=_positive_int, default=3)
    return parser.parse_args()


def _normalize_archives(raw: Iterable[str]) -> Iterable[Tuple[str, Path]]:
    for item in raw:
        if ":" in item and not Path(item).drive:
            label, path = item.split(":", 1)
        else:
            label, path = Path(item).name, item
        yield label, Path(path).expanduser().resolve()


def _manifest(root):
    """Compare names, directories and file bytes without loading whole files."""
    entries = {}
    for path in root.rglob("*"):
        name = path.relative_to(root)
        if path.is_dir():
            entries[name] = None
        else:
            digest = hashlib.sha256()
            with path.open("rb") as stream:
                for block in iter(lambda: stream.read(1024 * 1024), b""):
                    digest.update(block)
            entries[name] = digest.digest()
    return entries


def _stdlib_extract(archive, destination):
    with ZipFile(archive) as source:
        source.extractall(destination)


async def _timed_extract(extract):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + HEARTBEAT_SECONDS
    max_lag = 0.0

    def heartbeat():
        nonlocal deadline, handle, max_lag
        now = loop.time()
        max_lag = max(max_lag, now - deadline)
        deadline = now + HEARTBEAT_SECONDS
        handle = loop.call_at(deadline, heartbeat)

    handle = loop.call_at(deadline, heartbeat)
    start_cpu = time.process_time()
    start = time.perf_counter()
    try:
        await extract
        duration = time.perf_counter() - start
        cpu_percent = 100 * (time.process_time() - start_cpu) / duration
        # A blocked loop may finish extraction before the queued callback runs.
        max_lag = max(max_lag, loop.time() - deadline)
        return duration, cpu_percent, max_lag * 1000
    finally:
        handle.cancel()


def _sample(archive, destination, engine, workers, backend):
    process = psutil.Process()
    cpu_samples = []
    memory = [process.memory_info().rss]
    stop = threading.Event()

    def sample_resources():
        process.cpu_percent()
        while not stop.wait(0.1):
            cpu_samples.append(process.cpu_percent())
            memory.append(process.memory_info().rss)

    sampler = threading.Thread(target=sample_resources)
    sampler.start()
    try:
        if engine == "stdlib":
            extraction = asyncio.to_thread(_stdlib_extract, archive, destination)
        else:
            extraction = unzipper.unzip(
                archive,
                path=destination,
                max_workers=workers,
                backend=backend,
                engine=engine,
            )
        duration, cpu, lag = asyncio.run(_timed_extract(extraction))
    finally:
        stop.set()
        sampler.join()
    memory.append(process.memory_info().rss)
    return duration, cpu, max([cpu, *cpu_samples]), fmean(memory), max(memory), lag


def _benchmark(archive, engine, workers, backend, samples, reference):
    results = []
    for _ in range(samples):
        with tempfile.TemporaryDirectory() as tmp_dir:
            destination = Path(tmp_dir)
            results.append(_sample(archive, destination, engine, workers, backend))
            actual = _manifest(destination)
            if reference is None:
                reference = actual
            elif actual != reference:
                raise RuntimeError(f"{engine} output differs from the stdlib baseline")

    durations, cpu, cpu_max, rss, rss_max, lag = zip(*results)
    return {
        "avg_seconds": fmean(durations),
        "samples": durations,
        "cpu_avg": fmean(cpu),
        "cpu_max": max(cpu_max),
        "mem_avg_mb": fmean(rss) / (1024 * 1024),
        "mem_max_mb": max(rss_max) / (1024 * 1024),
        "max_loop_lag_ms": max(lag),
        "loop_interval_ms": HEARTBEAT_SECONDS * 1000,
    }, reference


def main():
    args = _parse_args()
    engines = args.engine or [unzipper._resolve_engine(None)]
    configurations = [("stdlib", 1, "zlib")]
    for engine in dict.fromkeys(engines):
        if engine != "stdlib":
            codec = (
                "zlib-rs"
                if engine == "rust"
                else args.backend or unzipper.DEFAULT_BACKEND
            )
            configurations.extend((engine, workers, codec) for workers in args.workers)

    for label, path in _normalize_archives(args.archives):
        if not path.is_file():
            raise SystemExit(f"Archive not found: {path}")
        size_mb = round(path.stat().st_size / 1_000_000, 2)
        reference = None
        for engine, workers, codec in configurations:
            stats, reference = _benchmark(
                path, engine, workers, args.backend, args.samples, reference
            )
            stats.update(
                engine=engine,
                backend=codec,
                max_workers=workers,
                dataset=label,
                dataset_size_mb=size_mb,
            )
            print(json.dumps(stats), flush=True)


if __name__ == "__main__":
    main()
