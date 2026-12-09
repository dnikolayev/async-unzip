"""Async ZIP extraction helpers with minimal memory usage."""

import asyncio
import atexit
import importlib
import io
import logging
import os
import re
import secrets
import tempfile
import threading
import warnings
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import AsyncIterable, Iterable, List, Optional, Set
from zipfile import (
    ZIP_DEFLATED,
    ZIP_STORED,
    BadZipFile,
    ZipFile,
    is_zipfile,
)
from zlib import decompressobj as _zlib_decompressobj, error as ZLIB_error

from ._steps import (  # noqa: F401 - re-exported for tests and old imports
    DEFAULT_READ_BUFFER_SIZE,
    LOCAL_FILE_HEADER_SIGNATURE,
    LOCAL_FILE_HEADER_SIZE,
    _deflate_steps,
    _header_steps,
    _probe_window_bits,
    _read_local_header,
    _run_steps,
    _stored_steps,
    _write_compressed_entry,
    _write_stored_entry,
)

logger = logging.getLogger(__name__)

try:  # pragma: no cover - optional dependency
    import uvloop
except ImportError:  # pragma: no cover
    uvloop = None  # type: ignore[assignment]

# Env var to opt out of the automatic uvloop policy (any non-empty value).
NO_UVLOOP_ENV = "ASYNC_UNZIP_NO_UVLOOP"


def _maybe_enable_uvloop():
    """Install uvloop's event-loop policy unless opted out or already set.

    Auto-enabling stays the default, but only when the host application has
    not already installed an event-loop policy and has not set
    ``ASYNC_UNZIP_NO_UVLOOP``. This avoids hijacking the process-wide policy
    out from under a caller that imports this library.
    """
    if uvloop is None:
        return
    if os.environ.get(NO_UVLOOP_ENV):
        return
    # Read the private sentinel rather than asyncio.get_event_loop_policy():
    # that getter instantiates the default policy as a side effect and is
    # deprecated on 3.12+. A missing attribute just means "go ahead".
    if getattr(asyncio.events, "_event_loop_policy", None) is not None:
        return
    try:
        with warnings.catch_warnings():
            # set_event_loop_policy is deprecated on 3.12+; still supported.
            warnings.simplefilter("ignore", DeprecationWarning)
            asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())
    except (RuntimeError, ValueError):  # pragma: no cover - safety net
        pass


_maybe_enable_uvloop()


def _select_buffer_size(entry_size: int, user_buffer, native_deflate=False) -> int:
    if user_buffer:
        size = int(user_buffer)
        return size if size > 0 else DEFAULT_READ_BUFFER_SIZE
    if entry_size < 1_000_000:
        return 32 * 1024
    if native_deflate:
        return 1024 * 1024
    if entry_size > 100_000_000:
        return 256 * 1024
    return DEFAULT_READ_BUFFER_SIZE


# Bit 0 of the general purpose flag marks an entry as encrypted.
_ENCRYPTED_FLAG = 0x1
# Compression methods this extractor can decode (stored copy + deflate).
_SUPPORTED_COMPRESSION = frozenset({ZIP_STORED, ZIP_DEFLATED})


class LimitExceeded(Exception):
    """Raised when an archive exceeds a configured extraction limit.

    This is a policy refusal, not archive corruption (which raises
    :class:`zipfile.BadZipFile`), so callers can tell the two apart.
    """

    def __init__(self, limit, configured, observed, entry=None) -> None:
        self.limit = limit
        self.configured = configured
        self.observed = observed
        self.entry = entry
        message = f"{limit} exceeded: {observed} > {configured}"
        if entry is not None:
            message += f" (entry {entry!r})"
        super().__init__(message)


