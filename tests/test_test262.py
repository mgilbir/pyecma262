"""The test262 suite, from cases extracted by tools/test262/extract.mjs.

The extractor runs every RegExp test of tc39/test262 under Node.js, records
each assertion about a RegExp call (the call, its arguments and the value the
test requires) and each pattern a test requires to be a SyntaxError or not.
Every recorded case is checked here; the few that cannot be expressed against
a Python API are listed in NOT_APPLICABLE with the reason, and a test fails if
one of them stops existing, so the list cannot silently go stale.

Strings compare as JavaScript compares them: by UTF-16 code units, so a
surrogate pair and the astral character it encodes are the same string.
"""

from __future__ import annotations

import gzip
import json
from collections import defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

import pyecma262 as R

DATA = Path(__file__).parent / "data"

with gzip.open(DATA / "test262_cases.json.gz", "rt", encoding="utf-8") as f:
    _FIXTURE = json.load(f)

CASES: list[dict[str, Any]] = _FIXTURE["cases"]
SYNTAX: list[dict[str, Any]] = _FIXTURE["syntax"]

NOT_APPLICABLE = {
    # These install a custom exec on a RegExp subclass that returns a forged
    # groups object, and check that replace reads it. A Python RegExp has no
    # overridable exec; GetSubstitution's $<name> handling itself is covered
    # by every other named-groups replace case.
    "groups-object-subclass-sans.js#3": "RegExp subclass with a forged exec result",
    "groups-object-subclass-sans.js#4": "RegExp subclass with a forged exec result",
    "groups-object-subclass.js#3": "RegExp subclass with a forged exec result",
    "groups-object-subclass.js#4": "RegExp subclass with a forged exec result",
}


def units(s: str) -> bytes:
    return s.encode("utf-16-le", "surrogatepass")


def same_string(a: str | None, b: str | None) -> bool:
    if a is None or b is None:
        return a is b
    return units(a) == units(b)


def python_index(s: str, unit_index: int) -> int:
    """The Python index of a JavaScript (code unit) index into ``s``."""
    u = 0
    for i, ch in enumerate(s):
        if u >= unit_index:
            if u != unit_index:
                raise ValueError("index inside a surrogate pair")
            return i
        u += 2 if ord(ch) > 0xFFFF else 1
    return len(s) + max(0, unit_index - u)


def _js_string(value: str | None) -> str:
    return "undefined" if value is None else value


def _functional(name: str) -> tuple[Callable[[R.Match], str], Callable[[], None]] | None:
    """Python ports of the test262 replacement functions (the extractor can
    only record their JavaScript source). Returns the replacer and a check
    run after the replace."""
    calls: list[R.Match] = []
    if name in ("functional-replace-global.js#15", "functional-replace-global.js#32"):

        def swap_global(m: R.Match) -> str:
            groups = m.groups
            assert groups is not None
            if len(calls) == 0:
                assert (m[0], groups["fst"], groups["snd"], m[1], m[2], m.index, m.input) == (
                    "ab",
                    "a",
                    "b",
                    "a",
                    "b",
                    0,
                    "abcd",
                )
            elif len(calls) == 1:
                assert (m[0], groups["fst"], groups["snd"], m[1], m[2], m.index, m.input) == (
                    "cd",
                    "c",
                    "d",
                    "c",
                    "d",
                    2,
                    "abcd",
                )
            else:
                raise AssertionError("called too often")
            calls.append(m)
            return f"{groups['snd']}{groups['fst']}"

        def two_calls() -> None:
            assert len(calls) == 2

        return swap_global, two_calls
    if name in ("functional-replace-non-global.js#9", "functional-replace-non-global.js#20"):

        def swap_once(m: R.Match) -> str:
            groups = m.groups
            assert groups is not None
            assert not calls
            assert (m[0], groups["fst"], groups["snd"], m[1], m[2], m.index, m.input) == (
                "ab",
                "a",
                "b",
                "a",
                "b",
                0,
                "abcd",
            )
            calls.append(m)
            return f"{groups['snd']}{groups['fst']}"

        def one_call() -> None:
            assert len(calls) == 1

        return swap_once, one_call
    if name in (
        "functional-replace-global.js#17",
        "functional-replace-global.js#34",
        "functional-replace-non-global.js#11",
        "functional-replace-non-global.js#22",
    ):

        def snd(m: R.Match) -> str:
            groups = m.groups
            assert groups is not None
            return _js_string(groups["snd"])

        return snd, lambda: None
    return None


