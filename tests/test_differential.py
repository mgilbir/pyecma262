"""Replays the differential fixture: pyecma262 must give node's answer.

tests/data/difftest.json.gz holds cases recorded by
``tools/difftest/fuzz.py fixture`` together with node's result for each (exec,
match_all, replace and split over the structured corpus and random patterns).
Results are compared in the oracle's rendering, so the indices, captures, group
names and replacement strings all have to agree.

Node has no step budget and pyecma262 does. A case that exceeds the default
budget is run again with a far larger one and must then give node's answer, so
every case is checked for correctness. The cases over the default budget must
also be exactly those in KNOWN_OVER_BUDGET: a new one means the engine got
slower (a memo that stopped working, say), and one that no longer is should be
removed from the list.

Every case also runs a second time with the failure memo switched on from the
first step, so that the memo, which normally only engages on long searches, is
held to the same answers.
"""

from __future__ import annotations

import gzip
import json
import sys
from functools import cache
from pathlib import Path
from typing import Any

import pytest

from pyecma262 import _vm

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools" / "difftest"))

import fuzz

FIXTURE = Path(__file__).parent / "data" / "difftest.json.gz"
CHUNKS = 32
LARGE_BUDGET = 100_000_000

# (op, pattern, flags, input, extra) of the cases whose operation exceeds the
# default step budget. Each is exponential backtracking that the failure memo
# cannot cut short, because the pattern has a backreference.
KNOWN_OVER_BUDGET = {
    # 1,406,532 steps: the split runs a sticky exec at every position, each
    # under 1M steps, and all of them share one budget.
    (
        "s",
        r"(([^a]*|\W{0,2})?)+?((?<!\s{0}))\1",
        "is",
        "c\U0001f44d..\N{GREEK SMALL LETTER FINAL SIGMA}z-\N{COMBINING ENCLOSING KEYCAP}\N{KELVIN SIGN}",
        "-1",
    ),
    # 24,091,268 steps, about three times more per added input character.
    ("x", r"(?:(b?[ab]*?)){2,}?c\b\1", "i", "cacbabbbbbbbbbb", None),
}


@cache
def load() -> dict[str, Any]:
    with gzip.open(FIXTURE, "rt", encoding="utf-8") as f:
        data: dict[str, Any] = json.load(f)
    return data


def check_chunk(chunk: int) -> None:
    cases = load()["cases"]
    failures = []
    over_budget = set()
    for op, pattern, flags, text, extra, expected in cases[chunk::CHUNKS]:
        got = fuzz.ours(op, pattern, flags, text, extra)
        if got == "BUDGET":
            over_budget.add((op, pattern, flags, text, extra))
            got = fuzz.ours(op, pattern, flags, text, extra, step_limit=LARGE_BUDGET)
        if got != expected:
            failures.append(
                f"{op} /{pattern}/{flags} input={text!r} extra={extra!r}\n"
                f"  node: {fuzz.render(expected)}\n  ours: {fuzz.render(got)}"
            )
    assert not failures, f"{len(failures)} disagreements:\n" + "\n".join(failures[:20])
    known = {c for c in KNOWN_OVER_BUDGET if c in in_chunk(chunk)}
    assert over_budget == known, f"new over budget: {over_budget - known}; no longer: {known - over_budget}"


@cache
def in_chunk(chunk: int) -> frozenset[tuple[str, str, str, str, str | None]]:
    return frozenset(tuple(row[:5]) for row in load()["cases"][chunk::CHUNKS])


def test_fixture_is_substantial() -> None:
    data = load()
    assert len(data["cases"]) > 300_000
    assert {row[0] for row in data["cases"]} == {"x", "a", "r", "s"}


def test_known_over_budget_cases_are_in_the_fixture() -> None:
    rows = {tuple(row[:5]) for row in load()["cases"]}
    assert KNOWN_OVER_BUDGET.issubset(rows)


@pytest.mark.parametrize("chunk", range(CHUNKS))
def test_differential(chunk: int) -> None:
    check_chunk(chunk)


@pytest.mark.parametrize("chunk", range(CHUNKS))
def test_differential_memo_always_on(chunk: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_vm, "_MEMO_AFTER", 0)
    check_chunk(chunk)