def _enforce_limits(
    entries,
    max_entries=None,
    max_entry_size=None,
    max_total_uncompressed_size=None,
) -> None:
    """Reject an entry set that breaches the configured size/count limits.

    Enforced from the central directory before any extraction. Because each
    entry is integrity-checked to produce exactly its declared uncompressed
    size, these declared totals bound what actually lands on disk.
    """
    if max_entries is not None and len(entries) > max_entries:
        raise LimitExceeded("max_entries", max_entries, len(entries))

    total = 0
    for entry in entries:
        size = entry.file_size
        if max_entry_size is not None and size > max_entry_size:
            raise LimitExceeded("max_entry_size", max_entry_size, size, entry.filename)
        total += size
        if (
            max_total_uncompressed_size is not None
            and total > max_total_uncompressed_size
        ):
            raise LimitExceeded(
                "max_total_uncompressed_size",
                max_total_uncompressed_size,
                total,
            )


# Windows' extended-length path prefix, and its form for network shares.
_EXTENDED_PREFIX = "\\\\?\\"
_EXTENDED_UNC_PREFIX = "\\\\?\\UNC\\"


def _without_extended_prefix(path: str) -> str:
    if path.startswith(_EXTENDED_UNC_PREFIX):
        return "\\\\" + path[len(_EXTENDED_UNC_PREFIX) :]
    if path.startswith(_EXTENDED_PREFIX):
        return path[len(_EXTENDED_PREFIX) :]
    return path


def _safe_destination(root: Path, file_name: str, is_dir: bool = False) -> Path:
    """Resolve *file_name* under *root*, rejecting path traversal.

    Guards against "Zip Slip": entries whose names contain ``..`` segments
    or absolute paths that would otherwise let a malicious archive write
    outside the extraction directory. *root* must already be resolved (the
    callers do it once per archive, not once per entry).
    """
    candidate = (root / file_name).resolve()
    # On Windows resolve() leaves the \\?\ prefix on when the path changes on
    # disk while it looks, as when another worker creates a parent directory.
    # It is the same path, but would not compare as being under *root*.
    resolved = str(candidate)
    if resolved.startswith(_EXTENDED_PREFIX) and not str(root).startswith(
        _EXTENDED_PREFIX
    ):
        candidate = Path(_without_extended_prefix(resolved))
    # Only a directory entry may name the extraction directory itself.
    if root not in candidate.parents and not (is_dir and candidate == root):
        raise BadZipFile(
            f"Unsafe entry name escapes extraction directory: {file_name!r}"
        )
    return candidate


def _ensure_supported(in_file):
    """Reject archive entries we cannot extract correctly."""
    if in_file.flag_bits & _ENCRYPTED_FLAG:
        raise NotImplementedError(
            f"Encrypted entries are not supported: {in_file.filename!r}"
        )
    if in_file.compress_type not in _SUPPORTED_COMPRESSION:
        raise NotImplementedError(
            f"Unsupported compression method {in_file.compress_type} "
            f"for {in_file.filename!r} (only stored and deflate are supported)"
        )


def _read_infolist(zip_file):
    """Validate the archive and read its central directory.

    Runs synchronously; callers offload it to a worker thread so the event
    loop is not blocked while the central directory is parsed.
    """
    if not is_zipfile(zip_file):
        raise BadZipFile
    with ZipFile(zip_file) as archive:
        return list(archive.infolist())


try:  # pragma: no cover - optional dependency
    from isal import isal_zlib as _isal_zlib
    from isal.isal_zlib import IsalError as _IsalError
except ImportError:  # pragma: no cover
    _isal_zlib = None  # type: ignore[assignment]
    _IsalError = None  # type: ignore[assignment,misc]

try:  # pragma: no cover - optional dependency
    from zlib_ng import zlib_ng as _zlibng_module
except ImportError:  # pragma: no cover
    _zlibng_module = None  # type: ignore[assignment]
    _ZLIBNG_ERROR = None
else:  # pragma: no cover
    _ZLIBNG_ERROR = getattr(_zlibng_module, "error", None)

# The native engine, built from rust/. The wheels for common platforms have
# it; the pure-Python wheel and a source install without Rust do not.
try:  # pragma: no cover - optional extension
    _rs = importlib.import_module("async_unzip._rs")
except ImportError:  # pragma: no cover
    _rs = None  # type: ignore[assignment]  # pylint: disable=invalid-name

_AVAILABLE_BACKENDS = {
    "zlib": {
        "factory": _zlib_decompressobj,
        "errors": (ZLIB_error,),
    },
}