def run_case(case: dict[str, Any]) -> str | None:
    """Runs one case; returns a description of the failure, or None."""
    method = case["method"]
    try:
        re = R.compile(case["pattern"], case["flags"])
    except R.RegExpError as e:
        return f"compile failed: {e!r}"
    s = case["input"]
    re.last_index = python_index(s, case["lastIndex"])
    expected = case.get("expected")
    k = case["matchIndex"]
    if method == "test":
        got: Any = re.test(s)
        return None if got is expected else f"test() = {got!r}, want {expected!r}"
    if method == "string_replace":
        functional = _functional(case["name"])
        if functional is not None:
            replacer, check = functional
            got = re.replace(s, replacer)
            check()
        else:
            got = re.replace(s, case["replaceWith"])
        return None if same_string(got, expected) else f"replace() = {got!r}, want {expected!r}"
    if method == "string_split":
        got = re.split(s, case["splitLimit"])
        if k is None:
            return None if got == expected else f"split() = {got!r}, want {expected!r}"
        return None if k < len(got) and same_string(got[k], expected) else f"split()[{k}] = {got!r}, want {expected!r}"
    if method == "exec":
        result: Any = re.exec(s)
    elif method == "string_match":
        result = re.match(s)
    else:
        return f"unknown method {method}"
    if "expectedCaptures" in case:
        want = case["expectedCaptures"]
        if result is None:
            return f"{method}() = None, want {want!r}"
        got = list(result)
        if len(got) != len(want) or not all(same_string(a, b) for a, b in zip(got, want, strict=True)):
            return f"{method}() = {got!r}, want {want!r}"
        return None
    if k is None:
        if expected is None:
            return None if result is None else f"{method}() = {list(result)!r}, want None"
        return f"unsupported expectation {expected!r}"
    if result is None:
        return f"{method}() = None, want [{k}] = {expected!r}"
    if k >= len(result):
        return f"{method}() has {len(result)} elements, want [{k}] = {expected!r}"
    got = result[k]
    return None if same_string(got, expected) else f"{method}()[{k}] = {got!r}, want {expected!r}"


_BY_FILE: dict[str, list[dict[str, Any]]] = defaultdict(list)
for _case in CASES:
    _BY_FILE[_case["file"]].append(_case)


@pytest.mark.parametrize("file", sorted(_BY_FILE))
def test_matching(file: str) -> None:
    failures = []
    for case in _BY_FILE[file]:
        if case["name"] in NOT_APPLICABLE:
            continue
        problem = run_case(case)
        if problem is not None:
            failures.append(f"{case['name']}: /{case['pattern']}/{case['flags']} on {case['input']!r}: {problem}")
    assert not failures, "\n".join(failures)


_SYNTAX_BY_FILE: dict[str, list[dict[str, Any]]] = defaultdict(list)
for _case in SYNTAX:
    _SYNTAX_BY_FILE[_case["file"]].append(_case)


@pytest.mark.parametrize("file", sorted(_SYNTAX_BY_FILE))
def test_syntax(file: str) -> None:
    failures = []
    for case in _SYNTAX_BY_FILE[file]:
        try:
            R.compile(case["pattern"], case["flags"])
            accepted = True
            detail = ""
        except R.RegExpSyntaxError as e:
            accepted = False
            detail = str(e)
        except R.RegExpError as e:
            failures.append(f"{case['name']}: /{case['pattern']}/{case['flags']}: {e!r}")
            continue
        if accepted != case["valid"]:
            want = "valid" if case["valid"] else "a SyntaxError"
            failures.append(f"{case['name']}: /{case['pattern']}/{case['flags']} should be {want} {detail}")
    assert not failures, "\n".join(failures)


def test_not_applicable_cases_exist() -> None:
    names = {case["name"] for case in CASES}
    assert set(NOT_APPLICABLE) <= names


def test_fixture_is_complete() -> None:
    meta = _FIXTURE["meta"]
    assert meta["filesFailed"] == 0
    assert meta["captured"] == len(CASES)
    assert meta["syntaxCaptured"] == len(SYNTAX)
