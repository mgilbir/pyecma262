"""The native matcher against the pure-Python one.

The native matcher (``_native``, a Rust port of ``_vm``) must give the same
answers as the Python matcher and charge exactly the same steps, so that a
budget runs out at the same point whichever is installed. Each case runs on
both and the two must agree on the rendered result and on the steps left
after every operation; cases also run under budgets cut to just below and
exactly at what the operation needs, under a tiny entry limit, and with the
failure memo on from the first step.

The other test modules exercise whichever matcher is installed; CI runs them
once with each (``PYECMA262_BACKEND``).
"""

from __future__ import annotations

import itertools
import os
import random
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from semantics_cases import ALL

import pyecma262 as R
from pyecma262 import _bridge, _regexp, _vm
from pyecma262 import _compiler as C

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools" / "difftest"))

import fuzz
from test_differential import load

pytestmark = pytest.mark.skipif(_bridge.native is None, reason="the native matcher is not installed")

CHUNKS = 16
# Every BOUNDARY_EVERY-th fixture case also runs under cut budgets.
BOUNDARY_EVERY = 7
LOOP_CASES = 4000

Case = tuple[str, str, str, str, str | None]


def test_native_is_loaded_when_required() -> None:
    # CI sets PYECMA262_BACKEND=native for the native run, so a build that
    # silently fell back to Python fails here instead of passing everything.
    if os.environ.get("PYECMA262_BACKEND") == "native":
        assert R.BACKEND == "native"
    assert ("python" if _bridge.native is None else "native") == R.BACKEND


@contextmanager
def python_matcher() -> Iterator[None]:
    """RegExps compiled inside run on the Python matcher."""
    saved = _bridge.native
    _bridge.native = None
    try:
        yield
    finally:
        _bridge.native = saved


def run(case: Case, native: bool, steps: int | None = None, entries: int | None = None) -> tuple[str, list[int]]:
    """The rendered result of a case and the steps each budget it drew on
    had left (none when the budget ran out)."""
    op, pattern, flags, text, extra = case
    # Every operation draws its budget from RegExp._budget, except a single
    # native exec, test or search, which computes it inline (RegExp._once):
    # for those, record what the native call returned.
    budgets: list[_vm.Budget | int] = []
    original = _regexp.RegExp._budget
    original_exec = _regexp._native_exec

    def recording(self: _regexp.RegExp, text: _regexp._Text) -> _vm.Budget:
        b = original(self, text)
        budgets.append(b)
        return b

    def recording_exec(*args: object) -> tuple[list[int] | None, int]:
        regs, left = original_exec(*args)
        budgets.append(left)
        return regs, left

    _regexp.RegExp._budget = recording  # type: ignore[method-assign]
    _regexp._native_exec = recording_exec
    try:
        if native:
            got = render(op, pattern, flags, text, extra, steps, entries)
        else:
            with python_matcher():
                got = render(op, pattern, flags, text, extra, steps, entries)
    finally:
        _regexp.RegExp._budget = original  # type: ignore[method-assign]
        _regexp._native_exec = original_exec
    left = [] if got == "BUDGET" else [b if isinstance(b, int) else b.steps for b in budgets]
    return got, left


def render(
    op: str, pattern: str, flags: str, text: str, extra: str | None, steps: int | None, entries: int | None
) -> str:
    try:
        re = R.compile(pattern, flags, step_limit=steps, entry_limit=entries)
    except (R.RegExpSyntaxError, R.RegExpLimitError) as e:
        return type(e).__name__
    assert (re._native is not None) == (_bridge.native is not None)
    try:
        if op == "x":
            prepared = re._text(text)
            regs = re._exec_at(prepared, 0, re._budget(prepared))
            return "N" if regs is None else f"M {regs}"
        if op == "a":
            return f"A {[list(m) for m in re.match_all(text)]}"
        if op == "m":
            return f"G {re.match(text)}"
        if op == "r":
            assert extra is not None
            re.last_index = 0
            return f"R {re.replace(text, extra)!r}"
        assert extra is not None
        limit = int(extra)
        return f"S {re.split(text) if limit < 0 else re.split(text, limit)}"
    except R.StepLimitError:
        return "BUDGET"


