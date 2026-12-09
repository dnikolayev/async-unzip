"""Security and robustness tests for async_unzip.unzipper.

These cover the hardening added on top of the original extractor: path
traversal (Zip Slip) protection, encrypted-entry rejection, bounded
decompression with a declared-size guard, and the extracted-path return value.
"""

# pylint: disable=protected-access,missing-function-docstring

import asyncio
import os
import threading
import tracemalloc
import zipfile
import zlib
from pathlib import Path
from zipfile import BadZipFile

import pytest

from async_unzip import unzipper

pytestmark = pytest.mark.usefixtures("engine")


def _run_with_timeout(coro_factory, timeout=15):
    """Run an async call in a daemon thread, failing if it never returns.

    The infinite-loop regression is a tight synchronous spin (no await on the
    empty-chunk path), so asyncio's own timeout cannot interrupt it; a watchdog
    thread lets the test fail cleanly instead of hanging the whole suite.
    """
    box = {}

    def runner():
        try:
            box["value"] = asyncio.run(coro_factory())
        except BaseException as exc:  # noqa: BLE001 - re-raised on the caller
            box["error"] = exc

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    thread.join(timeout)
    if thread.is_alive():
        raise AssertionError(
            "extraction did not terminate within "
            f"{timeout}s (possible infinite loop)"
        )
    if "error" in box:
        raise box["error"]
    return box.get("value")


def _infolist(archive_path):
    with zipfile.ZipFile(archive_path) as archive:
        return archive.infolist()


BACKENDS = ["zlib"]
try:  # optional accelerators, exercised when installed
    import zlib_ng  # noqa: F401

    BACKENDS.append("zlib-ng")
except ImportError:  # pragma: no cover - depends on environment
    pass
try:
    import isal  # noqa: F401

    BACKENDS.append("python-isal")
except ImportError:  # pragma: no cover - depends on environment
    pass


class _AsyncFile:
    def __init__(self, fp):
        self._fp = fp

    async def read(self, size=-1):
        return self._fp.read(size)

    async def write(self, data):
        return self._fp.write(data)

    async def seek(self, offset, whence=0):
        self._fp.seek(offset, whence)
        return self._fp.tell()


class _AsyncOpen:
    def __init__(self, path, mode):
        self._path = path
        self._mode = mode
        self._fp = None

    async def __aenter__(self):
        self._fp = open(self._path, self._mode)  # pylint: disable=consider-using-with
        return _AsyncFile(self._fp)

    async def __aexit__(self, exc_type, exc, tb):
        if self._fp:
            self._fp.close()


def _configure_async_reader(monkeypatch):
    def _async_open(path, mode="rb"):
        return _AsyncOpen(path, mode)

    monkeypatch.setattr(unzipper, "async_reader", "aiofiles", raising=False)
    monkeypatch.setattr(unzipper, "async_open", _async_open, raising=False)


class _AsyncChunkStream:
    def __init__(self, chunks):
        self._chunks = list(chunks)

    async def read(self, _size=-1):
        if self._chunks:
            return self._chunks.pop(0)
        return b""


class _AsyncRecorder:
    def __init__(self):
        self.data = bytearray()

    async def write(self, payload):
        self.data.extend(payload)


# --------------------------------------------------------------------------
# Zip Slip / path traversal
# --------------------------------------------------------------------------


def test_safe_destination_allows_nested_relative(tmp_path):
    root = tmp_path / "out"
    resolved = unzipper._safe_destination(root, "a/b/c.txt")
    assert resolved == (root / "a" / "b" / "c.txt").resolve()


@pytest.mark.parametrize(
    "evil_name",
    [
        "../escape.txt",
        "../../escape.txt",
        "a/../../escape.txt",
        "/abs/escape.txt",
        "a/..",  # a file may not replace the extraction directory itself
        ".",
    ],
)
def test_safe_destination_rejects_escapes(tmp_path, evil_name):
    root = tmp_path / "out"
    with pytest.raises(BadZipFile):
        unzipper._safe_destination(root, evil_name)


def test_safe_destination_lets_a_directory_entry_name_the_root(tmp_path):
    root = tmp_path / "out"
    assert unzipper._safe_destination(root, "a/../", True) == root


