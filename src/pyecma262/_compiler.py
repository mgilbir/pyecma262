"""Compiles a parsed pattern into a program for the backtracking VM (``_vm``).

Every walk over the AST here uses an explicit work stack, never recursion.

Quantifiers are compiled to loops with a counter register rather than unrolled,
so ``a{1000000}`` costs a handful of instructions and the program is linear in
the size of the pattern. Lookbehind bodies are compiled backwards: their items
in reverse order, with opcodes that read the character before the position, as
the specification's ``direction`` = backward does.

Registers: slots ``2g`` and ``2g + 1`` hold the start and end of group ``g``
(-1 when undefined; group 0 is the whole match), then one counter and one
mark (the position where the current iteration began) per counted loop.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from . import _ast as A
from . import _unicode as U

# Opcodes. The VM tests them roughly in order of frequency.
MATCH = 0
CHAR = 1
CHAR_B = 2
SET = 3  # frozenset of members
SET_B = 4
NSET = 5  # frozenset of non-members
NSET_B = 6
RANGES = 7  # (ascii table, starts, ends)
RANGES_B = 8
ANY = 9
ANY_B = 10
SPLIT = 11  # a1: preferred pc, a2: alternative pc
JMP = 12
SAVE = 13
STAR = 14  # a1: matcher, a2: (min, max), a3: (greedy, backward)
LOOP = 15  # a1: (counter, min, max, greedy, exit pc)
LOOP_ITER = 16  # a1: (mark, first slot, last slot)
LOOP_END = 17  # a1: (counter, mark, min, head pc)
LOOP_INIT = 18  # a1: counter
BOL = 19
MBOL = 20
EOL = 21
MEOL = 22
WORDB = 23  # a1: frozenset of word characters
NWORDB = 24
LOOK = 25  # a1: negated, a2: pc after the matching LOOK_END
LOOK_END = 26
BACKREF = 27  # a1: groups, a2: canonicalize table or None
BACKREF_B = 28
STRINGS = 29  # a1: (trie, matcher, has_empty, fold table or None)
STRINGS_B = 30
RESET = 31  # a1: first slot, a2: last slot (inclusive)

OPCODE_NAMES = {
    v: k for k, v in dict(globals()).items() if k.isupper() and isinstance(v, int) and k not in ("SMALL_SET",)
}

# Matcher kinds for STAR and STRINGS.
M_ANY = 0
M_CHAR = 1
M_SET = 2
M_NSET = 3
M_RANGES = 4

SMALL_SET = 64
"""Sets with at most this many members (or non-members) are frozensets."""

TRIE_END = -1
"""Key in a trie node marking the end of a string."""

LINE_TERMINATORS = frozenset((0x0A, 0x0D, 0x2028, 0x2029))


class Program:
    """A compiled pattern."""

    __slots__ = (
        "a1",
        "a2",
        "a3",
        "first",
        "group_count",
        "group_names",
        "has_backrefs",
        "memo_info",
        "min_length",
        "nregs",
        "ops",
        "prefix",
        "prefix_str",
    )

    def __init__(self) -> None:
        self.ops: list[int] = []
        # Operands; what each holds depends on the opcode (see the table above).
        self.a1: list[Any] = []
        self.a2: list[Any] = []
        self.a3: list[Any] = []
        self.group_count = 0
        self.group_names: list[str | None] = []
        self.nregs = 0
        self.has_backrefs = False
        # For each choice point outside lookarounds, what of the registers the
        # rest of the match depends on (see _vm); None elsewhere.
        self.memo_info: list[tuple[tuple[int, int, bool, int], ...] | None] = []
        # A matcher every match must begin with, or None.
        self.first: tuple[int, Any] | None = None
        # Characters every match must begin with, in order (possibly none),
        # and the same as a string, for str.find.
        self.prefix: tuple[int, ...] = ()
        self.prefix_str = ""
        # No match is shorter than this many characters (in the matcher's
        # index space), so no match starts within that distance of the end.
        self.min_length = 0

    def emit(self, op: int, a1: object = None, a2: object = None, a3: object = None) -> int:
        pc = len(self.ops)
        self.ops.append(op)
        self.a1.append(a1)
        self.a2.append(a2)
        self.a3.append(a3)
        self.memo_info.append(None)
        return pc

    def dump(self) -> str:
        lines = []
        for pc, op in enumerate(self.ops):
            lines.append(
                f"{pc:4} {OPCODE_NAMES.get(op, op):10} {self.a1[pc]!r:.60} {self.a2[pc]!r:.40} {self.a3[pc]!r:.40}"
            )
        return "\n".join(lines)


def matcher_for(ranges: U.Ranges, top: int) -> tuple[int, Any]:
    """The cheapest test for membership in ``ranges`` (within ``0..top``)."""
    if not ranges:
        return M_SET, frozenset()
    if ranges == [(0, top)]:
        return M_ANY, None
    size = sum(hi - lo + 1 for lo, hi in ranges)
    if size == 1:
        return M_CHAR, ranges[0][0]
    if size <= SMALL_SET:
        return M_SET, frozenset(cp for lo, hi in ranges for cp in range(lo, hi + 1))
    comp = U.complement(ranges, top)
    if sum(hi - lo + 1 for lo, hi in comp) <= SMALL_SET:
        return M_NSET, frozenset(cp for lo, hi in comp for cp in range(lo, hi + 1))
    table = bytes(1 if U.contains(([lo for lo, _ in ranges], [hi for _, hi in ranges]), c) else 0 for c in range(128))
    return M_RANGES, (table, [lo for lo, _ in ranges], [hi for _, hi in ranges])


_SINGLE_OPS = {
    M_ANY: (ANY, ANY_B),
    M_CHAR: (CHAR, CHAR_B),
    M_SET: (SET, SET_B),
    M_NSET: (NSET, NSET_B),
    M_RANGES: (RANGES, RANGES_B),
}


def _nullable_and_captures(root: A.Node) -> tuple[dict[int, bool], dict[int, bool]]:
    """For every node (by id): whether it can match the empty string, and
    whether it contains a capturing group. Computed bottom-up, iteratively."""
    nullable: dict[int, bool] = {}
    captures: dict[int, bool] = {}
    stack: list[tuple[A.Node, bool]] = [(root, False)]
    while stack:
        node, done = stack.pop()
        kids = _children(node)
        if not done and kids:
            stack.append((node, True))
            stack.extend((k, False) for k in kids)
            continue
        t = type(node)
        if t is A.Seq:
            nullable[id(node)] = all(nullable[id(k)] for k in kids)
        elif t is A.Alt:
            nullable[id(node)] = any(nullable[id(k)] for k in kids)
        elif t is A.Group:
            nullable[id(node)] = nullable[id(kids[0])]
        elif t is A.Quant:
            assert isinstance(node, A.Quant)
            nullable[id(node)] = node.min == 0 or nullable[id(kids[0])]
        elif t is A.ClassStrings:
            assert isinstance(node, A.ClassStrings)
            nullable[id(node)] = node.has_empty
        elif t in (A.Char, A.CharSet, A.Dot):
            nullable[id(node)] = False
        else:  # assertions, lookarounds, backreferences
            nullable[id(node)] = True
        captures[id(node)] = t is A.Group or any(captures[id(k)] for k in kids)
    return nullable, captures


def _literal_prefix(prog: Program) -> tuple[int, ...]:
    """The characters every match begins with: the CHAR instructions that
    start the program, past any SAVEs. Every match attempt runs them first
    and in order, with no choice point before them."""
    ops = prog.ops
    pc = 0
    while ops[pc] == SAVE:
        pc += 1
    out = []
    while ops[pc] == CHAR:
        out.append(prog.a1[pc])
        pc += 1
    return tuple(out)


def _min_length(root: A.Node) -> int:
    """A lower bound on the length of any match of ``root``, in characters.

    Exact except that lookarounds, assertions and backreferences count as
    empty (they may consume nothing). Computed bottom-up, iteratively."""
    length: dict[int, int] = {}
    stack: list[tuple[A.Node, bool]] = [(root, False)]
    while stack:
        node, done = stack.pop()
        t = type(node)
        kids = [] if t is A.Look else _children(node)
        if not done and kids:
            stack.append((node, True))
            stack.extend((k, False) for k in kids)
            continue
        if t is A.Seq:
            length[id(node)] = sum(length[id(k)] for k in kids)
        elif t is A.Alt:
            length[id(node)] = min(length[id(k)] for k in kids)
        elif t is A.Group:
            length[id(node)] = length[id(kids[0])]
        elif t is A.Quant:
            assert isinstance(node, A.Quant)
            length[id(node)] = node.min * length[id(kids[0])]
        elif t is A.ClassStrings:
            assert isinstance(node, A.ClassStrings)
            if node.has_empty:
                length[id(node)] = 0
            elif node.ranges or not node.strings:
                length[id(node)] = 1
            else:
                length[id(node)] = min(len(x) for x in node.strings)
        elif t in (A.Char, A.CharSet, A.Dot):
            length[id(node)] = 1
        else:  # assertions, lookarounds, backreferences
            length[id(node)] = 0
    return length[id(root)]


def _children(node: A.Node) -> list[A.Node]:
    t = type(node)
    if t is A.Seq:
        return node.items  # type: ignore[attr-defined,no-any-return]
    if t is A.Alt:
        return node.alternatives  # type: ignore[attr-defined,no-any-return]
    if t in (A.Group, A.Quant, A.Look):
        return [node.body]  # type: ignore[attr-defined]
    return []


class _Compiler:
    def __init__(self, pattern: A.Pattern, unicode_mode: bool) -> None:
        self.pattern = pattern
        self.unicode_mode = unicode_mode
        self.top = U.MAX_CODE_POINT if unicode_mode else 0xFFFF
        self.prog = Program()
        self.prog.group_count = pattern.group_count
        self.prog.group_names = pattern.group_names
        self.nregs = 2 * (pattern.group_count + 1)
        self.nullable, self.has_captures = _nullable_and_captures(pattern.body)
        self.look_depth = 0
        self.loops: list[tuple[int, int, bool, int]] = []  # active counted loops
        self.matchers: dict[tuple[tuple[int, int], ...], tuple[int, Any]] = {}

    def matcher(self, ranges: U.Ranges) -> tuple[int, Any]:
        key = tuple(ranges)
        m = self.matchers.get(key)
        if m is None:
            m = self.matchers[key] = matcher_for(ranges, self.top)
        return m

    def ranges_of(self, node: A.Node) -> U.Ranges | None:
        """The set a single-character node matches, or None for other nodes."""
        t = type(node)
        if t is A.Char:
            assert isinstance(node, A.Char)
            r = [(node.cp, node.cp)]
            return U.close_over_case(r, self.unicode_mode) if node.ignore_case else r
        if t is A.CharSet:
            assert isinstance(node, A.CharSet)
            return node.ranges
        if t is A.Dot:
            assert isinstance(node, A.Dot)
            if node.dot_all:
                return [(0, self.top)]
            return U.complement([(0x0A, 0x0A), (0x0D, 0x0D), (0x2028, 0x2029)], self.top)
        return None

    def choice_point(self, pc: int, extra: tuple[int, int, bool, int] | None = None) -> None:
        if self.look_depth:
            return
        loops = tuple(self.loops)
        if extra is not None:
            loops = (*loops, extra)
        self.prog.memo_info[pc] = loops

    def compile(self) -> Program:
        prog = self.prog
        work: list[tuple[A.Node, bool] | Callable[[], None]] = [(self.pattern.body, False)]
        while work:
            item = work.pop()
            if callable(item):
                item()
                continue
            node, backward = item
            self.node(node, backward, work)
        prog.emit(MATCH)
        prog.nregs = self.nregs
        prog.first = self.first_matcher()
        prog.min_length = _min_length(self.pattern.body)
        prog.prefix = _literal_prefix(prog)
        prog.prefix_str = "".join(map(chr, prog.prefix))
        assert len(prog.prefix) <= prog.min_length
        return prog

    def node(self, node: A.Node, backward: bool, work: list[tuple[A.Node, bool] | Callable[[], None]]) -> None:
        prog = self.prog
        t = type(node)
        ranges = self.ranges_of(node)
        if ranges is not None:
            kind, data = self.matcher(ranges)
            prog.emit(_SINGLE_OPS[kind][backward], data)
            return
        if t is A.Seq:
            assert isinstance(node, A.Seq)
            items = node.items if backward else list(reversed(node.items))
            work.extend((k, backward) for k in items)
            return
        if t is A.Alt:
            assert isinstance(node, A.Alt)
            self.alternation(node.alternatives, backward, work)
            return
        if t is A.Group:
            assert isinstance(node, A.Group)
            first, second = 2 * node.index, 2 * node.index + 1
            if backward:
                first, second = second, first
            prog.emit(SAVE, first)
            work.append(lambda: (prog.emit(SAVE, second), None)[1])
            work.append((node.body, backward))
            return
        if t is A.Assertion:
            assert isinstance(node, A.Assertion)
            k = node.kind
            if k == A.Assertion.START:
                prog.emit(MBOL if node.multiline else BOL)
            elif k == A.Assertion.END:
                prog.emit(MEOL if node.multiline else EOL)
            else:
                assert node.word is not None
                word = frozenset(cp for lo, hi in node.word for cp in range(lo, hi + 1))
                prog.emit(WORDB if k == A.Assertion.WORD else NWORDB, word)
            return
        if t is A.Look:
            assert isinstance(node, A.Look)
            look_pc = prog.emit(LOOK, node.negated, None)
            self.look_depth += 1

            def finish_look() -> None:
                prog.emit(LOOK_END)
                prog.a2[look_pc] = len(prog.ops)
                self.look_depth -= 1

            work.append(finish_look)
            work.append((node.body, node.behind))
            return
        if t is A.Backref:
            assert isinstance(node, A.Backref)
            prog.has_backrefs = True
            table = U.canonicalize_table(self.unicode_mode) if node.ignore_case else None
            prog.emit(BACKREF_B if backward else BACKREF, node.groups, table)
            return
        if t is A.ClassStrings:
            assert isinstance(node, A.ClassStrings)
            self.class_strings(node, backward)
            return
        if t is A.Quant:
            assert isinstance(node, A.Quant)
            self.quantifier(node, backward, work)
            return
        raise AssertionError(f"unknown node {node!r}")

    def alternation(
        self, alts: list[A.Node], backward: bool, work: list[tuple[A.Node, bool] | Callable[[], None]]
    ) -> None:
        prog = self.prog
        jumps: list[int] = []
        tasks: list[tuple[A.Node, bool] | Callable[[], None]] = []

        def make_split() -> Callable[[], None]:
            def f() -> None:
                pc = prog.emit(SPLIT, None, None)
                prog.a1[pc] = pc + 1
                self.choice_point(pc)
                splits.append(pc)

            return f

        def make_jump() -> Callable[[], None]:
            def f() -> None:
                jumps.append(prog.emit(JMP, None))
                prog.a2[splits[-1]] = len(prog.ops)

            return f

        def finish() -> None:
            end = len(prog.ops)
            for j in jumps:
                prog.a1[j] = end

        splits: list[int] = []
        for i, alt in enumerate(alts):
            if i < len(alts) - 1:
                tasks.append(make_split())
                tasks.append((alt, backward))
                tasks.append(make_jump())
            else:
                tasks.append((alt, backward))
        tasks.append(finish)
        work.extend(reversed(tasks))

    def class_strings(self, node: A.ClassStrings, backward: bool) -> None:
        trie: dict[int, object] = {}
        for s in node.strings:
            cur = trie
            for cp in reversed(s) if backward else s:
                nxt = cur.get(cp)
                if nxt is None:
                    nxt = cur[cp] = {}
                cur = nxt  # type: ignore[assignment]
            cur[TRIE_END] = True
        fold = U.canonicalize_table(True) if node.ignore_case else None
        self.prog.emit(STRINGS_B if backward else STRINGS, (trie, self.matcher(node.ranges), node.has_empty, fold))

    def quantifier(self, node: A.Quant, backward: bool, work: list[tuple[A.Node, bool] | Callable[[], None]]) -> None:
        prog = self.prog
        lo, hi = node.min, node.max
        body = node.body
        if hi == 0:
            return  # matches the empty string; the body never runs
        ranges = self.ranges_of(body)
        if ranges is not None:
            pc = prog.emit(STAR, self.matcher(ranges), (lo, -1 if hi is None else hi), (node.greedy, backward))
            self.choice_point(pc)
            return
        nullable = self.nullable[id(body)]
        caps = node.first_group <= node.last_group
        if not nullable and lo <= 1 and hi in (1, None):
            self.simple_loop(node, backward, work, caps)
            return
        # The general loop: a counter, an empty check, captures reset each time.
        counter = self.nregs
        mark = self.nregs + 1
        self.nregs += 2
        info = (counter, lo, hi is not None, mark)
        prog.emit(LOOP_INIT, counter)
        head = prog.emit(LOOP, None)
        self.choice_point(head, (counter, lo, hi is not None, -1))
        first_slot = 2 * node.first_group if caps else 0
        last_slot = 2 * node.last_group + 1 if caps else -1
        prog.emit(LOOP_ITER, (mark, first_slot, last_slot))
        self.loops.append(info)

        def finish() -> None:
            self.loops.pop()
            prog.emit(LOOP_END, (counter, mark, lo, head))
            prog.a1[head] = (counter, lo, -1 if hi is None else hi, node.greedy, len(prog.ops))

        work.append(finish)
        work.append((body, backward))

    def simple_loop(
        self, node: A.Quant, backward: bool, work: list[tuple[A.Node, bool] | Callable[[], None]], caps: bool
    ) -> None:
        """``x?``, ``x*`` and ``x+`` for a body that cannot match empty: no
        counter and no empty check are needed (each iteration makes progress)."""
        prog = self.prog
        lo, hi = node.min, node.max
        first_slot = 2 * node.first_group
        last_slot = 2 * node.last_group + 1
        greedy = node.greedy
        if lo == 1:
            # L: [RESET] body; SPLIT L, next   (x+; with max 1 it is just x)
            start = len(prog.ops)
            if hi == 1:
                work.append((node.body, backward))
                return
            if caps:
                prog.emit(RESET, first_slot, last_slot)

            def finish_plus() -> None:
                pc = prog.emit(SPLIT, None, None)
                nxt = pc + 1
                prog.a1[pc], prog.a2[pc] = (start, nxt) if greedy else (nxt, start)
                self.choice_point(pc)

            work.append(finish_plus)
            work.append((node.body, backward))
            return
        # L: SPLIT body, exit; body; [JMP L]; exit   (x? and x*)
        split = prog.emit(SPLIT, None, None)
        self.choice_point(split)
        if caps and hi is None:
            prog.emit(RESET, first_slot, last_slot)

        def finish_star() -> None:
            if hi is None:
                prog.emit(JMP, split)
            exit_pc = len(prog.ops)
            prog.a1[split], prog.a2[split] = (split + 1, exit_pc) if greedy else (exit_pc, split + 1)

        work.append(finish_star)
        work.append((node.body, backward))

    def first_matcher(self) -> tuple[int, Any] | None:
        """A matcher that every match's first character satisfies, if one
        exists: lets the search skip start positions without running the VM."""
        ranges = self.first_set(self.pattern.body)
        if ranges is None:
            return None
        kind, data = matcher_for(ranges, self.top)
        return None if kind == M_ANY else (kind, data)

    def first_set(self, root: A.Node) -> U.Ranges | None:
        """The union of the first characters of a pattern, or None if a match
        can be empty or begin with anything this analysis does not follow."""
        acc: list[tuple[int, int]] = []
        # Each entry is a sequence still to explore, from an index.
        pending: list[tuple[list[A.Node], int]] = [([root], 0)]
        budget = 10_000
        while pending:
            budget -= 1
            if budget < 0:
                return None
            items, i = pending.pop()
            if i >= len(items):
                return None  # the sequence can end without consuming
            node = items[i]
            t = type(node)
            ranges = self.ranges_of(node)
            if ranges is not None:
                acc.extend(ranges)
            elif t is A.Seq:
                assert isinstance(node, A.Seq)
                pending.append((node.items + items[i + 1 :], 0))
            elif t is A.Alt:
                assert isinstance(node, A.Alt)
                for alt in node.alternatives:
                    pending.append(([alt, *items[i + 1 :]], 0))
            elif t is A.Group:
                assert isinstance(node, A.Group)
                pending.append(([node.body, *items[i + 1 :]], 0))
            elif t is A.Quant:
                assert isinstance(node, A.Quant)
                if node.max == 0:
                    pending.append((items, i + 1))
                    continue
                pending.append(([node.body, *items[i + 1 :]], 0))
                if node.min == 0:
                    pending.append((items, i + 1))
            elif t is A.Assertion and node.kind in (A.Assertion.START, A.Assertion.END):  # type: ignore[attr-defined]
                # Zero-width and position-only: whatever follows still has to
                # supply the first character.
                pending.append((items, i + 1))
            else:
                return None
        return U.normalize(acc)


def compile_pattern(pattern: A.Pattern, unicode_mode: bool) -> Program:
    return _Compiler(pattern, unicode_mode).compile()