def _register_zlibng_backend():
    if _zlibng_module is None:
        return
    decompress = getattr(_zlibng_module, "decompressobj", None)
    if not decompress:
        return
    errors = (ZLIB_error,)
    if _ZLIBNG_ERROR is not None:
        errors += (_ZLIBNG_ERROR,)
    _AVAILABLE_BACKENDS["zlib-ng"] = {
        "factory": decompress,
        "errors": errors,
    }


def _register_isal_backend():
    if _isal_zlib is None:
        return
    decompress = getattr(_isal_zlib, "decompressobj", None)
    if not decompress:
        return
    errors = (ZLIB_error,)
    if _IsalError is not None:
        errors += (_IsalError,)
    _AVAILABLE_BACKENDS["python-isal"] = {
        "factory": decompress,
        "errors": errors,
    }


_register_zlibng_backend()
_register_isal_backend()

DEFAULT_BACKEND = "zlib"
# Module-level record of the default backend. Kept for backwards
# compatibility; not mutated per call (that raced across concurrent calls).
DECOMPRESS_BACKEND = DEFAULT_BACKEND
AVAILABLE_BACKENDS = tuple(_AVAILABLE_BACKENDS.keys())

try:
    from aiofile import (  # type: ignore[import-untyped]  # noqa: E501
        async_open as _AIOFILE_OPEN,
    )
except ModuleNotFoundError:  # pragma: no cover - platform specific
    _AIOFILE_OPEN = None  # type: ignore[assignment]

try:
    from aiofiles import (  # type: ignore[import-untyped]  # noqa: E501
        open as _AIOFILES_OPEN,
    )
except (ModuleNotFoundError, ImportError):  # pragma: no cover
    _AIOFILES_OPEN = None  # type: ignore[assignment]

MISSED_MODULES = int(_AIOFILE_OPEN is None) + int(_AIOFILES_OPEN is None)

if _AIOFILES_OPEN is not None:
    ASYNC_READER = "aiofiles"
    ASYNC_OPEN = _AIOFILES_OPEN
elif _AIOFILE_OPEN is not None:
    ASYNC_READER = "aiofile"
    ASYNC_OPEN = _AIOFILE_OPEN
else:
    ASYNC_READER = "aiofile"
    ASYNC_OPEN = None
    logger.warning(  # pragma: no cover - mirrors legacy behaviour
        "Neither aiofile nor aiofiles is installed; async I/O is unavailable. "
        "Install one with `pip install aiofile` or `pip install aiofiles`."
    )

# Backwards compatibility for external imports.
async_open = ASYNC_OPEN
async_reader = ASYNC_READER  # pylint: disable=invalid-name
missed_modules = MISSED_MODULES
LAST_USED_BACKEND = DEFAULT_BACKEND


# "async": async file I/O, inflate on the event loop. "threads": each entry is
# extracted whole on a worker thread, with plain files. "rust": the same
# threads, with the entry's data handled by the compiled extension.
# None lets each call choose, see _resolve_engine.
DEFAULT_ENGINE: Optional[str] = None
AVAILABLE_ENGINES = ("async", "threads") + (("rust",) if _rs else ())
# Env var naming the engine of calls that pass none, with no code change.
ENGINE_ENV = "ASYNC_UNZIP_ENGINE"


def _resolve_engine(name):
    # A call that names no engine uses the extension where it is built,
    # whatever backend the call names.
    automatic = "rust" if _rs is not None else "async"
    engine = (name or DEFAULT_ENGINE or os.environ.get(ENGINE_ENV) or automatic).lower()
    if engine == "rust" and _rs is None:
        raise RuntimeError(
            'engine="rust" is not available: this install of async-unzip '
            "has no compiled extension"
        )
    if engine not in AVAILABLE_ENGINES:
        raise ValueError(
            f"Unknown engine '{engine}'. Available: {', '.join(AVAILABLE_ENGINES)}"
        )
    return engine