def test_safe_destination_accepts_the_extended_length_prefix(tmp_path, monkeypatch):
    # What Windows' resolve() returns when the path changed on disk while it
    # looked, as when another worker creates the parent directory.
    root = (tmp_path / "out").resolve()
    resolve = Path.resolve
    monkeypatch.setattr(
        Path, "resolve", lambda self, *args: Path("\\\\?\\" + str(resolve(self, *args)))
    )

    assert unzipper._safe_destination(root, "a/b.txt") == root / "a" / "b.txt"
    with pytest.raises(BadZipFile):
        unzipper._safe_destination(root, "../escape.txt")


@pytest.mark.parametrize(
    "resolved, plain",
    [
        ("\\\\?\\C:\\out\\f.txt", "C:\\out\\f.txt"),
        ("\\\\?\\UNC\\server\\share\\f.txt", "\\\\server\\share\\f.txt"),
        ("C:\\out\\f.txt", "C:\\out\\f.txt"),
        ("/out/f.txt", "/out/f.txt"),
    ],
)
def test_without_extended_prefix(resolved, plain):
    assert unzipper._without_extended_prefix(resolved) == plain


@pytest.mark.skipif(os.name != "nt", reason="Windows path resolution")
def test_a_directory_created_during_resolve_is_not_an_escape(tmp_path, monkeypatch):
    import ntpath  # pylint: disable=import-outside-toplevel

    root = (tmp_path / "out").resolve()  # does not exist yet
    final_path_name = ntpath._getfinalpathname
    failed = []

    def created_after_the_first_look(path):
        try:
            return final_path_name(path)
        except OSError:
            if not failed:
                failed.append(path)
                root.mkdir()  # what another worker thread does at this moment
            raise

    monkeypatch.setattr(ntpath, "_getfinalpathname", created_after_the_first_look)

    assert unzipper._safe_destination(root, "f.txt") == root / "f.txt"


@pytest.mark.parametrize("backend", unzipper.AVAILABLE_BACKENDS)
def test_corrupt_deflate_data_raises_zlib_error(tmp_path, monkeypatch, backend):
    # zlib-ng and isal have their own error classes; callers should not need
    # to know which backend is active to catch a corrupt entry.
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "corrupt.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        # Level 0 writes plain "stored" deflate blocks, easy to walk below.
        archive.writestr("a.bin", bytes(300_000), zipfile.ZIP_DEFLATED, 0)
    info = _infolist(archive_path)[0]
    raw = bytearray(archive_path.read_bytes())
    block = info.header_offset + 30 + len(info.filename)
    for _ in range(2):  # walk to the third block, past the stream probe
        block += 5 + int.from_bytes(raw[block + 1 : block + 3], "little")
    raw[block + 3] ^= 0xFF  # its length no longer matches the check field
    archive_path.write_bytes(raw)

    target = tmp_path / "out"
    with pytest.raises(zlib.error):
        asyncio.run(unzipper.unzip(str(archive_path), path=target, backend=backend))
    assert list(target.iterdir()) == []


