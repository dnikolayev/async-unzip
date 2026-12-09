"""Engine selection, and what only the threads engine does."""

# pylint: disable=protected-access,missing-function-docstring

import asyncio
import contextlib
import os
import threading
import types
import zipfile
import zlib

import pytest

from async_unzip import unzipper

OFF_LOOP = [
    "threads",
    pytest.param(
        "rust",
        marks=pytest.mark.skipif(
            "rust" not in unzipper.AVAILABLE_ENGINES,
            reason="the Rust extension is not built",
        ),
    ),
]


def _archive(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return path


def test_unknown_engine_is_rejected(tmp_path):
    archive = _archive(tmp_path / "a.zip", [("a.txt", b"x")])
    with pytest.raises(ValueError, match="Unknown engine"):
        asyncio.run(unzipper.unzip(archive, tmp_path / "out", engine="bogus"))


def test_the_extension_is_the_default_engine_where_it_is_built(monkeypatch):
    monkeypatch.setattr(unzipper, "DEFAULT_ENGINE", None)  # as shipped
    monkeypatch.setattr(unzipper, "_rs", None)
    assert unzipper._resolve_engine(None) == "async"

    monkeypatch.setattr(unzipper, "_rs", object())
    monkeypatch.setattr(unzipper, "AVAILABLE_ENGINES", ("async", "threads", "rust"))
    assert unzipper._resolve_engine(None) == "rust"
    assert unzipper._resolve_engine("threads") == "threads"
    assert unzipper._resolve_engine("async") == "async"


def test_the_environment_chooses_the_engine_of_an_unchanged_call(monkeypatch):
    monkeypatch.setattr(unzipper, "DEFAULT_ENGINE", None)  # as shipped
    monkeypatch.setattr(unzipper, "_rs", object())
    monkeypatch.setattr(unzipper, "AVAILABLE_ENGINES", ("async", "threads", "rust"))
    monkeypatch.setenv("ASYNC_UNZIP_ENGINE", "async")
    assert unzipper._resolve_engine(None) == "async"
    assert unzipper._resolve_engine("rust") == "rust"  # the call still wins

    monkeypatch.setenv("ASYNC_UNZIP_ENGINE", "bogus")
    with pytest.raises(ValueError, match="Unknown engine 'bogus'"):
        unzipper._resolve_engine(None)

    monkeypatch.setenv("ASYNC_UNZIP_ENGINE", "")
    assert unzipper._resolve_engine(None) == "rust"


def test_only_medium_and_large_native_deflate_entries_get_larger_default_buffers():
    select = unzipper._select_buffer_size
    assert select(999_999, None, native_deflate=True) == 32 * 1024
    assert select(1_000_000, None, native_deflate=True) == 1024 * 1024
    assert select(101_000_000, None, native_deflate=True) == 1024 * 1024
    assert select(1_000_000, 4096, native_deflate=True) == 4096
    assert select(1_000_000, None) == 64 * 1024


def test_rust_engine_without_the_extension_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(unzipper, "_rs", None)
    archive = _archive(tmp_path / "a.zip", [("a.txt", b"x")])
    with pytest.raises(RuntimeError, match="no compiled extension"):
        asyncio.run(unzipper.unzip(archive, tmp_path / "out", engine="rust"))
    monkeypatch.setattr(unzipper, "DEFAULT_ENGINE", None)
    monkeypatch.setenv("ASYNC_UNZIP_ENGINE", "rust")
    with pytest.raises(RuntimeError, match="no compiled extension"):
        asyncio.run(unzipper.unzip(archive, tmp_path / "out"))


@pytest.mark.skipif(
    "rust" not in unzipper.AVAILABLE_ENGINES, reason="the Rust extension is not built"
)
def test_an_unchanged_call_goes_through_the_installed_extension(tmp_path, monkeypatch):
    monkeypatch.setattr(unzipper, "DEFAULT_ENGINE", None)  # as shipped
    real, names = unzipper._rs, []

    def extract_entry(zip_path, name, *rest):
        names.append(name)
        return real.extract_entry(zip_path, name, *rest)

    spy = types.SimpleNamespace(StopFlag=real.StopFlag, extract_entry=extract_entry)
    monkeypatch.setattr(unzipper, "_rs", spy)
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("stored.txt", b"s" * 3000)
        handle.writestr("d/deflated.txt", b"d" * 3000, zipfile.ZIP_DEFLATED)
        handle.writestr("empty/", b"")
    out = tmp_path / "out"

    asyncio.run(unzipper.unzip(archive, out, max_workers=1))

    assert names == ["stored.txt", "d/deflated.txt"]
    assert (out / "stored.txt").read_bytes() == b"s" * 3000
    assert (out / "d/deflated.txt").read_bytes() == b"d" * 3000
    assert (out / "empty").is_dir()

    del names[:]
    asyncio.run(unzipper.unzip(archive, tmp_path / "out2", backend="zlib"))

    assert sorted(names) == ["d/deflated.txt", "stored.txt"]  # backend or not
    assert (tmp_path / "out2" / "d/deflated.txt").read_bytes() == b"d" * 3000
    with pytest.raises(ValueError, match="Unknown backend"):
        asyncio.run(unzipper.unzip(archive, tmp_path / "out3", backend="nope"))


@pytest.mark.parametrize("wbits", [-15, 15, 31], ids=["raw", "zlib", "gzip"])
def test_wrapped_deflate_streams_extract_on_every_engine(
    engine, tmp_path, monkeypatch, wbits
):
    payload = b"a stream in a wrapper " * 20000  # several blocks of output
    compressor = zlib.compressobj(6, zlib.DEFLATED, wbits)
    data = compressor.compress(payload) + compressor.flush()
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as handle:  # stored: the bytes as they are
        handle.writestr("w.bin", data)
        infos = handle.infolist()
    infos[0].compress_type = zipfile.ZIP_DEFLATED
    infos[0].file_size = len(payload)
    infos[0].CRC = zlib.crc32(payload)
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: infos)
    out = tmp_path / "out"

    asyncio.run(unzipper.unzip(archive, out))

    assert engine in unzipper.AVAILABLE_ENGINES
    assert (out / "w.bin").read_bytes() == payload