def _resolve_backend(name):
    backend_name = (name or DEFAULT_BACKEND).lower()
    if backend_name not in _AVAILABLE_BACKENDS:
        raise ValueError(
            f"Unknown backend '{backend_name}'. "
            f"Available: {', '.join(AVAILABLE_BACKENDS)}"
        )
    factory = _AVAILABLE_BACKENDS[backend_name]["factory"]
    errors = _AVAILABLE_BACKENDS[backend_name]["errors"]
    return backend_name, factory, errors


def _compile_patterns(regex_files: Optional[Iterable[str]]):
    """Compile optional regex filters."""
    if not regex_files:
        return None
    if isinstance(regex_files, (str, re.Pattern)):
        regex_files = [regex_files]
    return [re.compile(pattern) for pattern in regex_files]


def _whitelist(files):
    """Return the wanted names as a set; a lone string is one name."""
    if not files:
        return None
    return {files} if isinstance(files, str) else set(files)


def _last_of_each_destination(root: Path, entries):
    """Drop every entry that a later entry overwrites.

    A ZIP may name one file several times (a repeated name, or another
    spelling of it such as ``./x``); the last entry wins, as in the stdlib.
    The kept entries stay in archive order. An unsafe name raises here, so
    such an archive is refused before anything is written.
    """
    last = {}
    for idx, info in enumerate(entries):
        is_dir = info.is_dir()
        last[_safe_destination(root, info.filename, is_dir), is_dir] = idx
    keep = set(last.values())
    return [info for idx, info in enumerate(entries) if idx in keep]


def _should_extract(file_name, whitelist, regex_patterns) -> bool:
    """Return True when the entry should be extracted."""
    matches_whitelist = not whitelist or file_name in whitelist
    matches_regex = not regex_patterns or any(
        pattern.search(file_name) for pattern in regex_patterns
    )
    return matches_whitelist and matches_regex


def _resolve_debug(debug, legacy):
    """Resolve the debug flag, honoring the deprecated ``__debug`` alias."""
    if legacy is not None:
        warnings.warn(
            "The '__debug' parameter is deprecated; use 'debug' instead.",
            DeprecationWarning,
            stacklevel=3,
        )
        if debug is None:
            return legacy
    return debug


def _plan_entry(in_file, root, created_dirs, debug):
    """Check one entry and prepare its directory, before any data is read.

    Returns the destination and the temporary path to extract into. The
    latter is None for a directory entry, which is created here.
    """
    file_name = in_file.filename
    destination = _safe_destination(root, file_name, in_file.is_dir())
    if debug:
        logger.debug("%s", in_file)
        logger.debug("%s", destination)

    if in_file.is_dir():
        destination.mkdir(parents=True, exist_ok=True)
        return destination, None

    _ensure_supported(in_file)

    # A stored entry is copied verbatim, so its declared sizes must agree;
    # a mismatch means a corrupt central directory. Checked before any file
    # is created so a bad entry leaves nothing behind.
    if (
        in_file.compress_type == ZIP_STORED
        and in_file.file_size != in_file.compress_size
    ):
        raise BadZipFile(f"Stored entry size mismatch for {file_name}")

    parent = destination.parent
    parent_key = str(parent)
    if parent_key not in created_dirs:
        parent.mkdir(parents=True, exist_ok=True)
        created_dirs.add(parent_key)

    # Not mkstemp: that forces mode 0600 and lengthens the entry's own name.
    return destination, parent / f"{secrets.token_hex(8)}.part"


@contextmanager
def _moved_into_place(tmp_path, destination, error_types):
    """Extract atomically: the body streams into *tmp_path*, in the same
    directory, and it is moved into place only after every integrity check
    passes, so a failed CRC/size check never leaves a corrupt file behind.
    """
    try:
        yield
        os.replace(tmp_path, destination)
    except BaseException as exc:
        tmp_path.unlink(missing_ok=True)
        if isinstance(exc, error_types) and not isinstance(exc, ZLIB_error):
            # zlib-ng and isal have their own error class; report corrupt data
            # as zlib.error whatever the backend, as the stdlib does.
            raise ZLIB_error(str(exc)) from exc
        raise