def test_unzip_rejects_parent_traversal(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "evil.zip"
    info = zipfile.ZipInfo("../escape.txt")
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(info, b"pwned")

    target = tmp_path / "out"
    with pytest.raises(BadZipFile):
        asyncio.run(unzipper.unzip(str(archive_path), path=target))

    # The malicious entry must not have been written outside the target.
    assert not (tmp_path / "escape.txt").exists()


def test_unsafe_entry_is_refused_before_anything_is_written(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "evil.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("good.txt", b"fine")
        archive.writestr(zipfile.ZipInfo("../escape.txt"), b"pwned")

    target = tmp_path / "out"
    with pytest.raises(BadZipFile):
        asyncio.run(unzipper.unzip(str(archive_path), path=target, max_workers=1))

    assert not target.exists()
    assert not (tmp_path / "escape.txt").exists()


def test_unzip_stream_in_memory_is_deprecated(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "m.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a.txt", b"hi")

    async def chunks():
        yield archive_path.read_bytes()

    with pytest.warns(DeprecationWarning, match="in_memory=True"):
        asyncio.run(
            unzipper.unzip_stream(chunks(), path=tmp_path / "out", in_memory=True)
        )
    assert (tmp_path / "out" / "a.txt").read_bytes() == b"hi"


def test_unzip_stream_in_memory_extracts_a_repeated_name_once(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "dup.zip"
    with pytest.warns(UserWarning, match="Duplicate name"):
        with zipfile.ZipFile(archive_path, "w") as archive:
            archive.writestr("x.txt", b"FIRST")
            archive.writestr("x.txt", b"LAST")

    async def chunks():
        yield archive_path.read_bytes()

    out = tmp_path / "out"
    with pytest.warns(DeprecationWarning, match="in_memory=True"):
        written = asyncio.run(unzipper.unzip_stream(chunks(), path=out, in_memory=True))

    assert [path.name for path in written] == ["x.txt"]
    assert (out / "x.txt").read_bytes() == b"LAST"


def test_unzip_stream_in_memory_rejects_traversal(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "evil.zip"
    info = zipfile.ZipInfo("../escape.txt")
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(info, b"pwned")

    async def chunks():
        yield archive_path.read_bytes()

    with pytest.raises(BadZipFile):
        asyncio.run(
            unzipper.unzip_stream(chunks(), path=tmp_path / "out", in_memory=True)
        )
    assert not (tmp_path / "escape.txt").exists()


# --------------------------------------------------------------------------
# Encrypted entries
# --------------------------------------------------------------------------


def test_ensure_supported_rejects_encrypted_flag():
    info = zipfile.ZipInfo("secret.txt")
    info.flag_bits |= 0x1
    with pytest.raises(NotImplementedError):
        unzipper._ensure_supported(info)
    # A normal entry passes through untouched.
    unzipper._ensure_supported(zipfile.ZipInfo("plain.txt"))


def test_unzip_rejects_encrypted_entry(tmp_path, monkeypatch):
    # stdlib zipfile recomputes flag_bits on write, so build a normal
    # archive and tamper the in-memory infolist to look encrypted.
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "enc.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("secret.txt", b"classified")

    with zipfile.ZipFile(archive_path) as archive:
        infos = archive.infolist()
    infos[0].flag_bits |= 0x1
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: infos)

    with pytest.raises(NotImplementedError):
        asyncio.run(unzipper.unzip(str(archive_path), path=tmp_path / "out"))


# --------------------------------------------------------------------------
# Bounded decompression + declared-size guard
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("backend", "window_bits"),
    [(name, -15) for name in BACKENDS] + [("zlib", 31), ("zlib", 15)],
)
def test_bounded_decompression_large_entry(tmp_path, monkeypatch, backend, window_bits):
    _configure_async_reader(monkeypatch)
    payload = (b"abcdefghij" * 1024) * 256  # ~2.5 MB, compressible
    monkeypatch.setattr(
        zipfile, "_get_compressor", lambda *_: zlib.compressobj(wbits=window_bits)
    )
    archive_path = tmp_path / "big.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("big.bin", payload)

    target = tmp_path / "out"
    # Tiny buffer forces many read blocks and unconsumed_tail draining.
    asyncio.run(
        unzipper.unzip(
            str(archive_path),
            path=target,
            buffer_size=4096,
            backend=backend,
        )
    )
    assert (target / "big.bin").read_bytes() == payload


def test_write_compressed_entry_enforces_declared_size():
    payload = b"A" * 5000
    compressor = zlib.compressobj(9, zlib.DEFLATED, -15)
    compressed = compressor.compress(payload) + compressor.flush()

    stream = _AsyncChunkStream([compressed])
    out = _AsyncRecorder()
    with pytest.raises(BadZipFile):
        asyncio.run(
            unzipper._write_compressed_entry(
                stream,
                out,
                remaining=len(compressed),
                read_block=64,
                file_name="bomb",
                error_types=(zlib.error,),
                factory=zlib.decompressobj,
                expected_size=100,  # actual inflates to 5000
            )
        )


@pytest.mark.parametrize("window_bits", [-15, 31, 15])
def test_first_decode_is_reused_and_respects_the_write_size(window_bits):
    payload = b"A" * 5000
    compressor = zlib.compressobj(9, zlib.DEFLATED, window_bits)
    compressed = compressor.compress(payload) + compressor.flush()

    decoders = []
    writes = []

    def factory(bits):
        decoders.append(bits)
        return zlib.decompressobj(bits)

    class Recorder:
        """Record each offered output block before the next decode."""

        async def write(self, data):
            writes.append(data)

    stream = _AsyncChunkStream([compressed])
    asyncio.run(
        unzipper._write_compressed_entry(
            stream,
            Recorder(),
            remaining=len(compressed),
            read_block=64,
            file_name="ok",
            error_types=(zlib.error,),
            factory=factory,
            expected_crc=zlib.crc32(payload),
            expected_size=len(payload),
        )
    )
    assert decoders.count(window_bits) == 1
    assert max(map(len, writes)) <= 64
    assert b"".join(writes) == payload


def test_probe_window_bits_bounds_its_output():
    # 16 MB of zeros deflates to a few KB; the probe must not inflate it all.
    compressor = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
    data = compressor.compress(b"\0" * (16 << 20)) + compressor.flush()

    tracemalloc.start()
    try:
        bits = unzipper._probe_window_bits(data, (zlib.error,), zlib.decompressobj)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()

    assert bits == -zlib.MAX_WBITS
    assert peak < 4 << 20


@pytest.mark.async_engine_only
def test_unzip_runs_at_most_max_workers_tasks(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "many.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        for idx in range(50):
            archive.writestr(f"f{idx}.txt", b"x")
    seen = []

    async def fake_extract(*_args):
        seen.append(len(asyncio.all_tasks()))
        await asyncio.sleep(0)
        return tmp_path

    monkeypatch.setattr(unzipper, "_extract_entry", fake_extract)
    asyncio.run(unzipper.unzip(str(archive_path), path=tmp_path / "out", max_workers=3))

    assert len(seen) == 50
    assert max(seen) <= 3 + 1  # the workers plus the caller


# --------------------------------------------------------------------------
# Return value
# --------------------------------------------------------------------------


def test_unzip_returns_extracted_paths(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "data.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a.txt", b"alpha")
        archive.writestr("nested/b.txt", b"beta")

    target = tmp_path / "out"
    written = asyncio.run(unzipper.unzip(str(archive_path), path=target))

    assert {Path(p).name for p in written} >= {"a.txt", "b.txt"}
    for item in written:
        assert Path(item).exists()


def test_unzip_returns_empty_list_when_nothing_matches(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "data.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a.txt", b"alpha")

    result = asyncio.run(
        unzipper.unzip(
            str(archive_path),
            path=tmp_path / "out",
            files=["does-not-exist"],
        )
    )
    assert result == []


# --------------------------------------------------------------------------
# Integrity validation (size, CRC, eof) and the lying-compress_size DoS
# --------------------------------------------------------------------------


def test_unzip_terminates_on_oversized_compress_size(tmp_path, monkeypatch):
    # A crafted central directory that declares more compressed bytes than the
    # real deflate stream used to spin _drain forever once the output was
    # capped per block (small buffer) and a surplus chunk was fed in. The fix
    # stops at the deflate end-of-stream marker, so extraction must terminate
    # and still produce the correct bytes. A small buffer_size plus a second
    # entry (providing real trailing bytes) reproduces the original hang.
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "lie.zip"
    payload = b"A" * 2_000_000
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("victim.bin", payload)
        archive.writestr("filler.bin", b"B" * 500_000)

    infos = _infolist(archive_path)
    victim = [i for i in infos if i.filename == "victim.bin"]
    victim[0].compress_size += 200_000  # lie: declare a large surplus
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: victim)

    target = tmp_path / "out"
    _run_with_timeout(
        lambda: unzipper.unzip(str(archive_path), path=target, buffer_size=64),
        timeout=15,
    )
    assert (target / "victim.bin").read_bytes() == payload


def test_write_compressed_entry_accepts_sync_flush_stream():
    # A deflate stream terminated with Z_SYNC_FLUSH (no final block) decodes
    # fully but never sets decomp.eof. stdlib accepts it when size and CRC
    # agree, so we must too instead of crying "truncated".
    payload = b"sync-flush payload " * 200
    compressor = zlib.compressobj(6, zlib.DEFLATED, -zlib.MAX_WBITS)
    data = compressor.compress(payload) + compressor.flush(zlib.Z_SYNC_FLUSH)
    stream = _AsyncChunkStream([data])
    out = _AsyncRecorder()
    asyncio.run(
        unzipper._write_compressed_entry(
            stream,
            out,
            remaining=len(data),
            read_block=64,  # force per-block capping so eof never trips early
            file_name="sf",
            error_types=(zlib.error,),
            factory=zlib.decompressobj,
            expected_size=len(payload),
            expected_crc=zlib.crc32(payload),
        )
    )
    assert bytes(out.data) == payload


def test_failed_crc_leaves_no_file_at_destination(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "crc.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a.txt", b"the original content")

    infos = _infolist(archive_path)
    infos[0].CRC ^= 0xFFFFFFFF
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: infos)

    target = tmp_path / "out"
    with pytest.raises(BadZipFile):
        asyncio.run(unzipper.unzip(str(archive_path), path=target))

    # No corrupt file and no leftover .part temp at the destination.
    assert not (target / "a.txt").exists()
    assert list(target.glob("*.part")) == []
    assert list(target.glob("a.txt*")) == []


def test_unzip_rejects_zero_declared_size_inflation(tmp_path, monkeypatch):
    # A deflated entry that declares file_size=0 but inflates to real bytes
    # must be rejected (the `or None` hole used to disable the guard).
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "amp.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("big.bin", b"x" * 100_000)

    infos = _infolist(archive_path)
    infos[0].file_size = 0  # lie: claim empty
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: infos)

    with pytest.raises(BadZipFile):
        _run_with_timeout(
            lambda: unzipper.unzip(str(archive_path), path=tmp_path / "out")
        )


