"""Engine selection, and what only the threads engine does."""

# pylint: disable=protected-access,missing-function-docstring

import asyncio
import contextlib
import os
import threading
import zipfile
import zlib

import pytest

from async_unzip import unzipper


def _archive(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return path


def test_unknown_engine_is_rejected(tmp_path):
    archive = _archive(tmp_path / "a.zip", [("a.txt", b"x")])
    with pytest.raises(ValueError, match="Unknown engine"):
        asyncio.run(unzipper.unzip(archive, tmp_path / "out", engine="bogus"))


def test_threads_engine_needs_no_async_file_backend(tmp_path, monkeypatch):
    monkeypatch.setattr(unzipper, "async_open", None)
    archive = _archive(tmp_path / "a.zip", [("d/a.txt", b"x" * 5000), ("e/", b"")])
    out = tmp_path / "out"

    written = asyncio.run(unzipper.unzip(archive, out, engine="threads"))

    assert written == [(out / "d/a.txt").resolve(), (out / "e").resolve()]
    assert (out / "d/a.txt").read_bytes() == b"x" * 5000
    assert (out / "e").is_dir()
    with pytest.raises(RuntimeError, match="No async file backend"):
        asyncio.run(unzipper.unzip(archive, out, engine="async"))


@pytest.mark.parametrize(
    "engine_name, on_loop_thread", [("async", True), ("threads", False)]
)
def test_engine_decides_which_thread_inflates(
    tmp_path, monkeypatch, engine_name, on_loop_thread
):
    seen = set()

    def factory(wbits):
        seen.add(threading.current_thread() is threading.main_thread())
        return zlib.decompressobj(wbits)

    monkeypatch.setitem(
        unzipper._AVAILABLE_BACKENDS,
        "probe",
        {"factory": factory, "errors": (zlib.error,)},
    )
    archive = _archive(tmp_path / "a.zip", [(f"{i}.txt", b"data" * 999) for i in "ab"])

    asyncio.run(
        unzipper.unzip(archive, tmp_path / "out", backend="probe", engine=engine_name)
    )

    assert seen == {on_loop_thread}


def test_cancelling_the_threads_engine_stops_its_threads(tmp_path):
    # buffer_size=1 makes every entry slow, so the cancel lands mid-archive.
    entries = [(f"{i}.bin", os.urandom(64 * 1024)) for i in range(40)]
    archive = _archive(tmp_path / "slow.zip", entries)
    out = tmp_path / "out"

    async def scenario():
        task = asyncio.ensure_future(
            unzipper.unzip(archive, out, buffer_size=1, max_workers=2, engine="threads")
        )
        await asyncio.sleep(0.05)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return task.cancelled()

    assert asyncio.run(scenario())
    # Once unzip() has raised, no worker is left and nothing is half written.
    assert not [t for t in threading.enumerate() if t.name.startswith("async-unzip")]
    written = list(out.iterdir()) if out.exists() else []
    assert not [path for path in written if path.suffix == ".part"]
    assert len(written) < len(entries)


def test_a_second_cancellation_still_waits_for_the_threads():
    started, release, finished = threading.Event(), threading.Event(), []

    def extract(entry, _created_dirs, _stop):
        started.set()
        release.wait(5)  # a worker in the middle of a block
        finished.append(entry)

    async def scenario():
        task = asyncio.ensure_future(
            unzipper._extract_in_threads(extract, ["a"], [None], 1)
        )
        await asyncio.to_thread(started.wait, 5)
        task.cancel()  # ends the gather: the call now waits for its pool
        await asyncio.sleep(0.05)
        task.cancel()  # must not end that wait
        await asyncio.sleep(0.05)
        returned_early = task.done()
        release.set()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        return returned_early, task.cancelled()

    returned_early, cancelled = asyncio.run(scenario())
    assert not returned_early
    assert cancelled
    assert finished == ["a"]


def test_unzip_stream_passes_the_engine_on(tmp_path, monkeypatch):
    archive = _archive(tmp_path / "a.zip", [("a.txt", b"streamed")])
    if unzipper.async_open is None:
        pytest.skip("unzip_stream spools through aiofiles or aiofile")

    async def chunks():
        yield archive.read_bytes()

    async def on_loop(*args, **kwargs):
        raise AssertionError("the async engine was used")

    monkeypatch.setattr(unzipper, "_extract_entry", on_loop)
    out = tmp_path / "out"

    asyncio.run(unzipper.unzip_stream(chunks(), out, engine="threads"))

    assert (out / "a.txt").read_bytes() == b"streamed"