def test_a_huge_buffer_size_costs_no_more_than_the_entry(engine, tmp_path):
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("stored.txt", b"s" * 3000)
        handle.writestr("deflated.txt", b"d" * 3000, zipfile.ZIP_DEFLATED)
    out = tmp_path / "out"

    asyncio.run(unzipper.unzip(archive, out, buffer_size=2**62))

    assert engine in unzipper.AVAILABLE_ENGINES
    assert (out / "stored.txt").read_bytes() == b"s" * 3000
    assert (out / "deflated.txt").read_bytes() == b"d" * 3000


@pytest.mark.parametrize("engine_name", OFF_LOOP)
def test_off_loop_engines_need_no_async_file_backend(
    tmp_path, monkeypatch, engine_name
):
    monkeypatch.setattr(unzipper, "async_open", None)
    archive = _archive(tmp_path / "a.zip", [("d/a.txt", b"x" * 5000), ("e/", b"")])
    out = tmp_path / "out"

    written = asyncio.run(unzipper.unzip(archive, out, engine=engine_name))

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


@pytest.mark.parametrize("engine_name", OFF_LOOP)
def test_cancelling_an_off_loop_engine_stops_its_threads(tmp_path, engine_name):
    # buffer_size=1 makes every entry slow, so the cancel lands mid-archive.
    entries = [(f"{i}.bin", os.urandom(64 * 1024)) for i in range(40)]
    archive = _archive(tmp_path / "slow.zip", entries)
    out = tmp_path / "out"

    async def scenario():
        task = asyncio.ensure_future(
            unzipper.unzip(
                archive, out, buffer_size=1, max_workers=2, engine=engine_name
            )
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
            unzipper._extract_in_threads(extract, ["a"], [None], 1, threading.Event())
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


@pytest.mark.skipif(
    "rust" not in unzipper.AVAILABLE_ENGINES, reason="the Rust extension is not built"
)
def test_rust_stored_entry_checks_actual_bytes_copied(tmp_path):
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as handle:
        handle.writestr("s.bin", b"hello")
        info = handle.infolist()[0]
    tmp_out = tmp_path / "out.part"
    with pytest.raises(zipfile.BadZipFile, match="Decompressed size mismatch"):
        unzipper._rs.extract_entry(
            archive,
            info.filename,
            info.header_offset,
            info.compress_size,
            info.file_size + 1,
            info.CRC,
            info.compress_type,
            tmp_out,
            64,
            unzipper._rs.StopFlag(),
        )
