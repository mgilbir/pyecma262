"""Surrogate pairs: where JavaScript's UTF-16 indices and Python's disagree.

Without u or v a pattern matches code units, so a match can begin or end
between the halves of a surrogate pair. Those positions have no Python index:
asking for one raises SurrogateSplitError, while every string result is still
available and matching carries on from such a position exactly as in
JavaScript. Every expectation here was checked against node.
"""

from __future__ import annotations

import pytest

import pyecma262 as R

EMOJI = "\U0001f600"
HIGH = "\ud83d"
LOW = "\ude00"


def test_a_match_inside_a_pair() -> None:
    m = R.compile(LOW + "(x)?", "d").exec(EMOJI + "x")
    assert m is not None
    assert m[0] == LOW + "x"
    assert m[1] == "x"
    with pytest.raises(R.SurrogateSplitError):
        _ = m.index
    with pytest.raises(R.SurrogateSplitError):
        m.span()
    with pytest.raises(R.SurrogateSplitError):
        m.start()
    assert m.end() == 2
    assert m.span(1) == (1, 2)
    with pytest.raises(R.SurrogateSplitError):
        _ = m.indices


def test_a_match_ending_inside_a_pair() -> None:
    m = R.compile(HIGH).exec("a" + EMOJI)
    assert m is not None
    assert m[0] == HIGH
    assert m.start() == 1
    with pytest.raises(R.SurrogateSplitError):
        m.end()


def test_global_exec_walks_through_pairs() -> None:
    r = R.compile(HIGH, "g")
    s = EMOJI + EMOJI
    m = r.exec(s)
    assert m is not None
    assert m.index == 0
    with pytest.raises(R.SurrogateSplitError):
        _ = r.last_index
    m = r.exec(s)  # continues from the middle of the first pair
    assert m is not None
    assert m.index == 1
    with pytest.raises(R.SurrogateSplitError):
        _ = r.last_index
    assert r.exec(s) is None
    assert r.last_index == 0


def test_sticky_continues_inside_a_pair() -> None:
    r = R.compile(HIGH + "|" + LOW, "gy")
    m = r.exec(EMOJI)
    assert m is not None
    assert m[0] == HIGH
    m = r.exec(EMOJI)
    assert m is not None
    assert m[0] == LOW
    with pytest.raises(R.SurrogateSplitError):
        _ = m.index
    assert r.last_index == 1
    assert r.exec(EMOJI) is None
    assert r.last_index == 0


def test_setting_last_index_leaves_the_pair() -> None:
    r = R.compile(HIGH, "g")
    assert r.exec(EMOJI) is not None
    r.last_index = 0
    assert r.last_index == 0
    m = r.exec(EMOJI)
    assert m is not None
    assert m.index == 0


def test_test_and_search_need_no_index_inside_a_pair() -> None:
    r = R.compile(LOW, "g")
    assert r.test(EMOJI)
    assert r.last_index == 1
    with pytest.raises(R.SurrogateSplitError):
        R.compile(LOW).search(EMOJI)


def test_string_results_split_pairs() -> None:
    assert R.compile(HIGH).replace(EMOJI, "x") == "x" + LOW
    assert R.compile(".", "g").match(EMOJI) == [HIGH, LOW]
    assert R.compile("(?=" + LOW + ")").split(EMOJI) == [HIGH, LOW]
    assert R.compile("(?<=" + HIGH + ")", "g").replace(EMOJI + "a", "-") == HIGH + "-" + LOW + "a"
    assert R.compile("[^]", "g").replace("a" + EMOJI + "b", "-") == "----"
    matches = list(R.compile(LOW, "g").match_all(EMOJI + EMOJI))
    assert [m[0] for m in matches] == [LOW, LOW]
    with pytest.raises(R.SurrogateSplitError):
        _ = matches[0].index


def test_u_and_v_match_code_points() -> None:
    for flags in ("u", "v"):
        assert R.compile(LOW, flags).exec(EMOJI) is None
        assert R.compile(HIGH, flags).exec(EMOJI) is None
        assert R.compile("(?<=" + HIGH + ")", flags + "g").replace(EMOJI + "a", "-") == EMOJI + "a"
        assert R.compile("[^]", flags + "g").replace("a" + EMOJI + "b", "-") == "---"
        m = R.compile(HIGH, flags).exec(HIGH + "x")
        assert m is not None
        assert m.span() == (0, 1)
        lone = R.compile("^..$", flags).exec(HIGH + HIGH)
        assert lone is not None


def test_adjacent_lone_surrogates_are_a_pair() -> None:
    # A Python string of two lone surrogates is, as UTF-16, the same string as
    # the character they encode, which is what JavaScript sees.
    pair = HIGH + LOW
    assert len(pair) == 2
    m = R.compile("^.$", "u").exec(pair)
    assert m is not None
    assert m[0] == pair
    assert m.span() == (0, 2)
    assert R.compile("^..$").exec(pair) is not None
    assert R.compile(EMOJI, "u").exec(pair) is not None
    assert R.compile("\\u{1F600}", "u").exec(pair) is not None


def test_a_python_index_inside_a_lone_surrogate_pair_under_u() -> None:
    # last_index 1 is inside the pair; V8 matches from the code point's start.
    pair = HIGH + LOW
    r = R.compile(".", "gu")
    r.last_index = 1
    m = r.exec(pair)
    assert m is not None
    assert m.span() == (0, 2)
    assert r.last_index == 2
    r = R.compile(LOW, "gu")
    r.last_index = 1
    assert r.exec(pair) is None
    assert r.last_index == 0
    r = R.compile(".", "yu")
    r.last_index = 1
    m = r.exec(pair + "x")
    assert m is not None
    assert m[0] == pair


def test_word_boundary_ignores_surrogates() -> None:
    assert R.compile("\\b").exec(EMOJI) is None
    assert R.compile("\\b", "u").exec(EMOJI) is None


def test_repr_of_a_match_inside_a_pair() -> None:
    m = R.compile(LOW).exec(EMOJI)
    assert m is not None
    assert repr(m) == "<pyecma262.Match ['\\ude00'] index=inside a surrogate pair>"
    m = R.compile(HIGH).exec("a" + EMOJI)
    assert m is not None
    assert repr(m) == "<pyecma262.Match ['\\ud83d'] index=1>"