async def _extract_entry(  # pylint: disable=too-many-arguments
    zip_path,
    in_file,
    root,
    user_buffer,
    created_dirs,
    error_types,
    factory,
    debug,
    stop=None,
):
    """Extract one entry; *stop* is an Event that aborts it at the next block."""
    file_name = in_file.filename
    destination, tmp_path = _plan_entry(in_file, root, created_dirs, debug)
    if tmp_path is None:
        return destination

    with _moved_into_place(tmp_path, destination, error_types):
        async with async_open(zip_path, mode="rb") as src:
            if async_reader == "aiofile":
                src.seek(in_file.header_offset)
            else:
                await src.seek(in_file.header_offset)
            if debug:
                logger.debug("Done HEADER_OFFSET seek: %s", in_file.header_offset)

            await _read_local_header(src, file_name, debug=debug)

            async with async_open(str(tmp_path), "wb+") as out:
                remaining = in_file.compress_size
                read_block = _select_buffer_size(in_file.file_size, user_buffer)
                if in_file.compress_type == ZIP_STORED:
                    await _write_stored_entry(
                        src,
                        out,
                        remaining,
                        read_block,
                        file_name,
                        expected_crc=in_file.CRC,
                        stop=stop,
                    )
                else:
                    await _write_compressed_entry(
                        src,
                        out,
                        remaining,
                        read_block,
                        file_name,
                        error_types=error_types,
                        factory=factory,
                        expected_size=in_file.file_size,
                        expected_crc=in_file.CRC,
                        debug=debug,
                        stop=stop,
                    )
    return destination


def _extract_entry_in_thread(  # pylint: disable=too-many-arguments
    zip_path,
    in_file,
    root,
    user_buffer,
    created_dirs,
    error_types,
    factory,
    debug,
    stop,
):
    """Blocking twin of :func:`_extract_entry`, for a worker thread.

    Without a *factory* the entry's data is handled by the rust extension.
    """
    file_name = in_file.filename
    destination, tmp_path = _plan_entry(in_file, root, created_dirs, debug)
    if tmp_path is None:
        return destination

    read_block = _select_buffer_size(
        in_file.file_size,
        user_buffer,
        factory is None and in_file.compress_type == ZIP_DEFLATED,
    )
    if factory is None:
        with _moved_into_place(tmp_path, destination, error_types):
            if not _rs.extract_entry(
                zip_path,
                file_name,
                in_file.header_offset,
                in_file.compress_size,
                in_file.file_size,
                in_file.CRC,
                in_file.compress_type,
                tmp_path,
                read_block,
                stop,
            ):
                raise asyncio.CancelledError  # stopped by the flag
        return destination

    if in_file.compress_type == ZIP_STORED:
        body = _stored_steps(
            in_file.compress_size, read_block, file_name, in_file.CRC, stop
        )
    else:
        body = _deflate_steps(
            in_file.compress_size,
            read_block,
            file_name,
            error_types,
            factory,
            in_file.file_size,
            in_file.CRC,
            debug,
            stop,
        )
    with _moved_into_place(tmp_path, destination, error_types):
        with open(zip_path, "rb") as src:
            src.seek(in_file.header_offset)
            _run_steps(_header_steps(file_name, debug), src, None)
            with open(tmp_path, "wb") as out:
                _run_steps(body, src, out)
    return destination


async def _extract_in_threads(extract, unique, results, worker_count, stop):
    """Run ``extract(entry, created_dirs, stop)`` for every entry on threads.

    The pool belongs to this call: exactly *worker_count* threads do the work,
    whatever the size of the application's default executor.
    """
    entries = iter(enumerate(unique))
    take = threading.Lock()
    created_dirs: Set[str] = set()

    def _worker():
        while not stop.is_set():
            with take:  # a shared iterator is not thread-safe without the GIL
                idx, entry = next(entries, (None, None))
            if entry is None:
                return
            try:
                results[idx] = extract(entry, created_dirs, stop)
            except asyncio.CancelledError:
                return  # stopped half way because another entry failed
            except BaseException:
                stop.set()
                raise

    loop = asyncio.get_running_loop()
    pool = ThreadPoolExecutor(worker_count, thread_name_prefix="async-unzip")
    try:
        await asyncio.gather(
            *(loop.run_in_executor(pool, _worker) for _ in range(worker_count))
        )
    finally:
        # A thread cannot be cancelled: the flag ends each one at its next
        # block. Wait for that off the loop, so nothing is still being written
        # once this call has returned or raised. A cancellation that arrives
        # during the wait is raised after it, not instead of it.
        stop.set()
        shutdown = asyncio.ensure_future(asyncio.to_thread(pool.shutdown))
        cancelled = None
        while not shutdown.done():
            try:
                await asyncio.shield(shutdown)
            except asyncio.CancelledError as exc:
                cancelled = exc
        if cancelled is not None:
            raise cancelled


