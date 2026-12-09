"""Parsing and integrity logic for one ZIP entry, free of any file I/O.

The ``*_steps`` generators yield an int to ask for that many bytes of the
archive (the bytes are sent back in) or a bytes object to be written to the
output file. :func:`_run_steps` drives them with blocking files (worker
threads); :func:`_run_steps_async` drives them with async files.
"""

import asyncio
import logging
from zipfile import BadZipFile
from zlib import MAX_WBITS, crc32 as _crc32, error as ZLIB_error

# Debug output stays on the logger the package has always used.
logger = logging.getLogger("async_unzip.unzipper")

DEFAULT_READ_BUFFER_SIZE = 64 * 1024
LOCAL_FILE_HEADER_SIZE = 30
LOCAL_FILE_HEADER_SIGNATURE = b"PK\x03\x04"


def _run_steps(steps, src, out):
    """Drive an extraction generator with blocking file objects."""
    data = None
    try:
        while True:
            request = steps.send(data)
            if isinstance(request, int):
                data = src.read(request)
            else:
                out.write(request)
                data = None
    except StopIteration:
        pass


async def _run_steps_async(steps, src, out):
    """Same as :func:`_run_steps`, for async file objects."""
    data = None
    try:
        while True:
            request = steps.send(data)
            if isinstance(request, int):
                data = await src.read(request)
            else:
                await out.write(request)
                data = None
    except StopIteration:
        pass


def _header_steps(file_name, debug=None):
    """Read the local header and skip filename/extra blocks."""
    header = yield LOCAL_FILE_HEADER_SIZE
    if (
        len(header) != LOCAL_FILE_HEADER_SIZE
        or header[:4] != LOCAL_FILE_HEADER_SIGNATURE
    ):
        raise BadZipFile(f"Invalid local header for {file_name}")

    name_length = int.from_bytes(header[26:28], "little")
    extra_length = int.from_bytes(header[28:30], "little")
    if debug:
        logger.debug("Done FILEPATH seek: %s - %s", LOCAL_FILE_HEADER_SIZE, header)
    if name_length:
        filename_bytes = yield name_length
        if debug:
            logger.debug("Done FILENAME seek: %s - %s", name_length, filename_bytes)
    if extra_length:
        extra_bytes = yield extra_length
        if debug:
            logger.debug("Done EXTRA seek: %s %s", extra_length, extra_bytes)


def _check_cancelled(stop):
    if stop and stop.is_set():
        raise asyncio.CancelledError


def _stored_steps(remaining, read_block, file_name, expected_crc=None, stop=None):
    """Stream an uncompressed entry out to disk, verifying its CRC-32."""
    running_crc = 0
    while remaining > 0:
        _check_cancelled(stop)
        buf = yield read_block if remaining > read_block else remaining
        if not buf:
            raise BadZipFile(f"Incomplete stored entry for {file_name}")
        yield buf
        running_crc = _crc32(buf, running_crc)
        remaining -= len(buf)
    if expected_crc is not None and running_crc != expected_crc:
        raise BadZipFile(f"Bad CRC-32 for file {file_name!r}")


def _start_decoder(buf, error_types, factory, debug):
    """Keep the first successful decoder and its bounded output."""
    for window_bits in (-MAX_WBITS, MAX_WBITS | 16, MAX_WBITS):
        try:
            # Bound the output: a wrong guess fails on the stream header, and
            # an unbounded probe would inflate the whole first block at once.
            decoder = factory(window_bits)
            chunk = decoder.decompress(buf, DEFAULT_READ_BUFFER_SIZE)
            if debug:
                logger.debug("Try WindowBits: %s", window_bits)
            return window_bits, decoder, chunk
        except error_types:
            if debug:
                logger.debug("Failed WindowBits: %s", window_bits)
            continue
    raise ZLIB_error("Unable to detect compression window size")


def _probe_window_bits(buf, error_types, factory, debug=None):
    """Auto-detect window bits for compressed payloads."""
    return _start_decoder(buf, error_types, factory, debug)[0]


