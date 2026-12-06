"""Tests that run on the real aiofiles / aiofile backends (no stdlib shim).

The shims used elsewhere never yield to the event loop, so anything that
depends on real concurrency or on how files are created is checked here.
"""

# pylint: disable=protected-access,missing-function-docstring

import asyncio
import os
import re
import stat
import warnings
import zipfile
from pathlib import Path
from zipfile import BadZipFile

import pytest

from async_unzip import unzipper

pytestmark = pytest.mark.usefixtures("engine")

FIXTURE = Path(__file__).parent / "test_files" / "fixture_delta.zip"


@pytest.fixture(params=["aiofiles", "aiofile"])
def real_backend(request, monkeypatch, engine):
    if engine != "async":
        if request.param != "aiofiles":
            pytest.skip("only the async engine uses an async file backend")
        return
    opener = {
        "aiofiles": unzipper._AIOFILES_OPEN,
        "aiofile": unzipper._AIOFILE_OPEN,
    }[request.param]
    if opener is None:
        pytest.skip(f"{request.param} is not installed")
    monkeypatch.setattr(unzipper, "async_open", opener)
    monkeypatch.setattr(unzipper, "async_reader", request.param)


def _archive(path, entries):
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return path


def test_extracts_fixture(real_backend, tmp_path):
    out = tmp_path / "out"
    asyncio.run(unzipper.unzip(str(FIXTURE), path=out, max_workers=4))

    with zipfile.ZipFile(FIXTURE) as archive:
        expected = {
            info.filename: info.file_size
            for info in archive.infolist()
            if not info.is_dir()
        }
    extracted = {
        path.relative_to(out).as_posix(): path.stat().st_size
        for path in out.rglob("*")
        if path.is_file()
    }
    assert extracted == expected


def test_extracted_files_follow_the_umask(real_backend, tmp_path):
    archive = _archive(tmp_path / "a.zip", [("a.txt", b"x")])
    umask = os.umask(0)
    os.umask(umask)

    asyncio.run(unzipper.unzip(str(archive), path=tmp_path / "out"))

    mode = stat.S_IMODE((tmp_path / "out" / "a.txt").stat().st_mode)
    assert mode == 0o666 & ~umask


def test_long_entry_name_extracts(real_backend, tmp_path):
    name = "n" * 250 + ".txt"  # 254 bytes: one below the usual 255 limit
    archive = _archive(tmp_path / "a.zip", [(name, b"x")])

    asyncio.run(unzipper.unzip(str(archive), path=tmp_path / "out"))

    assert (tmp_path / "out" / name).read_bytes() == b"x"


def test_nothing_is_written_after_a_failure(
    real_backend, tmp_path, monkeypatch, caplog
):
    archive = _archive(
        tmp_path / "many.zip",
        [(f"f{idx:03d}.bin", os.urandom(500) * 100) for idx in range(200)],
    )
    with zipfile.ZipFile(archive) as handle:
        infos = handle.infolist()
    infos[0].CRC ^= 0xFFFFFFFF  # the first entry is corrupt
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: infos)
    out = tmp_path / "out"

    async def scenario():
        with pytest.raises(BadZipFile):
            await unzipper.unzip(str(archive), path=out, max_workers=4)
        at_error = sorted(path.name for path in out.iterdir())
        await asyncio.sleep(0.3)
        return at_error, sorted(path.name for path in out.iterdir())

    at_error, later = asyncio.run(scenario())
    assert later == at_error
    assert len(at_error) < 199  # the failure really interrupted the run
    assert not [name for name in later if name.endswith(".part")]
    # Stopping the workers must not make the event loop log errors (the
    # aiofile backend does when a write is cancelled half way).
    assert not [record for record in caplog.records if record.name == "asyncio"]


def test_duplicate_entry_name_last_one_wins(real_backend, tmp_path):
    archive = tmp_path / "dup.zip"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # zipfile: duplicate name
        _archive(archive, [("dup.txt", b"FIRST" * 50000), ("dup.txt", b"LAST")])

    out = tmp_path / "out"
    asyncio.run(unzipper.unzip(str(archive), path=out, max_workers=4))

    assert (out / "dup.txt").read_bytes() == b"LAST"


