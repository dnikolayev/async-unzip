"""Builds the optional Rust extension, async_unzip._rs (engine="rust")."""

import os
import sysconfig

from setuptools import setup
from setuptools_rust import RustExtension

# ASYNC_UNZIP_PURE=1 leaves the extension out: that is the py3-none-any wheel
# for platforms without a compiled one. The extension uses the limited API,
# which free-threaded CPython does not have.
PURE = os.environ.get("ASYNC_UNZIP_PURE") == "1" or bool(
    sysconfig.get_config_var("Py_GIL_DISABLED")
)

setup(
    rust_extensions=(
        []
        if PURE
        else [
            RustExtension(
                "async_unzip._rs",
                path="rust/Cargo.toml",
                cargo_manifest_args=["--locked"],
                # A source install without a Rust toolchain still works, on
                # the Python engines. A release wheel must not skip it.
                optional=os.environ.get("CIBUILDWHEEL") != "1",
            )
        ]
    ),
    # One wheel per platform serves every CPython from 3.9 on.
    options={} if PURE else {"bdist_wheel": {"py_limited_api": "cp39"}},
)
