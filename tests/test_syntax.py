"""Which patterns compile, under each grammar.

The table lives in semantics_cases.SYNTAX; tools/difftest/check_tables.py
confirms node agrees with its Annex B, u and v columns. The strict column
(Syntax.STRICT without u or v) is the main grammar of ECMA-262 alone.
"""

from __future__ import annotations

import pytest
from semantics_cases import SYNTAX, SyntaxCase

import pyecma262 as R


def compiles(pattern: str, flags: str, syntax: R.Syntax = R.Syntax.ANNEX_B) -> bool:
    try:
        R.compile(pattern, flags, syntax=syntax)
    except R.RegExpSyntaxError as e:
        error = e
    else:
        return True
    assert error.position is None or 0 <= error.position <= len(pattern), error
    return False


@pytest.mark.parametrize("case", SYNTAX, ids=[c[0] for c in SYNTAX])
def test_syntax_table(case: SyntaxCase) -> None:
    pattern, annex_b, strict, u, v = case
    got = (
        compiles(pattern, ""),
        compiles(pattern, "", R.Syntax.STRICT),
        compiles(pattern, "u"),
        compiles(pattern, "v"),
    )
    assert got == (annex_b, strict, u, v)


@pytest.mark.parametrize("case", SYNTAX, ids=[c[0] for c in SYNTAX])
def test_strict_changes_nothing_under_u_or_v(case: SyntaxCase) -> None:
    pattern, _annex_b, _strict, u, v = case
    assert compiles(pattern, "u", R.Syntax.STRICT) == u
    assert compiles(pattern, "v", R.Syntax.STRICT) == v


def test_strict_accepts_only_what_annex_b_accepts() -> None:
    # Annex B only ever adds to the main grammar.
    for pattern, annex_b, strict, _u, _v in SYNTAX:
        assert annex_b or not strict, pattern


@pytest.mark.parametrize(
    ("pattern", "flags", "position", "reason"),
    [
        ("a)", "", 1, "unmatched ')'"),
        ("(?:a", "", 0, "unterminated group"),
        ("[a", "", 0, "unterminated character class"),
        ("a**", "", 2, "nothing to repeat"),
        ("[b-a]", "", 1, "out of order"),
        ("a{2,1}", "", 1, "out of order"),
        ("(?<a>x)(?<a>y)", "", 7, "duplicate"),
        ("\\p{Foo}", "u", 0, "property"),
        ("(?i-i:a)", "", 0, "modifier"),
        ("\\", "", 0, "\\ at end of pattern"),
    ],
)
def test_error_positions(pattern: str, flags: str, position: int, reason: str) -> None:
    with pytest.raises(R.RegExpSyntaxError) as info:
        R.compile(pattern, flags)
    assert info.value.position == position
    assert reason in info.value.reason


def test_error_position_is_a_python_index() -> None:
    emoji = "\U0001f600"
    for flags in ("", "u"):
        with pytest.raises(R.RegExpSyntaxError) as info:
            R.compile(emoji + emoji + "[b-a]", flags)
        assert info.value.position == 3, flags


def test_a_syntax_error_is_not_a_limit_error() -> None:
    with pytest.raises(R.RegExpSyntaxError) as info:
        R.compile("(" * 10 + ")" * 11)
    assert not isinstance(info.value, R.RegExpLimitError)


@pytest.mark.parametrize("flags", ["", "u", "v"])
def test_nesting_limit(flags: str) -> None:
    depth = R.MAX_NESTING_DEPTH
    ok = R.compile("(?:" * depth + "a" + ")" * depth, flags)
    assert ok.exec("a") is not None
    groups = R.compile("(" * depth + "a" + ")" * depth, flags)
    m = groups.exec("a")
    assert m is not None
    assert list(m) == ["a"] * (depth + 1)
    looks = R.compile("(?=" * depth + "a" + ")" * depth, flags)
    assert looks.exec("a") is not None
    with pytest.raises(R.RegExpLimitError):
        R.compile("(?:" * (depth + 1) + "a" + ")" * (depth + 1), flags)
    with pytest.raises(R.RegExpLimitError):
        R.compile("(?<=" * (depth + 1) + "a" + ")" * (depth + 1), flags)


def test_class_nesting_counts_toward_the_limit() -> None:
    depth = R.MAX_NESTING_DEPTH
    m = R.compile("[" * depth + "a" + "]" * depth, "v").exec("a")
    assert m is not None
    with pytest.raises(R.RegExpLimitError):
        R.compile("[" * (depth + 1) + "a" + "]" * (depth + 1), "v")
    # Groups and classes share the budget.
    with pytest.raises(R.RegExpLimitError):
        R.compile("(?:" * depth + "[a]" + ")" * depth, "v")
    # Without v a bracket inside a class is a plain character.
    assert R.compile("[" * (depth + 1) + "a]").exec("[") is not None


def test_wide_patterns_need_no_depth() -> None:
    n = 100_000
    alternation = R.compile("|".join(f"x{i}y" for i in range(n)))
    m = alternation.exec(f"--x{n - 1}y--")
    assert m is not None
    assert m[0] == f"x{n - 1}y"
    sequence = R.compile("(a)" * 10_000)
    m = sequence.exec("a" * 10_000)
    assert m is not None
    assert len(m) == 10_001
    quantified = R.compile("(?:a?)" * 10_000 + "b")
    assert quantified.exec("a" * 100 + "b") is not None