# pylint: disable=too-many-arguments
# pylint: disable=too-many-positional-arguments
def _deflate_steps(
    remaining,
    read_block,
    file_name,
    error_types,
    factory,
    expected_size=None,
    expected_crc=None,
    debug=None,
    stop=None,
):
    """Decompress a deflated entry while streaming to disk.

    Output is flushed in ``read_block`` slices to cap peak memory (the
    ``zlib``/``zlib-ng`` backends honour the per-call bound; ``python-isal``
    caps each returned chunk but releases buffered output via ``flush()``).

    Integrity is validated like the stdlib reader: decompression stops as soon
    as the deflate end-of-stream marker is reached (so a declared
    ``compress_size`` larger than the real stream cannot spin forever), the
    stream must actually reach that marker, the decompressed length must equal
    the declared ``expected_size``, and the running CRC-32 must match
    ``expected_crc``. These catch corrupt, truncated, or size-/CRC-spoofed
    entries; they are a consistency check, not a substitute for explicit
    resource limits.
    """
    if remaining == 0:
        # No compressed payload: only consistent with an empty entry.
        if expected_size:
            raise BadZipFile(f"Truncated compressed entry for {file_name}")
        yield b""
        if expected_crc:
            raise BadZipFile(f"Bad CRC-32 for file {file_name!r}")
        return

    buf = yield min(read_block, remaining)
    if not buf:
        raise BadZipFile(f"Incomplete compressed entry for {file_name}")
    remaining -= len(buf)

    _check_cancelled(stop)
    _, decomp, first = _start_decoder(buf, error_types, factory, debug)
    if debug:
        logger.debug("Incoming Length: %s", len(buf))

    produced = 0
    running_crc = 0

    def _checked(chunk):
        nonlocal produced, running_crc
        produced += len(chunk)
        if expected_size is not None and produced > expected_size:
            raise BadZipFile(f"Decompressed size exceeds declared size for {file_name}")
        running_crc = _crc32(chunk, running_crc)
        return chunk

    # The probe always uses the same bound to choose the wrapper. Keep a
    # caller's smaller write size even when that first decode produced more.
    for offset in range(0, len(first), read_block):
        _check_cancelled(stop)
        yield _checked(first[offset : offset + read_block])
    buf = decomp.unconsumed_tail
    while True:
        while buf and not decomp.eof:
            _check_cancelled(stop)
            chunk = decomp.decompress(buf, read_block)
            if chunk:
                yield _checked(chunk)
            buf = decomp.unconsumed_tail
        if decomp.eof or remaining <= 0:
            break
        _check_cancelled(stop)
        buf = yield min(read_block, remaining)
        if not buf:
            raise BadZipFile(f"Incomplete compressed entry for {file_name}")
        remaining -= len(buf)
        if debug:
            logger.debug("Length: %s", len(buf))

    tail = decomp.flush()
    if tail:
        yield _checked(tail)

    # Size and CRC are the authoritative integrity gates.
    if expected_size is not None and produced != expected_size:
        raise BadZipFile(f"Decompressed size mismatch for {file_name}")
    if expected_crc is not None and running_crc != expected_crc:
        raise BadZipFile(f"Bad CRC-32 for file {file_name!r}")
    # A missing deflate end-of-stream marker only signals truncation when the
    # size/CRC evidence cannot vouch for the output. Streams flushed with
    # Z_SYNC_FLUSH decode fully yet never set eof; stdlib accepts them as long
    # as the declared size and CRC check out, so we do too.
    if not decomp.eof and (expected_size is None or expected_crc is None):
        raise BadZipFile(f"Truncated compressed entry for {file_name}")


async def _read_local_header(src, file_name, debug=None):
    await _run_steps_async(_header_steps(file_name, debug), src, None)


async def _write_stored_entry(
    src, out, remaining, read_block, file_name, expected_crc=None, stop=None
):
    steps = _stored_steps(remaining, read_block, file_name, expected_crc, stop)
    await _run_steps_async(steps, src, out)


async def _write_compressed_entry(
    src,
    out,
    remaining,
    read_block,
    file_name,
    error_types,
    factory,
    expected_size=None,
    expected_crc=None,
    debug=None,
    stop=None,
):
    steps = _deflate_steps(
        remaining,
        read_block,
        file_name,
        error_types,
        factory,
        expected_size,
        expected_crc,
        debug,
        stop,
    )
    await _run_steps_async(steps, src, out)
