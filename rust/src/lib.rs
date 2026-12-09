//! Native extraction step for the async-unzip Python package.
//!
//! Python keeps the central directory, the entry-name checks, the destination
//! and the temporary file's move into place. This code does the rest for one
//! entry with the GIL released: read, inflate, CRC-32, write. The checks and
//! the error messages mirror `async_unzip/_steps.py`.

use std::fs::File;
use std::io::{self, Read, Seek, SeekFrom, Write};
use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use flate2::{Decompress, FlushDecompress, Status};
use pyo3::prelude::*;

pyo3::import_exception!(zipfile, BadZipFile);
pyo3::import_exception!(zlib, error);

/// Size of the probe's output, as in Python's `_probe_window_bits`.
const PROBE_OUTPUT: usize = 64 * 1024;

/// Largest read or write buffer. A bigger block would only cost memory.
const MAX_BLOCK: u64 = 16 * 1024 * 1024;

enum Fail {
    BadZip(String),
    Inflate(String),
    Io(io::Error),
}

impl From<io::Error> for Fail {
    fn from(err: io::Error) -> Self {
        Fail::Io(err)
    }
}

impl From<Fail> for PyErr {
    fn from(fail: Fail) -> Self {
        match fail {
            Fail::BadZip(message) => BadZipFile::new_err(message),
            Fail::Inflate(message) => error::new_err(message),
            Fail::Io(err) => err.into(),
        }
    }
}

/// One entry of the central directory, as Python read it.
struct Entry {
    name: String,
    header_offset: u64,
    compress_size: u64,
    file_size: u64,
    crc: u32,
    method: u16,
}

/// Fill `buf` unless the file ends first; returns the number of bytes read.
fn read_up_to(src: &mut File, buf: &mut [u8]) -> io::Result<usize> {
    let mut filled = 0;
    while filled < buf.len() {
        match src.read(&mut buf[filled..]) {
            Ok(0) => break,
            Ok(count) => filled += count,
            Err(err) if err.kind() == io::ErrorKind::Interrupted => {}
            Err(err) => return Err(err),
        }
    }
    Ok(filled)
}

/// Cap each buffer by the entry length and the supported allocation limit.
fn buffer_size(block: usize, entry_bytes: u64) -> usize {
    (block as u64).min(entry_bytes).clamp(1, MAX_BLOCK) as usize
}

/// Decode once with the selected wrapper. On the first block, retain the
/// first decoder that accepts the input, along with the bytes it produced.
fn inflate(
    inflater: &mut Option<Decompress>,
    input: &[u8],
    output: &mut [u8],
) -> Result<(Status, usize, usize), Fail> {
    if let Some(decoder) = inflater {
        let (before_in, before_out) = (decoder.total_in(), decoder.total_out());
        let status = decoder
            .decompress(input, output, FlushDecompress::None)
            .map_err(|err| Fail::Inflate(err.to_string()))?;
        return Ok((
            status,
            (decoder.total_in() - before_in) as usize,
            (decoder.total_out() - before_out) as usize,
        ));
    }

    const KINDS: [fn() -> Decompress; 3] = [
        || Decompress::new(false),
        || Decompress::new_gzip(15),
        || Decompress::new(true),
    ];
    for kind in KINDS {
        let mut decoder = kind();
        if let Ok(status) = decoder.decompress(input, output, FlushDecompress::None) {
            let step = (
                status,
                decoder.total_in() as usize,
                decoder.total_out() as usize,
            );
            *inflater = Some(decoder);
            return Ok(step);
        }
    }
    Err(Fail::Inflate(
        "Unable to detect compression window size".into(),
    ))
}