@pytest.mark.parametrize("workers", [1, 4])
def test_last_entry_wins_with_another_spelling_in_between(
    real_backend, tmp_path, workers
):
    # "./x.txt" is the same file as "x.txt". Extracted in order, as zipfile
    # does, the last entry of the archive is the one left on disk.
    archive = tmp_path / "alias.zip"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)  # zipfile: duplicate name
        _archive(
            archive,
            [("x.txt", b"FIRST"), ("./x.txt", b"MIDDLE"), ("x.txt", b"LAST")],
        )

    out = tmp_path / "out"
    written = asyncio.run(unzipper.unzip(str(archive), path=out, max_workers=workers))

    assert (out / "x.txt").read_bytes() == b"LAST"
    assert written == [(out / "x.txt").resolve()]


def test_filters_accept_a_string_and_any_iterable(real_backend, tmp_path):
    archive = _archive(tmp_path / "a.zip", [("a.txt", b"x"), ("b.csv", b"y")])

    by_name = asyncio.run(
        unzipper.unzip(str(archive), path=tmp_path / "one", files="a.txt")
    )
    by_regex = asyncio.run(
        unzipper.unzip(str(archive), path=tmp_path / "two", regex_files={r"csv$"})
    )
    by_compiled = asyncio.run(
        unzipper.unzip(
            str(archive), path=tmp_path / "three", regex_files=re.compile(r"csv$")
        )
    )

    assert [path.name for path in by_name] == ["a.txt"]
    assert [path.name for path in by_regex] == ["b.csv"]
    assert [path.name for path in by_compiled] == ["b.csv"]


def test_returned_paths_keep_archive_order(real_backend, tmp_path):
    archive = _archive(
        tmp_path / "a.zip", [(f"f{idx:02d}.txt", b"x") for idx in range(40)]
    )
    with zipfile.ZipFile(archive) as handle:
        names = handle.namelist()

    written = asyncio.run(unzipper.unzip(str(archive), path=tmp_path / "out"))

    assert [path.name for path in written] == names


def test_failure_stops_entries_in_progress(real_backend, tmp_path, monkeypatch):
    big = os.urandom(1 << 20) * 8  # over a hundred read blocks per entry
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("bad.txt", b"x")
        handle.writestr("stored.bin", big)
        handle.writestr("deflated.bin", big, zipfile.ZIP_DEFLATED, 1)
        infos = handle.infolist()
    # An encrypted entry is refused before its worker reads anything, so the
    # failure is seen while the other two have at most opened their files:
    # with 64-byte blocks each still has over a hundred thousand to go.
    infos[0].flag_bits |= 0x1
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: infos)
    out = tmp_path / "out"

    with pytest.raises(NotImplementedError):
        asyncio.run(
            unzipper.unzip(str(archive), path=out, max_workers=4, buffer_size=64)
        )

    # The entries in progress were cut short, not finished first. (On the
    # threads engine the failure can come before anything was created.)
    assert not out.exists() or list(out.iterdir()) == []


@pytest.mark.async_engine_only  # threads really run at once: no fixed bound
def test_failure_starts_no_new_entries(real_backend, tmp_path, monkeypatch):
    archive = tmp_path / "a.zip"
    with zipfile.ZipFile(archive, "w") as handle:
        handle.writestr("bad.txt", b"x")
        for idx in range(50):
            handle.writestr(f"empty{idx:02d}.txt", b"")
        infos = handle.infolist()
    infos[0].flag_bits |= 0x1  # refused before its worker awaits anything
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: infos)
    out = tmp_path / "out"

    with pytest.raises(NotImplementedError):
        asyncio.run(unzipper.unzip(str(archive), path=out, max_workers=4))

    # An empty entry has no block to stop at, so the three entries the other
    # workers had in hand may finish; none of the remaining 47 may start.
    assert len(list(out.iterdir())) <= 3