def test_unzip_rejects_undersized_declared_size(tmp_path, monkeypatch):
    # Over-declared size (real output shorter than declared) is caught by the
    # final exact-size check.
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "under.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("f.bin", b"y" * 1000)

    infos = _infolist(archive_path)
    infos[0].file_size += 500  # claim more than the stream really yields
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: infos)

    with pytest.raises(BadZipFile):
        asyncio.run(unzipper.unzip(str(archive_path), path=tmp_path / "out"))


def test_unzip_rejects_deflated_crc_mismatch(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "crc.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("a.txt", b"the original content")

    infos = _infolist(archive_path)
    infos[0].CRC ^= 0xFFFFFFFF  # corrupt the declared CRC
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: infos)

    with pytest.raises(BadZipFile):
        asyncio.run(unzipper.unzip(str(archive_path), path=tmp_path / "out"))


def test_unzip_rejects_stored_size_mismatch(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "stored.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("a.txt", b"hello stored world")

    infos = _infolist(archive_path)
    infos[0].file_size += 100  # disagree with compress_size
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: infos)

    with pytest.raises(BadZipFile):
        asyncio.run(unzipper.unzip(str(archive_path), path=tmp_path / "out"))


def test_unzip_rejects_stored_crc_mismatch(tmp_path, monkeypatch):
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "stored_crc.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_STORED) as archive:
        archive.writestr("a.txt", b"stored payload")

    infos = _infolist(archive_path)
    infos[0].CRC ^= 0xFFFFFFFF
    monkeypatch.setattr(unzipper, "_read_infolist", lambda _zf: infos)

    with pytest.raises(BadZipFile):
        asyncio.run(unzipper.unzip(str(archive_path), path=tmp_path / "out"))