def compare(case: Case, boundary: bool) -> list[str]:
    """Disagreements between the two matchers on a case, described."""
    failures = []
    py = run(case, native=False)
    configs: list[tuple[str, int | None, int | None]] = [("default", None, None)]
    if boundary:
        configs.append(("entries=40", None, 40))
        if py[0] != "BUDGET" and py[1]:
            # Budgets around what the operation used: exactly that much, one
            # step less, and half.
            used = run(case, False, 10**12)[1][-1]
            used = 10**12 - used
            configs += [(f"steps={s}", s, None) for s in sorted({max(used - 1, 1), max(used, 1), max(used // 2, 1)})]
    for name, steps, entries in configs:
        want = py if name == "default" else run(case, False, steps, entries)
        got = run(case, True, steps, entries)
        if got != want:
            failures.append(f"{name}: {case}\n  python: {want}\n  native: {got}")
    return failures


def check(cases: list[Case], boundary_every: int) -> None:
    failures = []
    for i, case in enumerate(cases):
        failures += compare(case, boundary=i % boundary_every == 0)
    assert not failures, f"{len(failures)} disagreements:\n" + "\n".join(failures[:20])


def fixture_cases(chunk: int) -> list[Case]:
    return [tuple(row[:5]) for row in load()["cases"][chunk::CHUNKS]]


@pytest.mark.parametrize("memo", [False, True], ids=["memo-default", "memo-always-on"])
@pytest.mark.parametrize("chunk", range(CHUNKS))
def test_fixture(chunk: int, memo: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if memo:
        monkeypatch.setattr(_vm, "_MEMO_AFTER", 0)
    check(fixture_cases(chunk), BOUNDARY_EVERY)


@pytest.mark.parametrize("memo", [False, True], ids=["memo-default", "memo-always-on"])
def test_loop_cases(memo: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if memo:
        monkeypatch.setattr(_vm, "_MEMO_AFTER", 0)
    r = random.Random(20261214)
    check([fuzz.gen_loop_case(r) for _ in range(LOOP_CASES)], 1)


@pytest.mark.parametrize("memo", [False, True], ids=["memo-default", "memo-always-on"])
def test_semantics_cases(memo: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if memo:
        monkeypatch.setattr(_vm, "_MEMO_AFTER", 0)
    cases: list[Case] = []
    for pattern, flags, string, _ in ALL:
        cases += [(op, pattern, flags, string, extra) for op, extra in (("x", None), ("m", None), ("s", "-1"))]
        cases.append(("r", pattern, flags + "g" if "g" not in flags else flags, string, "[$&|$1|$`]"))
    check(cases, 1)


LONG = [
    # Inputs long enough that the native call releases the GIL, in each of
    # the input encodings (ASCII, UTF-16 units, code points, mapped).
    ("r", r"\b\w+\b", "g", "lorem ipsum " * 3000, "<$&>"),
    ("r", r"\p{L}+", "gu", "\N{GREEK SMALL LETTER ALPHA}b\N{CJK UNIFIED IDEOGRAPH-4E00} " * 5000, "[$&]"),
    ("s", r"[\u{1F600}-\u{1F64F}]", "u", "ab\N{GRINNING FACE}" * 6000, "-1"),
    ("a", r"\ud83d", "", "x\N{GRINNING FACE}" * 9000, None),
    ("a", r".", "u", "\ud83dx\N{GRINNING FACE}" * 6000, None),
    ("x", r"(a+)+b", "", "a" * 40000, None),
    ("x", r"(?:a*)*b", "", "a" * 40000, None),
    ("m", "(?:x|\N{GRINNING FACE})", "gu", "x\N{GRINNING FACE}\udc00" * 6000, None),
]


@pytest.mark.parametrize("memo", [False, True], ids=["memo-default", "memo-always-on"])
@pytest.mark.parametrize("case", LONG, ids=[f"{c[0]}/{c[1]}/{c[2]}" for c in LONG])
def test_long_inputs(case: Case, memo: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    if memo:
        monkeypatch.setattr(_vm, "_MEMO_AFTER", 0)
    check([case], 1)


def test_input_rejects_bad_data() -> None:
    native = _bridge.native
    with pytest.raises(ValueError, match="width"):
        native.Input(b"abc", 3)
    with pytest.raises(ValueError, match="multiple"):
        native.Input(b"abc", 2)
    with pytest.raises(ValueError, match="out of range"):
        native.Input((0x110000).to_bytes(4, "little"), 4)
    assert len(native.Input("\N{GRINNING FACE}".encode("utf-32-le"), 4)) == 1


def program(ops: list[list[int]], **kw: object) -> object:
    """A native Program from hand-written instructions (see _bridge.to_native)."""
    args: dict[str, object] = {
        "matchers": [[(97, 97)]],
        "tables": [],
        "tries": [],
        "memo_info": [None] * len(ops),
        "first": None,
        "min_length": 0,
        "nregs": 4,
        "ncap": 2,
        "has_backrefs": False,
    }
    args.update(kw)
    return _bridge.native.Program(ops, *args.values())


def test_program_accepts_a_valid_one() -> None:
    prog = program([[C.SAVE, 0], [C.STAR, 0, 1, -1, 1, 0], [C.SAVE, 1], [C.MATCH]])
    regs, _ = _bridge.native.exec(prog, _bridge.native.Input(b"xaab", 1), 0, False, 1000, 1000, 0)
    assert regs == [1, 3]


@pytest.mark.parametrize(
    ("ops", "kw", "reason"),
    [
        ([[C.JMP, 5], [C.MATCH]], {}, "program counter"),
        ([[C.JMP, -1], [C.MATCH]], {}, "program counter"),
        ([[C.SPLIT, 1], [C.MATCH]], {}, "missing operand"),
        ([[C.SAVE, 4], [C.MATCH]], {}, "register"),
        ([[C.SET, 1], [C.MATCH]], {}, "matcher"),
        ([[C.STAR, 0, -1, -1, 1, 0], [C.MATCH]], {}, "repetition bounds"),
        ([[C.STAR, 0, 3, 2, 1, 0], [C.MATCH]], {}, "repetition bounds"),
        ([[C.STAR, 0, 0, -1, 2, 0], [C.MATCH]], {}, "boolean operand"),
        ([[C.LOOP, 0, 0, -2, 1, 1], [C.MATCH]], {}, "repetition bounds"),
        ([[C.LOOP_END, 0, 1, -1, 0], [C.MATCH]], {}, "repetition bounds"),
        ([[C.RESET, 2, 9], [C.MATCH]], {}, "register range"),
        ([[C.BACKREF, -1, 1], [C.MATCH]], {}, "group"),
        ([[C.BACKREF, 0, 0], [C.MATCH]], {}, "table"),
        ([[C.STRINGS, 0, 0, 0, -1], [C.MATCH]], {}, "trie"),
        ([[C.LOOK, 0, 1], [C.MATCH]], {}, "lookaround end"),
        ([[C.CHAR, 97]], {}, "program ends without MATCH"),
        ([[99], [C.MATCH]], {}, "opcode"),
        ([[C.MATCH]], {"memo_info": []}, "sizes"),
        ([[C.MATCH]], {"first": 1}, "first matcher"),
        ([[C.MATCH]], {"ncap": 6}, "sizes"),
        ([[C.MATCH]], {"memo_info": [[(4, 0, False, -1)]]}, "memo register"),
        ([[C.MATCH]], {"memo_info": [[(0, 0, False, 4)]]}, "memo register"),
        ([[C.MATCH]], {"matchers": [[(5, 3)]]}, "matcher range out of order"),
        ([[C.MATCH]], {"matchers": [[(1, 5), (5, 9)]]}, "matcher ranges overlap"),
    ],
)
def test_program_rejects_a_malformed_one(ops: list[list[int]], kw: dict[str, object], reason: str) -> None:
    with pytest.raises(ValueError, match=f"^(invalid native program: )?{reason}$"):
        program(ops, **kw)


def test_a_program_that_breaks_an_invariant_raises() -> None:
    # Validation cannot see every invariant of a program; the matcher reports
    # one it finds broken as an internal error rather than panicking.
    prog = program([[C.LOOK_END], [C.MATCH]])
    with pytest.raises(RuntimeError, match="pyecma262 internal error"):
        _bridge.native.exec(prog, _bridge.native.Input(b"a", 1), 0, False, 1000, 1000, 0)


def matches_until_budget(pattern: str, flags: str, text: str, steps: int) -> tuple[list[list[str | None]], bool]:
    """The matches match_all yields before it stops, and whether it stopped
    because the budget ran out."""
    got: list[list[str | None]] = []
    try:
        for m in R.compile(pattern, flags, step_limit=steps).match_all(text):
            got.append(list(m))
    except R.StepLimitError:
        return got, True
    return got, False


@pytest.mark.parametrize("steps", [50, 1000, 5000, 20000, 81920, 10**7])
@pytest.mark.parametrize(
    ("pattern", "flags", "text"),
    [
        ("a(b)?", "g", "ab" * 3000),
        ("x*", "g", "xyxx" * 2000),
        ("(?:a|b)+?c", "gy", "abc" * 3000),
        ("\N{GRINNING FACE}|.", "gu", "x\N{GRINNING FACE}" * 3000),
    ],
)
def test_match_all_yields_the_matches_before_the_budget_runs_out(
    pattern: str, flags: str, text: str, steps: int
) -> None:
    # The native matcher finds matches in batches, ahead of the consumer; it
    # must still yield every match found before the budget ran out, and only
    # then raise, as the Python matcher (one match at a time) does.
    native = matches_until_budget(pattern, flags, text, steps)
    with python_matcher():
        python = matches_until_budget(pattern, flags, text, steps)
    assert native == python


def test_match_all_stops_early_without_running_out() -> None:
    # A consumer that stops before the budget would run out sees no error.
    it = R.compile("a", "g", step_limit=200).match_all("a" * 10000)
    assert [m[0] for m in itertools.islice(it, 20)] == ["a"] * 20


NEAR_MISSES = [
    # Patterns that begin with a literal (in a group, too: the program then
    # starts with SAVEs), over inputs full of starts that almost match. The
    # matchers skip to the next occurrence of the literal without charging a
    # step, so if one of them skipped less than the other, as a matcher that
    # found a shorter prefix would, the step counts would differ.
    ("x", "java(script)?", "", "jav ja j " * 50 + "javascript"),
    ("x", "(ab)(cd)?e", "", "abd ab a " * 50 + "abcde"),
    ("x", "(?:ab)c", "", "abab" * 50 + "abc"),
    ("a", "abc", "g", "ababcab" * 60),
    (
        "x",
        "\N{GREEK SMALL LETTER ALPHA}\N{GREEK SMALL LETTER BETA}x",
        "",
        "\N{GREEK SMALL LETTER ALPHA}" * 300 + "\N{GREEK SMALL LETTER ALPHA}\N{GREEK SMALL LETTER BETA}x",
    ),
    ("x", "(\N{GRINNING FACE}a)b", "u", "\N{GRINNING FACE}" * 200 + "\N{GRINNING FACE}ab"),
    ("r", "ab", "g", "aab" * 100 + "\N{GREEK SMALL LETTER ALPHA}", "[$&]"),
    ("s", "ab", "", "aab" * 100 + "\N{GRINNING FACE}", "-1"),
]


@pytest.mark.parametrize("case", NEAR_MISSES, ids=[f"{c[0]}/{c[1]}/{c[2]}" for c in NEAR_MISSES])
def test_literal_prefixes(case: tuple[str, ...]) -> None:
    full: Case = (case[0], case[1], case[2], case[3], case[4] if len(case) > 4 else None)
    assert R.compile(full[1], full[2])._program.prefix, "the case must exercise a literal prefix"
    check([full], 1)
