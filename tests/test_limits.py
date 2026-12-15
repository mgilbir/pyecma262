"""The budgets that bound a match, and patterns that must not need them.

Every operation (exec, test, search, match, match_all, replace, split) gets one
step budget and one entry budget, shared by all the matching it does; running
out raises StepLimitError, which means "no answer", never "no match".
"""

from __future__ import annotations

import pytest

import pyecma262 as R


def test_exponential_backtracking_is_stopped() -> None:
    # The backreference turns the failure memo off, so this is exponential.
    with pytest.raises(R.StepLimitError) as info:
        R.compile("(a*)*\\1b").exec("a" * 25)
    assert isinstance(info.value, RuntimeError)
    assert isinstance(info.value, R.RegExpError)
    assert "budget" in str(info.value)


def test_a_larger_budget_gives_an_answer() -> None:
    # About 1.6 million steps: over the default budget for so short an input.
    with pytest.raises(R.StepLimitError):
        R.compile("(a*)*\\1b").exec("a" * 16)
    assert R.compile("(a*)*\\1b", step_limit=10_000_000).exec("a" * 16) is None


@pytest.mark.parametrize(
    ("pattern", "length"),
    [
        ("(a|a)*b", 2_000),
        ("(a|aa)*b", 2_000),
        ("(a+)+b", 500),
        # A star inside a loop is still quadratic (each start position scans
        # to the end and backs off over it), so these lengths stay modest.
        ("(?:a*)*b", 500),
        ("(?:a+)*b", 500),
        ("(\\w+\\s?)+$", 300),
        ("^(a?){30}a{30}$", 30),
    ],
)
def test_classic_redos_patterns_finish(pattern: str, length: int) -> None:
    # The failure memo makes these polynomial, well inside the default budget.
    assert R.compile(pattern).exec("a" * length + "!") is None


def test_step_limit_is_validated() -> None:
    for bad in (0, -1, 1.5, True, "10"):
        with pytest.raises(ValueError):
            R.compile("a", step_limit=bad)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            R.compile("a", entry_limit=bad)  # type: ignore[arg-type]


def test_an_operation_shares_one_budget() -> None:
    text = "a" * 10_000
    r = R.compile("x", step_limit=5_000)
    assert r.exec(text) is None  # one search, found by the prefilter
    with pytest.raises(R.StepLimitError):
        r.split(text)  # a sticky match at every position
    assert R.compile("x", step_limit=50_000).split(text) == [text]
    empty = R.compile("", "g", step_limit=5_000)
    with pytest.raises(R.StepLimitError):
        empty.replace(text, "-")
    with pytest.raises(R.StepLimitError):
        empty.match(text)
    with pytest.raises(R.StepLimitError):
        list(empty.match_all(text))
    # Small enough strings fit.
    assert empty.replace("aaa", "-") == "-a-a-a-"


def test_operations_do_not_share_a_budget() -> None:
    r = R.compile("(a+)+b", "g", step_limit=200_000)
    for _ in range(20):
        assert r.exec("a" * 200) is None


def test_entry_limit_bounds_the_backtrack_stack() -> None:
    text = "ab" * 20_000
    with pytest.raises(R.StepLimitError):
        R.compile("(?:ab|cd)*x", entry_limit=1_000).exec(text)
    assert R.compile("(?:ab|cd)*x").exec(text) is None
    m = R.compile("(?:ab|cd)*").exec("ab" * 200_000)
    assert m is not None
    assert m.span() == (0, 400_000)


def test_the_default_budget_grows_with_the_input() -> None:
    # About 100 steps per character are allowed on top of the fixed part, so
    # a linear-time pattern never runs out however long the input.
    n = 300_000
    m = R.compile("(?:a|b)*?c").exec("ab" * n + "c")
    assert m is not None
    assert m.span() == (0, 2 * n + 1)
    assert R.compile("\\b\\w+\\b", "g").match("word " * 50_000) == ["word"] * 50_000


def test_large_counted_quantifiers_are_loops() -> None:
    m = R.compile("a{1000000}").exec("a" * 1_000_000)
    assert m is not None
    assert m.span() == (0, 1_000_000)
    assert len(R.compile("(?:a{1000}){1000}")._program.ops) < 20
    m = R.compile("^a{0,4294967295}$").exec("a" * 1_000)
    assert m is not None
    m = R.compile("^(?:ab){3,99999999999999999999}$").exec("ab" * 500)
    assert m is not None
    m = R.compile("(a|b){2,100000}?c").exec("ab" * 1_000 + "c")
    assert m is not None
    assert m[1] == "b"


def test_long_patterns() -> None:
    n = 200_000
    assert R.compile("a" * n).exec("a" * n) is not None
    assert R.compile("[ab]" * 50_000).exec("ab" * 25_000) is not None
    assert R.compile("(?:a)" * 50_000, "v").exec("a" * 50_000) is not None


def test_input_shorter_than_any_match_costs_nothing() -> None:
    # The minimum match length rules out every start position at once.
    r = R.compile("a{1000000}", step_limit=10)
    assert r.exec("a" * 999_999) is None
    assert R.compile("(?:ab){3}|x{5}", step_limit=10).exec("abab") is None
    assert R.compile("[\\q{abc|de}]", "v", step_limit=10).exec("xd") is None
    # Lookarounds and backreferences may consume nothing, and count as such.
    assert R.compile("(?=abc)|(?<=a)", "g").match("ab") == [""]
    m = R.compile("(a)\\1?$").exec("a")
    assert m is not None
    assert m.span() == (0, 1)
