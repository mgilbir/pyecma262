"""test262's generated Unicode property escape tests.

Those tests were generated from Unicode 17.0.0; this library implements
Unicode 18.0.0. Every test262 set is compared with ours exactly, except for
code points Unicode 18 changed: the ones it newly assigned (found as the
difference of test262's and our General_Category=Unassigned) and the handful
of existing characters whose properties changed, listed in UNICODE_18_CHANGES
after checking each against the Unicode 18 data files (UnicodeData.txt,
PropList.txt and ScriptExtensions.txt).

Beyond the sets, the engine itself runs each test's regular expression,
``^\\p{...}+$``, on a sample of every set's members, as test262 does on all
of them, and on a sample of non-members.
"""

from __future__ import annotations

import gzip
import json
import random
from pathlib import Path
from typing import Any

import pytest

import pyecma262 as R
from pyecma262 import _ast as A
from pyecma262 import _parser as P
from pyecma262 import _unicode as U
from pyecma262._flags import Flags

DATA = Path(__file__).parent / "data"

with gzip.open(DATA / "test262_property_escapes.json.gz", "rt", encoding="utf-8") as f:
    _FIXTURE = json.load(f)

CASES: list[dict[str, Any]] = _FIXTURE["cases"]

_CASED = [0x0277, 0x027C, 0xAB4B, 0xAB4C]  # gained uppercase mappings (A7DD, A7E2, AB6C, AB6D)
UNICODE_18_CHANGES: dict[tuple[str, ...], list[int]] = {
    ("Changes_When_Casemapped", "CWCM"): _CASED,
    ("Changes_When_Titlecased", "CWT"): _CASED,
    ("Changes_When_Uppercased", "CWU"): _CASED,
    ("Diacritic", "Dia"): [0x0656, 0x06E2, 0x08D3],
    # 1CF5..1CF6 moved from scx {Beng Deva} to {Beng}; 0B83 from {Taml} to {Knda Mlym Taml Telu}.
    ("Script_Extensions=Devanagari", "Script_Extensions=Deva", "scx=Devanagari", "scx=Deva"): [0x1CF5, 0x1CF6],
    ("Script_Extensions=Kannada", "Script_Extensions=Knda", "scx=Kannada", "scx=Knda"): [0x0B83],
    ("Script_Extensions=Malayalam", "Script_Extensions=Mlym", "scx=Malayalam", "scx=Mlym"): [0x0B83],
    ("Script_Extensions=Telugu", "Script_Extensions=Telu", "scx=Telugu", "scx=Telu"): [0x0B83],
}


def _expected(case: dict[str, Any]) -> U.Ranges:
    return U.normalize([(lo, hi) for lo, hi in case["ranges"]] + [(c, c) for c in case["loneCodePoints"]])


def _ours(expression: str) -> U.Ranges:
    node = P.parse(expression, Flags.UNICODE).body
    assert isinstance(node, A.CharSet)
    return node.ranges


def _changed(expression: str) -> U.Ranges:
    body = expression[3:-1]
    for names, cps in UNICODE_18_CHANGES.items():
        if body in names:
            return U.normalize([(c, c) for c in cps])
    return []


_UNASSIGNED_17 = next(_expected(c) for c in CASES if c["expression"] == "\\p{General_Category=Unassigned}")
_NEWLY_ASSIGNED = U.subtract(_UNASSIGNED_17, U.resolve_property("General_Category=Unassigned") or [])


def test_fixture() -> None:
    assert _FIXTURE["meta"]["unicodeVersion"] == "17.0.0"
    assert len(CASES) == _FIXTURE["meta"]["cases"] == 3491
    assert R.UNICODE_VERSION == "18.0.0"
    # Unicode 18 assigned 13,007 code points, and unassigned none.
    assert sum(hi - lo + 1 for lo, hi in _NEWLY_ASSIGNED) == 13007
    assert not U.subtract(U.resolve_property("General_Category=Unassigned") or [], _UNASSIGNED_17)


def test_every_listed_change_is_used() -> None:
    """Each entry of UNICODE_18_CHANGES must account for a real difference."""
    used = set()
    for case in CASES:
        e = _expected(case)
        o = _ours(case["expression"])
        diff = U.union(U.subtract(e, o), U.subtract(o, e))
        changed = _changed(case["expression"])
        if changed and U.intersect(diff, changed) == changed:
            used.add(case["expression"][3:-1])
    for names in UNICODE_18_CHANGES:
        assert set(names) <= used, names


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_property_escape(case: dict[str, Any]) -> None:
    expression = case["expression"]
    expected = _expected(case)
    ours = _ours(expression)
    allowed = U.union(_NEWLY_ASSIGNED, _changed(expression))
    only_test262 = U.subtract(U.subtract(expected, ours), allowed)
    only_ours = U.subtract(U.subtract(ours, expected), allowed)
    assert not only_test262, f"{expression} lacks {[(hex(a), hex(b)) for a, b in only_test262][:10]}"
    assert not only_ours, f"{expression} has extra {[(hex(a), hex(b)) for a, b in only_ours][:10]}"

    # Run the test's own regular expression, under u and v, on members, as
    # testPropertyEscapes does: on all of them at once, and if that fails
    # (adjacent lone surrogates pair up), on each one alone.
    rng = random.Random(case["name"])
    members = [cp for cp in _sample(expected, rng) if not U.contains(_split(allowed), cp)]
    if members:
        text = "".join(map(chr, members))
        for flags in ("u", "v"):
            regexp = R.compile(case["pattern"], flags)
            if not regexp.test(text):
                for cp in members:
                    assert regexp.test(chr(cp)), (expression, flags, hex(cp))
    # And on non-members, one at a time.
    outside = U.subtract(U.complement(expected), allowed)
    single = R.compile(f"^{expression}$", "u")
    for cp in _sample(outside, rng, 64):
        assert not single.test(chr(cp)), (expression, hex(cp))


def _split(ranges: U.Ranges) -> tuple[list[int], list[int]]:
    return [lo for lo, _ in ranges], [hi for _, hi in ranges]


def _sample(ranges: U.Ranges, rng: random.Random, limit: int = 3000) -> list[int]:
    out: list[int] = []
    for lo, hi in ranges:
        out.append(lo)
        if hi != lo:
            out.append(hi)
            out.append(rng.randint(lo, hi))
    if len(out) > limit:
        out = rng.sample(out, limit)
    return out


def test_any_matches_no_empty_string() -> None:
    # Any.js's one assertion not made through testPropertyEscapes.
    assert not R.compile("\\P{Any}", "u").test("")
    assert not R.compile("\\P{Any}", "u").test("a\U0010ffff\ud800")