/// Write the entry's data to `out`. `Ok(false)` means `stop` was set.
fn copy_entry(
    src: &mut File,
    out: &mut File,
    entry: &Entry,
    block: usize,
    stop: &AtomicBool,
) -> Result<bool, Fail> {
    let name = &entry.name;
    let mut header = [0u8; 30];
    if read_up_to(src, &mut header)? != header.len() || &header[..4] != b"PK\x03\x04" {
        return Err(Fail::BadZip(format!("Invalid local header for {name}")));
    }
    let skip = u16::from_le_bytes([header[26], header[27]]) as i64
        + u16::from_le_bytes([header[28], header[29]]) as i64;
    src.seek(SeekFrom::Current(skip))?;

    let mut remaining = entry.compress_size;
    let mut hasher = crc32fast::Hasher::new();
    let mut produced: u64 = 0;
    let mut input = vec![0u8; buffer_size(block, entry.compress_size)];

    if entry.method == 0 {
        while remaining > 0 {
            if stop.load(Ordering::Relaxed) {
                return Ok(false);
            }
            let want = (input.len() as u64).min(remaining) as usize;
            let got = read_up_to(src, &mut input[..want])?;
            if got == 0 {
                return Err(Fail::BadZip(format!("Incomplete stored entry for {name}")));
            }
            hasher.update(&input[..got]);
            out.write_all(&input[..got])?;
            produced += got as u64;
            remaining -= got as u64;
        }
    } else if remaining == 0 {
        // No compressed payload: only consistent with an empty entry.
        if entry.file_size != 0 {
            return Err(Fail::BadZip(format!(
                "Truncated compressed entry for {name}"
            )));
        }
    } else {
        let output_size = buffer_size(block, entry.file_size);
        let mut output = vec![0u8; output_size.max(PROBE_OUTPUT)];
        let mut inflater: Option<Decompress> = None;
        let mut done = false;
        while !done && remaining > 0 {
            if stop.load(Ordering::Relaxed) {
                return Ok(false);
            }
            let want = (input.len() as u64).min(remaining) as usize;
            let got = read_up_to(src, &mut input[..want])?;
            if got == 0 {
                return Err(Fail::BadZip(format!(
                    "Incomplete compressed entry for {name}"
                )));
            }
            remaining -= got as u64;
            let mut used = 0;
            loop {
                if stop.load(Ordering::Relaxed) {
                    return Ok(false);
                }
                let size = if inflater.is_none() {
                    PROBE_OUTPUT
                } else {
                    output_size
                };
                let (status, consumed, made) =
                    inflate(&mut inflater, &input[used..got], &mut output[..size])?;
                used += consumed;
                if made > 0 {
                    produced += made as u64;
                    if produced > entry.file_size {
                        return Err(Fail::BadZip(format!(
                            "Decompressed size exceeds declared size for {name}"
                        )));
                    }
                    for chunk in output[..made].chunks(output_size) {
                        if stop.load(Ordering::Relaxed) {
                            return Ok(false);
                        }
                        hasher.update(chunk);
                        out.write_all(chunk)?;
                    }
                }
                // The stream ended: trailing input is surplus from a lying
                // compress_size and is not fed back in.
                if matches!(status, Status::StreamEnd) {
                    done = true;
                    break;
                }
                // More output can be pending only if the buffer came back full.
                if used >= got && made < size {
                    break;
                }
                if consumed == 0 && made == 0 {
                    return Err(Fail::Inflate(format!(
                        "inflate made no progress for {name}"
                    )));
                }
            }
        }
    }

    // Size and CRC are the authoritative integrity gates. A stream without an
    // end marker (Z_SYNC_FLUSH) is accepted when both agree, as in Python.
    if produced != entry.file_size {
        return Err(Fail::BadZip(format!(
            "Decompressed size mismatch for {name}"
        )));
    }
    if hasher.finalize() != entry.crc {
        return Err(Fail::BadZip(format!("Bad CRC-32 for file '{name}'")));
    }
    Ok(true)
}

/// Python extension module: the per-entry extraction step of async-unzip.
#[pymodule]
mod _rs {
    use super::*;

    /// A flag another thread can set to stop extractions at their next block.
    #[pyclass(frozen)]
    struct StopFlag {
        flag: Arc<AtomicBool>,
    }

    #[pymethods]
    impl StopFlag {
        #[new]
        fn new() -> Self {
            StopFlag {
                flag: Arc::new(AtomicBool::new(false)),
            }
        }

        fn set(&self) {
            self.flag.store(true, Ordering::Relaxed);
        }

        fn is_set(&self) -> bool {
            self.flag.load(Ordering::Relaxed)
        }
    }

    /// Extract one stored or deflated entry of `zip_path` into `tmp_path`.
    ///
    /// Blocks the calling thread with the GIL released. Returns False when
    /// `stop` was set before the entry was complete; the caller removes the
    /// file then, and on any exception.
    #[pyfunction]
    #[allow(clippy::too_many_arguments)]
    fn extract_entry(
        py: Python<'_>,
        zip_path: PathBuf,
        name: String,
        header_offset: u64,
        compress_size: u64,
        file_size: u64,
        crc: u32,
        method: u16,
        tmp_path: PathBuf,
        block: usize,
        stop: &Bound<'_, StopFlag>,
    ) -> PyResult<bool> {
        let entry = Entry {
            name,
            header_offset,
            compress_size,
            file_size,
            crc,
            method,
        };
        let stop = stop.get().flag.clone();
        let done = py.detach(|| -> Result<bool, Fail> {
            let mut src = File::open(&zip_path)?;
            src.seek(SeekFrom::Start(entry.header_offset))?;
            let mut out = File::create(&tmp_path)?;
            copy_entry(&mut src, &mut out, &entry, block, &stop)
        })?;
        Ok(done)
    }
}