@pytest.mark.parametrize(
    ("module", "method"),
    [("bz2", zipfile.ZIP_BZIP2), ("lzma", zipfile.ZIP_LZMA)],
)
def test_unzip_rejects_unsupported_compression(tmp_path, monkeypatch, module, method):
    # Only stored/deflate are supported; other methods must raise a clear
    # NotImplementedError on the default path (not an opaque zlib error), and
    # the in-memory path must reject them too rather than silently decode.
    pytest.importorskip(module)
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "other.zip"
    with zipfile.ZipFile(archive_path, "w", method) as archive:
        archive.writestr("a.bin", b"payload" * 100)

    with pytest.raises(NotImplementedError):
        asyncio.run(unzipper.unzip(str(archive_path), path=tmp_path / "out"))

    async def chunks():
        yield archive_path.read_bytes()

    with pytest.raises(NotImplementedError):
        asyncio.run(
            unzipper.unzip_stream(chunks(), path=tmp_path / "mem", in_memory=True)
        )


def test_unzip_accepts_honest_empty_deflated_entry(tmp_path, monkeypatch):
    # Honest empty entries must still extract: compress_size > 0 so they take
    # the guarded path with expected_size == 0.
    _configure_async_reader(monkeypatch)
    archive_path = tmp_path / "empty.zip"
    with zipfile.ZipFile(archive_path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("empty.txt", b"")

    target = tmp_path / "out"
    asyncio.run(unzipper.unzip(str(archive_path), path=target))
    assert (target / "empty.txt").read_bytes() == b""
