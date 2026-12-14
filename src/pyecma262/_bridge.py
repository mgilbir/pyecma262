"""Hands compiled programs and strings to the native matcher (``_native``).

The native matcher is a Rust port of ``_vm``: it runs the same ``Program``,
flattened here into integer lists, and must give the same results and charge
the same steps. ``PYECMA262_BACKEND`` chooses the matcher: ``native`` requires
the native one, ``python`` forces the pure-Python one, and unset (or empty)
uses the native one when it is installed.
"""

from __future__ import annotations

import os
from typing import Any

from . import _compiler as C

_choice = os.environ.get("PYECMA262_BACKEND", "")
if _choice not in ("", "native", "python"):
    raise ImportError(f"PYECMA262_BACKEND must be 'native', 'python' or empty, not {_choice!r}")

native: Any = None
if _choice != "python":
    try:
        from . import _native as native
    except ImportError as e:
        if _choice == "native":
            raise ImportError("PYECMA262_BACKEND is 'native' but the native matcher is not installed") from e
        native = None

BACKEND = "python" if native is None else "native"
"""Which matcher runs: ``"native"`` (the Rust extension) or ``"python"``."""

_TOP = 0x10FFFF

# Tables shared by many programs (the canonicalization tables are cached),
# converted once. The table itself is kept so that its id stays unique.
_table_cache: dict[int, tuple[object, list[tuple[int, int]]]] = {}


def _ranges_of_set(members: frozenset[int]) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for c in sorted(members):
        if out and out[-1][1] == c - 1:
            out[-1] = (out[-1][0], c)
        else:
            out.append((c, c))
    return out


def _complement(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    out = []
    nxt = 0
    for lo, hi in ranges:
        if lo > nxt:
            out.append((nxt, lo - 1))
        nxt = hi + 1
    if nxt <= _TOP:
        out.append((nxt, _TOP))
    return out


def _matcher_ranges(kind: int, data: Any) -> list[tuple[int, int]]:
    if kind == C.M_ANY:
        return [(0, _TOP)]
    if kind == C.M_CHAR:
        return [(data, data)]
    if kind == C.M_SET:
        return _ranges_of_set(data)
    if kind == C.M_NSET:
        return _complement(_ranges_of_set(data))
    _table, starts, ends = data
    return list(zip(starts, ends, strict=True))


def _trie_strings(trie: dict[int, Any]) -> list[list[int]]:
    """The key sequences of a trie that end a string, without recursion."""
    out: list[list[int]] = []
    pending: list[tuple[dict[int, Any], list[int]]] = [(trie, [])]
    while pending:
        node, path = pending.pop()
        for key, child in node.items():
            if key == C.TRIE_END:
                out.append(path)
            else:
                pending.append((child, [*path, key]))
    return out


class _Builder:
    def __init__(self) -> None:
        self.matchers: list[list[tuple[int, int]]] = []
        self.matcher_index: dict[tuple[int, int], int] = {}
        self.tables: list[list[tuple[int, int]]] = []
        self.table_index: dict[int, int] = {}
        self.tries: list[list[list[int]]] = []

    def matcher(self, kind: int, data: Any) -> int:
        key = (kind, id(data))
        i = self.matcher_index.get(key)
        if i is None:
            i = self.matcher_index[key] = len(self.matchers)
            self.matchers.append(_matcher_ranges(kind, data))
        return i

    def table(self, table: dict[int, int] | None) -> int:
        if table is None:
            return -1
        i = self.table_index.get(id(table))
        if i is None:
            cached = _table_cache.get(id(table))
            if cached is None or cached[0] is not table:
                cached = _table_cache[id(table)] = (table, sorted(table.items()))
            i = self.table_index[id(table)] = len(self.tables)
            self.tables.append(cached[1])
        return i


_SET_KINDS = {
    C.SET: C.M_SET,
    C.SET_B: C.M_SET,
    C.NSET: C.M_NSET,
    C.NSET_B: C.M_NSET,
    C.RANGES: C.M_RANGES,
    C.RANGES_B: C.M_RANGES,
}


def to_native(prog: C.Program) -> Any:
    """The native form of a compiled program."""
    b = _Builder()
    ops: list[list[int]] = []
    for pc, op in enumerate(prog.ops):
        a1, a2, a3 = prog.a1[pc], prog.a2[pc], prog.a3[pc]
        if op in (C.MATCH, C.ANY, C.ANY_B, C.BOL, C.MBOL, C.EOL, C.MEOL, C.LOOK_END):
            ops.append([op])
        elif op in (C.CHAR, C.CHAR_B, C.JMP, C.SAVE, C.LOOP_INIT):
            ops.append([op, a1])
        elif op in _SET_KINDS:
            ops.append([op, b.matcher(_SET_KINDS[op], a1)])
        elif op == C.SPLIT:
            ops.append([op, a1, a2])
        elif op == C.STAR:
            kind, data = a1
            lo, hi = a2
            greedy, backward = a3
            ops.append([op, b.matcher(kind, data), lo, hi, int(greedy), int(backward)])
        elif op == C.LOOP:
            r, lo, hi, greedy, exit_pc = a1
            ops.append([op, r, lo, hi, int(greedy), exit_pc])
        elif op == C.LOOP_ITER:
            mark, s0, s1 = a1
            ops.append([op, mark, s0, s1])
        elif op == C.LOOP_END:
            r, mark, lo, head = a1
            ops.append([op, r, mark, lo, head])
        elif op in (C.WORDB, C.NWORDB):
            ops.append([op, b.matcher(C.M_SET, a1)])
        elif op == C.LOOK:
            ops.append([op, int(a1), a2])
        elif op in (C.BACKREF, C.BACKREF_B):
            ops.append([op, b.table(a2), *a1])
        elif op in (C.STRINGS, C.STRINGS_B):
            trie, (kind, data), has_empty, fold = a1
            b.tries.append(_trie_strings(trie))
            ops.append([op, len(b.tries) - 1, b.matcher(kind, data), int(has_empty), b.table(fold)])
        elif op == C.RESET:
            ops.append([op, a1, a2])
        else:
            raise AssertionError(f"pyecma262 internal error: no native form for opcode {op}")
    first = None if prog.first is None else b.matcher(*prog.first)
    memo_info = [None if info is None else list(info) for info in prog.memo_info]
    return native.Program(
        ops,
        b.matchers,
        b.tables,
        b.tries,
        memo_info,
        first,
        prog.min_length,
        prog.nregs,
        2 * (prog.group_count + 1),
        prog.has_backrefs,
    )
