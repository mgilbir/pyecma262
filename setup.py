"""Builds the optional native matcher (``pyecma262._native``) with Cargo.

Set ``PYECMA262_PURE=1`` to build without it: the result is a pure-Python
wheel. Without that variable the extension is built when a Rust toolchain is
available and skipped (with a warning) when it is not; the package then uses
its pure-Python matcher.

On a regular interpreter the extension targets the stable ABI from Python
3.12 (PyO3's ``abi3-py312`` feature, and one wheel for every later version),
in every kind of build, so that an editable install tests the code the wheel
ships. Free-threaded interpreters cannot load stable-ABI extensions, so there
the extension is built for that interpreter alone.
"""

import os
import sysconfig

from setuptools import setup
from setuptools_rust import Binding, RustExtension

FREE_THREADED = bool(sysconfig.get_config_var("Py_GIL_DISABLED"))

if os.environ.get("PYECMA262_PURE", "") == "1":
    setup()
else:
    setup(
        rust_extensions=[
            RustExtension(
                "pyecma262._native",
                path="native/Cargo.toml",
                binding=Binding.PyO3,
                optional=True,
                debug=False,
                features=[] if FREE_THREADED else ["pyo3/abi3-py312"],
            )
        ],
        options={} if FREE_THREADED else {"bdist_wheel": {"py_limited_api": "cp312"}},
    )
