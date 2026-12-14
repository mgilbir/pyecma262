"""Hand-written matching cases, each checked against node.

The cases live in semantics_cases.py; tools/difftest/check_tables.py confirms
that node agrees with every expectation. They cover behaviour that test262
exercises thinly or not at all, chosen by planting bugs the test262 suite
did not notice.
"""

from __future__ import annotations

import pytest
from semantics_cases import ALL, Case

import pyecma262
from pyecma262 import _vm


@pytest.mark.parametrize("memo", [False, True], ids=["memo-default", "memo-always-on"])
@pytest.mark.parametrize("case", ALL, ids=[f"/{p}/{f}:{s!r}" for p, f, s, _ in ALL])
def test_exec(case: Case, memo: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    # The failure memo normally engages only on long searches, which these
    # short cases never are; the second run holds it to the same answers.
    if memo:
        monkeypatch.setattr(_vm, "_MEMO_AFTER", 0)
    pattern, flags, string, expected = case
    m = pyecma262.RegExp(pattern, flags).exec(string)
    got = None if m is None else list(m)
    assert got == expected