async def unzip(  # pylint: disable=too-many-locals,too-many-arguments
    zip_file,
    path=None,
    files=None,
    regex_files=None,
    buffer_size=None,
    max_workers=4,
    backend=None,
    debug=None,
    *,
    __debug=None,
    max_entries=None,
    max_entry_size=None,
    max_total_uncompressed_size=None,
    engine=None,
) -> List[Path]:
    """Extract entries from a ZIP archive using async I/O.

    Returns the list of paths written to disk (files and directory entries).
    Set ``debug=True`` to emit verbose progress via ``logging`` (the
    ``async_unzip.unzipper`` logger at DEBUG level).

    Optional resource limits (keyword-only, ``None`` means unlimited) are
    checked against the central directory before extraction and raise
    :class:`LimitExceeded` on breach:

    - ``max_entries``: maximum number of selected members (files and dirs).
    - ``max_entry_size``: maximum uncompressed size of any single entry.
    - ``max_total_uncompressed_size``: maximum total uncompressed size.

    ``engine`` selects where the per-entry work runs (keyword-only). Left
    out, it is the ``ASYNC_UNZIP_ENGINE`` environment variable if that is
    set; otherwise ``"rust"`` where the compiled extension is installed,
    whatever ``backend`` says, and ``"async"`` where it is not:

    - ``"async"``: async file I/O through ``aiofiles``/``aiofile``;
      decompression runs on the event loop, one block at a time.
    - ``"threads"``: every entry is read, decompressed and written on one of
      ``max_workers`` worker threads, so several entries decompress at once
      and the event loop only waits. Needs neither ``aiofiles`` nor
      ``aiofile``.
    - ``"rust"``: as ``"threads"``, with each entry read, decompressed,
      checked and written by the compiled extension that the wheels for
      common platforms include. ``backend`` is checked but not used.

    .. deprecated::
        ``__debug`` is a deprecated alias for ``debug`` and will be removed in
        a future release.
    """
    debug = _resolve_debug(debug, __debug)
    file_whitelist = _whitelist(files)
    regex_patterns = _compile_patterns(regex_files)
    engine_name = _resolve_engine(engine)

    if engine_name == "async" and async_open is None:
        raise RuntimeError(
            "No async file backend available. Install aiofile or aiofiles, "
            'or pass engine="threads".'
        )

    _, decompress_factory, error_types = _resolve_backend(backend)

    files_info = await asyncio.to_thread(_read_infolist, zip_file)
    # absolute() first: on Windows, Python 3.9 resolve() leaves a relative path
    # relative until it exists, so the root would change once it is created.
    root = Path(path or "").absolute().resolve()

    selected_entries = [
        info
        for info in files_info
        if _should_extract(info.filename, file_whitelist, regex_patterns)
    ]

    if not selected_entries:
        return []

    _enforce_limits(
        selected_entries,
        max_entries=max_entries,
        max_entry_size=max_entry_size,
        max_total_uncompressed_size=max_total_uncompressed_size,
    )

    # In a thread: it resolves every path, which is blocking filesystem work.
    unique = await asyncio.to_thread(_last_of_each_destination, root, selected_entries)
    results = [root] * len(unique)  # one slot per entry, in archive order
    worker_count = min(max(1, int(max_workers) if max_workers else 1), len(unique))

    if engine_name != "async":
        if engine_name == "rust":
            decompress_factory, error_types = None, ()

        def _extract(entry, created_dirs, stop):
            return _extract_entry_in_thread(
                zip_file,
                entry,
                root,
                buffer_size,
                created_dirs,
                error_types,
                decompress_factory,
                debug,
                stop,
            )

        stop = _rs.StopFlag() if engine_name == "rust" else threading.Event()
        await _extract_in_threads(_extract, unique, results, worker_count, stop)
        return results

    entries = iter(enumerate(unique))
    created_dirs: Set[str] = set()
    stop = asyncio.Event()

    async def _worker():
        # Workers share one iterator, so only max_workers tasks ever exist.
        for idx, entry in entries:
            results[idx] = await _extract_entry(
                zip_file,
                entry,
                root,
                buffer_size,
                created_dirs,
                error_types,
                decompress_factory,
                debug,
                stop,
            )

    tasks = [asyncio.create_task(_worker()) for _ in range(worker_count)]
    try:
        await asyncio.gather(*tasks)
    except BaseException:
        # gather() leaves the other workers running. Empty the shared queue and
        # set the flag so each one stops at its next block, then wait for them:
        # nothing is still being written once this call has raised. They are
        # not cancelled mid-write, which makes the aiofile backend log errors.
        stop.set()
        for _ in entries:
            pass
        await asyncio.gather(*tasks, return_exceptions=True)
        raise
    return results


