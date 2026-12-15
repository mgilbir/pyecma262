"""The public API: RegExp, Match, compile, escape, flags and last_index.

Expected values are what JavaScript gives for the same call; each was checked
against Node.js (V8), and those that test262 also covers agree with it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import pyecma262 as R

EMOJI = "\U0001f600"


# ------------------------------------------------------------------ construction


def test_compile_and_regexp_are_the_same() -> None:
    a = R.compile("a+", "gi")
    b = R.RegExp("a+", "gi")
    assert type(a) is type(b) is R.RegExp
    assert (a.pattern, a.flags) == (b.pattern, b.flags) == ("a+", "gi")


@pytest.mark.parametrize(
    ("flags", "canonical"),
    [("", ""), ("gimsuyd", "dgimsuy"), ("yg", "gy"), ("v", "v"), ("sidm", "dims")],
)
def test_flags_are_canonical(flags: str, canonical: str) -> None:
    assert R.compile("a", flags).flags == canonical


@pytest.mark.parametrize("flags", ["gg", "x", "uv", "G", " g", "g ", "ii"])
def test_bad_flags(flags: str) -> None:
    with pytest.raises(R.RegExpSyntaxError):
        R.compile("a", flags)


def test_flag_properties() -> None:
    r = R.compile("a", "dgimsuy")
    assert (r.has_indices, r.global_, r.ignore_case, r.multiline, r.dot_all, r.unicode, r.sticky) == (True,) * 7
    assert not r.unicode_sets
    assert R.compile("a", "v").unicode_sets
    assert R.compile("a", R.Flags.GLOBAL | R.Flags.STICKY).flags == "gy"
    assert R.compile("a", "gy").flag_set == R.Flags.GLOBAL | R.Flags.STICKY


def test_type_errors() -> None:
    with pytest.raises(TypeError):
        R.compile(b"a")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        R.compile("a").exec(b"a")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        R.compile("a", syntax="strict")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        R.compile("a").replace("a", 3)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        R.compile("a").split("a", "2")  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        R.compile("a").last_index = 1.5  # type: ignore[assignment]
    with pytest.raises(ValueError):
        R.compile("a", step_limit=0)
    with pytest.raises(ValueError):
        R.compile("a", entry_limit=-1)


def test_syntax_error_details() -> None:
    with pytest.raises(R.RegExpSyntaxError) as info:
        R.compile("ab(c")
    assert info.value.position == 2
    assert "unterminated group" in info.value.reason
    assert isinstance(info.value, ValueError)
    with pytest.raises(R.RegExpSyntaxError) as info:
        R.compile(EMOJI + "*)")
    assert info.value.position == 2  # a Python index: the emoji is one character


def test_source_and_repr() -> None:
    assert R.compile("").source == "(?:)"
    assert R.compile("a/b[/]").source == "a\\/b[/]"
    assert R.compile("a\nb").source == "a\\nb"
    assert R.compile("\\/").source == "\\/"
    assert R.compile("a\N{LINE SEPARATOR}").source == "a\\u2028"
    assert repr(R.compile("a", "g")) == "pyecma262.RegExp('a', 'g')"


def test_group_metadata() -> None:
    r = R.compile("(a)(?<x>b)(?:c)(?<y>d)|(?<x>e)")
    assert r.group_count == 4
    assert r.group_names == ["x", "y"]


# ------------------------------------------------------------------ exec / Match


def test_exec_match_object() -> None:
    m = R.compile("(?<word>[a-z]+)(\\d)?").exec("12 abc 3")
    assert m is not None
    assert m[0] == "abc"
    assert m[1] == m["word"] == "abc"
    assert m[2] is None
    assert len(m) == 3
    assert list(m) == ["abc", "abc", None]
    assert m.index == 3
    assert m.input == "12 abc 3"
    assert m.groups == {"word": "abc"}
    assert m.span() == (3, 6)
    assert m.span(2) is None
    assert (m.start(2), m.end(2)) == (-1, -1)
    assert m.span("word") == (3, 6)
    assert m.indices is None  # no d flag
    assert m[-1] is None
    with pytest.raises(IndexError):
        m[3]
    with pytest.raises(KeyError):
        m["nope"]
    with pytest.raises(TypeError):
        m[1.0]  # type: ignore[index]


def test_groups_is_none_without_names() -> None:
    m = R.compile("(a)").exec("a")
    assert m is not None
    assert m.groups is None
    with pytest.raises(KeyError):
        m["a"]


def test_indices_with_d_flag() -> None:
    m = R.compile("a(?<z>b)?(c)", "d").exec("xac")
    assert m is not None
    assert m.indices == [(1, 3), None, (2, 3)]
    assert m.indices_groups == {"z": None}
    m = R.compile("(a)", "d").exec("a")
    assert m is not None
    assert m.indices_groups is None


def test_duplicate_named_groups() -> None:
    r = R.compile("(?<y>\\d{4})-\\d\\d|\\d\\d-(?<y>\\d{4})", "d")
    m = r.exec("12-2024")
    assert m is not None
    assert m.groups == {"y": "2024"}
    assert m["y"] == "2024"
    assert list(m) == ["12-2024", None, "2024"]
    assert m.span("y") == (3, 7)
    assert m.indices_groups == {"y": (3, 7)}
    m = R.compile("(?<a>x)|(?<a>y)|z").exec("z")
    assert m is not None
    assert m.groups == {"a": None}
    assert m.span("a") is None


def test_exec_without_g_ignores_last_index() -> None:
    r = R.compile("a")
    r.last_index = 3
    m = r.exec("aaaa")
    assert m is not None
    assert m.index == 0
    assert r.last_index == 3  # neither read nor written


def test_exec_global_walks_and_resets() -> None:
    r = R.compile("a.", "g")
    seen = []
    while (m := r.exec("a1 a2 a3")) is not None:
        seen.append((m[0], m.index, r.last_index))
    assert seen == [("a1", 0, 2), ("a2", 3, 5), ("a3", 6, 8)]
    assert r.last_index == 0


def test_sticky() -> None:
    r = R.compile("a", "y")
    assert r.exec("ba") is None
    assert r.last_index == 0
    r.last_index = 1
    m = r.exec("ba")
    assert m is not None
    assert m.index == 1
    assert r.last_index == 2
    assert r.exec("ba") is None
    assert r.last_index == 0


def test_last_index_past_the_end_fails_and_resets() -> None:
    r = R.compile("", "g")
    r.last_index = 5
    assert r.exec("abc") is None
    assert r.last_index == 0
    r.last_index = 3
    m = r.exec("abc")
    assert m is not None
    assert m.index == 3


def test_negative_last_index_is_zero() -> None:
    r = R.compile("a", "g")
    r.last_index = -4
    assert r.last_index == 0


def test_test_updates_last_index_like_exec() -> None:
    r = R.compile("a", "g")
    assert r.test("aa")
    assert r.last_index == 1
    assert r.test("aa")
    assert not r.test("aa")
    assert r.last_index == 0


def test_last_index_is_in_python_characters() -> None:
    r = R.compile(".", "gu")
    assert r.exec("x" + EMOJI + "y") is not None
    assert r.exec("x" + EMOJI + "y") is not None
    assert r.last_index == 2  # the emoji is one Python character
    m = r.exec("x" + EMOJI + "y")
    assert m is not None
    assert (m[0], m.index) == ("y", 2)


# ------------------------------------------------------------------ match / match_all / search


def test_match() -> None:
    assert R.compile("\\d+", "g").match("a1b22c333") == ["1", "22", "333"]
    assert R.compile("\\d+", "g").match("abc") is None
    m = R.compile("(\\d)+").match("a12")
    assert isinstance(m, R.Match)
    assert list(m) == ["12", "2"]
    assert R.compile("", "g").match("ab") == ["", "", ""]
    assert R.compile("", "gu").match(EMOJI) == ["", ""]
    assert R.compile("", "g").match(EMOJI) == ["", "", ""]


def test_match_global_resets_last_index() -> None:
    r = R.compile("a", "g")
    r.last_index = 1
    assert r.match("aXa") == ["a", "a"]
    assert r.last_index == 0


def test_match_all() -> None:
    r = R.compile("(?<d>\\d)", "g")
    r.last_index = 2
    found = [(m[0], m.index, m["d"]) for m in r.match_all("1a2b3")]
    assert found == [("2", 2, "2"), ("3", 4, "3")]
    assert r.last_index == 2  # the iterator works on a copy
    assert [m.index for m in R.compile("", "g").match_all("ab")] == [0, 1, 2]
    # Without g, a single match, from 0.
    assert [m[0] for m in R.compile("\\d").match_all("1 2")] == ["1"]


def test_match_all_is_lazy() -> None:
    it = R.compile("a", "g").match_all("aaa")
    assert next(it).index == 0
    assert next(it).index == 1


def test_search() -> None:
    r = R.compile("b", "g")
    r.last_index = 2
    assert r.search("abcb") == 1
    assert r.last_index == 2
    assert R.compile("z").search("abc") == -1
    assert R.compile("b", "y").search("ab") == -1  # sticky searches at 0 only


# ------------------------------------------------------------------ replace


@pytest.mark.parametrize(
    ("pattern", "flags", "text", "replacement", "expected"),
    [
        ("o", "", "foo", "0", "f0o"),
        ("o", "g", "foo", "0", "f00"),
        ("(\\w)(\\w)", "g", "abcd", "$2$1", "badc"),
        ("b", "", "abc", "[$&]", "a[b]c"),
        ("b", "", "abc", "[$`]", "a[a]c"),
        ("b", "", "abc", "[$']", "a[c]c"),
        ("x", "g", "axbx", "[$'|$`]", "a[bx|a]b[|axb]"),
        ("b", "", "abc", "$$", "a$c"),
        ("b", "", "abc", "$", "a$c"),
        ("b", "", "abc", "$x", "a$xc"),
        ("(b)", "", "abc", "$0", "a$0c"),
        ("(b)", "", "abc", "$00", "a$00c"),
        ("(b)", "", "abc", "$01", "abc"),
        ("(b)", "", "abc", "$2", "a$2c"),
        ("(b)", "", "abc", "$10", "ab0c"),  # one group: $1 then a literal 0
        ("(b)", "", "abc", "$11", "ab1c"),
        ("(((((((((((b)))))))))))", "", "abc", "$11", "abc"),
        ("(((((((((((b)))))))))))", "", "abc", "$111", "ab1c"),
        ("(b)?c", "", "ac", "[$1]", "a[]"),
        ("(?<n>b)", "", "abc", "[$<n>]", "a[b]c"),
        ("(?<n>b)", "", "abc", "[$<m>]", "a[]c"),
        ("(?<n>b)", "", "abc", "[$<n]", "a[$<n]c"),
        ("(b)", "", "abc", "[$<n>]", "a[$<n>]c"),  # no named groups: literal
        ("(?<n>b)|(?<n>c)", "g", "abc", "<$<n>>", "a<b><c>"),
        ("", "g", "ab", "-", "-a-b-"),
        ("", "gu", EMOJI, "-", "-" + EMOJI + "-"),
        ("a|", "g", "baab", "[$&]", "[]b[a][a][]b[]"),
        ("z", "g", "abc", "-", "abc"),
    ],
)
def test_replace(pattern: str, flags: str, text: str, replacement: str, expected: str) -> None:
    assert R.compile(pattern, flags).replace(text, replacement) == expected


def test_replace_with_function() -> None:
    calls: list[tuple[str, int, dict[str, str | None] | None]] = []

    def swap(m: R.Match) -> str:
        calls.append((m[0] or "", m.index, m.groups))
        return f"{m[2]}{m[1]}"

    assert R.compile("(\\w)(\\w)", "g").replace("abcd", swap) == "badc"
    assert calls == [("ab", 0, None), ("cd", 2, None)]
    with pytest.raises(TypeError):
        R.compile("a").replace("a", lambda m: 1)  # type: ignore[arg-type,return-value]


def test_replace_function_output_is_not_a_template() -> None:
    assert R.compile("b").replace("abc", lambda m: "$&") == "a$&c"


def test_replace_sticky_and_last_index() -> None:
    r = R.compile("a", "y")
    assert r.replace("ba", "X") == "ba"
    assert r.last_index == 0
    r.last_index = 1
    assert r.replace("ba", "X") == "bX"
    assert r.last_index == 2
    r = R.compile("a", "g")
    r.last_index = 1
    assert r.replace("aa", "X") == "XX"
    assert r.last_index == 0


# ------------------------------------------------------------------ split


@pytest.mark.parametrize(
    ("pattern", "flags", "text", "limit", "expected"),
    [
        (",", "", "a,b,,c", None, ["a", "b", "", "c"]),
        (",", "", "a,b,c", 2, ["a", "b"]),
        (",", "", "a,b,c", 0, []),
        (",", "", "a,b,c", -1, ["a", "b", "c"]),
        (",", "", "a,b,c", 2**32 + 1, ["a"]),  # ToUint32
        ("(,)", "", "a,b", None, ["a", ",", "b"]),
        ("<(\\/)?([^<>]+)>", "", "a<B>c</B>", None, ["a", None, "B", "c", "/", "B", ""]),
        ("", "", "abc", None, ["a", "b", "c"]),
        ("", "", "", None, []),
        ("x", "", "", None, [""]),
        ("a*?", "", "ab", None, ["a", "b"]),
        ("a*", "", "ab", None, ["", "b"]),
        ("", "u", "x" + EMOJI + "y", None, ["x", EMOJI, "y"]),
        ("", "", "x" + EMOJI + "y", None, ["x", "\ud83d", "\ude00", "y"]),
        ("(?:)", "gy", "ab", None, ["a", "b"]),  # g, y and last_index are ignored
        ("b", "", "abc", 1, ["a"]),
        ("(b)", "", "abc", 2, ["a", "b"]),
    ],
)
def test_split(pattern: str, flags: str, text: str, limit: int | None, expected: list[str | None]) -> None:
    assert R.compile(pattern, flags).split(text, limit) == expected


def test_split_ignores_last_index() -> None:
    r = R.compile(",", "y")
    r.last_index = 3
    assert r.split("a,b") == ["a", "b"]
    assert r.last_index == 3


# ------------------------------------------------------------------ escape


def _units_to_str(units: list[int]) -> str:
    return b"".join(u.to_bytes(2, "little") for u in units).decode("utf-16-le", "surrogatepass")


_ESCAPE = json.loads((Path(__file__).parent / "data" / "test262_escape.json").read_text(encoding="utf-8"))


def test_escape_fixture() -> None:
    assert _ESCAPE["meta"]["cases"] == len(_ESCAPE["cases"]) > 300


@pytest.mark.parametrize("case", _ESCAPE["cases"], ids=lambda c: c["file"])
def test_escape_test262(case: dict[str, list[int]]) -> None:
    got = R.escape(_units_to_str(case["input"]))
    want = _units_to_str(case["expected"])
    assert got.encode("utf-16-le", "surrogatepass") == want.encode("utf-16-le", "surrogatepass")


@pytest.mark.parametrize(
    "text",
    ["", "a.b*c", "1st", "_x", "\\", "\t\n", "--", "\ud800", EMOJI, "\ud83d\ude00", "\N{LINE SEPARATOR}", "a b"],
)
def test_escape_round_trips(text: str) -> None:
    """An escaped string matches exactly itself, in every mode."""
    escaped = R.escape(text)
    for flags in ("", "u", "v"):
        if flags and "\ud800" in text:
            continue  # a lone surrogate matches under u/v too, but only as a code point
        r = R.compile(f"^{escaped}$", flags)
        assert r.test(text), (text, escaped, flags)


def test_escape_type_error() -> None:
    with pytest.raises(TypeError):
        R.escape(3)  # type: ignore[arg-type]


def test_unicode_version() -> None:
    assert R.UNICODE_VERSION == "18.0.0"


def test_a_literal_prefix_rules_matches_out_before_matching() -> None:
    # The Python matcher answers "no match" with str.find (RegExp._seek)
    # when the prefix every match begins with is missing, or too late for
    # the shortest match, and the native one skips with memmem. These are
    # the answers themselves, on strings that take the general path (long,
    # or not ASCII).
    r = R.compile(r"ab\d")
    g = R.compile(r"ab\d", "g")
    alpha = "\N{GREEK SMALL LETTER ALPHA}"
    for pad in ["x" * 20000, alpha * 20]:
        n = len(pad)
        found = r.exec(pad + "ab1")
        assert found is not None
        assert found.span() == (n, n + 3)
        assert r.exec(pad + "ab") is None
        assert r.exec(pad + "abx") is None
        assert r.test(pad + "ab1z")
        assert r.search(pad + "ab") == -1
        g.last_index = 1
        found = g.exec("ab1" + pad + "ab2")
        assert found is not None
        assert found[0] == "ab2"
        assert g.last_index == n + 6
        g.last_index = 4
        assert g.exec("ab1" + pad + "ab") is None
        assert g.last_index == 0
