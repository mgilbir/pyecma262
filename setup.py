"""Builds the optional native matcher (``pyecma262._native``) with Cargo.

Set ``PYECMA262_PURE=1`` to build without it: the result is a pure-Python
wheel. Without that variable the extension is built when a Rust toolchain is
available and skipped (with a warning) when it is not; the package then uses
its pure-Python matcher.
"""

import os

from setuptools import setup
from setuptools_rust import Binding, RustExtension

if os.environ.get("PYECMA262_PURE", "") == "1":
    setup()
else:
    setup(
        rust_extensions=[
            RustExtension(
                "pyecma262._native",
                path="native/Cargo.toml",
                binding=Binding.PyO3,
                py_limited_api=True,
                optional=True,
                debug=False,
            )
        ],
        options={"bdist_wheel": {"py_limited_api": "cp312"}},
    )