# pylint: disable=too-many-locals
# pylint: disable=too-many-arguments
# pylint: disable=too-many-positional-arguments
# pylint: disable=too-many-statements
async def unzip_stream(
    chunk_iterable: AsyncIterable[bytes],
    path=None,
    files=None,
    regex_files=None,
    buffer_size=None,
    max_workers=4,
    backend=None,
    spool_dir=None,
    in_memory: bool = False,
    debug=None,
    *,
    __debug=None,
    max_entries=None,
    max_entry_size=None,
    max_total_uncompressed_size=None,
    max_archive_size=None,
    engine=None,
) -> List[Path]:
    """Extract a ZIP archive provided as an async stream of chunks.

    The incoming chunks are spooled to a temporary file (optionally inside
    ``spool_dir``) and then processed via :func:`unzip`. Supply the same
    filtering arguments as :func:`unzip` to limit extracted entries. Returns
    the list of paths written to disk. ``engine`` is passed on to
    :func:`unzip`; the spooling itself always uses ``aiofiles``/``aiofile``.

    The ``max_entries``/``max_entry_size``/``max_total_uncompressed_size``
    limits behave as in :func:`unzip`. ``max_archive_size`` additionally caps
    the number of raw bytes consumed from the stream (the spooled/buffered
    archive itself), raising :class:`LimitExceeded` before an oversized
    download is fully read.

    .. deprecated::
        ``in_memory=True`` is deprecated and will be removed in 1.0.0. It
        buffers the whole archive in RAM, decompresses each entry
        synchronously via the stdlib ``zipfile`` reader (blocking the event
        loop), and ignores ``backend``, ``max_workers`` and ``engine``. Use the default
        spooled path instead; point ``spool_dir`` at any writable location to
        control where the temporary archive is stored.

        ``__debug`` is a deprecated alias for ``debug`` and will be removed in
        a future release.
    """
    debug = _resolve_debug(debug, __debug)

    if chunk_iterable is None or not hasattr(chunk_iterable, "__aiter__"):
        raise TypeError(
            "chunk_iterable must be an AsyncIterable yielding bytes-like chunks"
        )

    if async_open is None:
        raise RuntimeError(
            "No async file backend available. Install aiofile or aiofiles."
        )

    spool_parent = Path(spool_dir) if spool_dir else Path(tempfile.gettempdir())
    spool_parent.mkdir(parents=True, exist_ok=True)

    def _check_archive_size(consumed):
        if max_archive_size is not None and consumed > max_archive_size:
            raise LimitExceeded("max_archive_size", max_archive_size, consumed)

    async def _iter_chunks_to_buffer() -> io.BytesIO:
        buf = io.BytesIO()
        consumed = 0
        async for chunk in chunk_iterable:
            if not isinstance(chunk, (bytes, bytearray, memoryview)):
                raise TypeError("chunk_iterable must yield bytes-like objects")
            if not chunk:
                continue
            consumed += len(chunk)
            _check_archive_size(consumed)
            buf.write(bytes(chunk))
        buf.seek(0)
        return buf

    async def _extract_from_buffer(buf: io.BytesIO) -> List[Path]:
        file_whitelist = _whitelist(files)
        regex_patterns = _compile_patterns(regex_files)
        root = Path(path or "").absolute().resolve()
        written: List[Path] = []

        with ZipFile(buf) as archive:
            selected_entries = [
                info
                for info in archive.infolist()
                if _should_extract(
                    info.filename,
                    file_whitelist,
                    regex_patterns,
                )
            ]

            if not selected_entries:
                return written

            _enforce_limits(
                selected_entries,
                max_entries=max_entries,
                max_entry_size=max_entry_size,
                max_total_uncompressed_size=max_total_uncompressed_size,
            )

            created_dirs: set = set()
            for entry in _last_of_each_destination(root, selected_entries):
                file_name = entry.filename
                unpack_filename_path = _safe_destination(
                    root, file_name, entry.is_dir()
                )

                if entry.is_dir():
                    unpack_filename_path.mkdir(parents=True, exist_ok=True)
                    written.append(unpack_filename_path)
                    continue

                _ensure_supported(entry)

                parent_key = str(unpack_filename_path.parent)
                if parent_key not in created_dirs:
                    unpack_filename_path.parent.mkdir(
                        parents=True,
                        exist_ok=True,
                    )
                    created_dirs.add(parent_key)

                read_block = _select_buffer_size(entry.file_size, buffer_size)
                # The stdlib reader verifies the CRC as it goes; extract into a
                # temp file and move it into place only on success so a corrupt
                # entry never leaves a partial file at the destination.
                tmp_path = unpack_filename_path.parent / (
                    f"{secrets.token_hex(8)}.part"
                )
                try:
                    with archive.open(entry) as src:
                        async with async_open(str(tmp_path), "wb+") as out:
                            while True:
                                chunk = src.read(read_block)
                                if not chunk:
                                    break
                                await out.write(chunk)
                    os.replace(tmp_path, unpack_filename_path)
                except BaseException:
                    tmp_path.unlink(missing_ok=True)
                    raise
                written.append(unpack_filename_path)
        return written

    if in_memory:
        warnings.warn(
            "unzip_stream(in_memory=True) is deprecated and will be removed "
            "in 1.0.0: it buffers the whole archive in RAM, decompresses "
            "synchronously, and ignores the backend/max_workers/engine options. Use "
            "the default spooled path (optionally with spool_dir) instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        buffer = await _iter_chunks_to_buffer()
        return await _extract_from_buffer(buffer)

    cleanup_handle = None
    temp_path: Optional[Path] = None

    try:
        fd, temp_name = tempfile.mkstemp(suffix=".zip", dir=str(spool_parent))
        os.close(fd)
        temp_path = Path(temp_name)

        def _cleanup(path=temp_path):
            try:
                path.unlink(missing_ok=True)
            except FileNotFoundError:  # pragma: no cover - already removed
                pass

        cleanup_handle = _cleanup
        atexit.register(cleanup_handle)

        try:
            consumed = 0
            async with async_open(str(temp_path), "wb") as temp_file:
                async for chunk in chunk_iterable:
                    if not isinstance(chunk, (bytes, bytearray, memoryview)):
                        raise TypeError("chunk_iterable must yield bytes-like objects")
                    if not chunk:
                        continue
                    consumed += len(chunk)
                    _check_archive_size(consumed)
                    await temp_file.write(bytes(chunk))
        finally:
            if cleanup_handle is not None:
                atexit.unregister(cleanup_handle)

        return await unzip(
            str(temp_path),
            path=path,
            files=files,
            regex_files=regex_files,
            buffer_size=buffer_size,
            max_workers=max_workers,
            backend=backend,
            max_entries=max_entries,
            max_entry_size=max_entry_size,
            max_total_uncompressed_size=max_total_uncompressed_size,
            debug=debug,
            engine=engine,
        )
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
