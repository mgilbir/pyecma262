"""The backtracking matcher.

A loop over the compiled program with an explicit backtrack stack; nothing
recurses, lookarounds included. The stack holds tuples whose first element says
what they are:

* ``(pc, pos, undo_len)`` with ``pc >= 0``: an alternative to resume.
* ``(-1, pc, stop, cur, step, undo_len)``: a greedy single-character loop that
  can give back characters, one per backtrack, until ``cur`` reaches ``stop``.
* ``(-3, star_pc, limit, cur, undo_len)``: a lazy single-character loop that
  can take one more character per backtrack, up to ``limit``.
* ``(-4, look_pc, pos, undo_len)``: a lookaround barrier. Reaching it while
  backtracking means the lookaround's body failed.

Register writes are recorded in an undo log, and every frame remembers the
log's length, so backtracking to a frame restores the registers it saw.

Two safeguards bound the work. A step budget, charged per instruction and per
character a loop scans, ends a match that runs too long with StepLimitError,
and the stack and undo log may not outgrow an entry budget. Second, once a
match has run for a while, a memo of states known to fail is kept at choice
points outside lookarounds, for patterns without backreferences: the outcome
of the rest of a match from such a point depends only on the program counter,
the position and the counters and empty-check marks of the loops around it
(captures cannot affect it without backreferences), so a state that was fully
explored without a match need not be explored again. That turns the classic
exponential cases, such as ``(a*)*b``, polynomial.
"""

from __future__ import annotations

from bisect import bisect_right
from typing import Any

from . import _compiler as C
from ._errors import StepLimitError

_MEMO_AFTER = 1 << 15
"""Steps a match may take before the failure memo is switched on."""

_TICK = 4096


class Budget:
    """What one operation (a match, or a whole replace/split/match-all) may spend."""

    __slots__ = ("limit", "max_entries", "steps")

    def __init__(self, steps: int, max_entries: int) -> None:
        self.limit = steps
        self.steps = steps
        self.max_entries = max_entries

    def exceeded(self) -> StepLimitError:
        return StepLimitError(f"match exceeded its budget of {self.limit} steps")


def _test(kind: int, data: Any, c: int) -> bool:
    if kind == C.M_SET:
        return c in data
    if kind == C.M_CHAR:
        return c == int(data)
    if kind == C.M_NSET:
        return c not in data
    if kind == C.M_ANY:
        return True
    table, starts, ends = data
    if c < 128:
        return bool(table[c])
    i = bisect_right(starts, c) - 1
    return i >= 0 and c <= ends[i]


def _scan_forward(kind: int, data: Any, inp: list[int], p: int, limit: int) -> int:
    """The first index in ``p..limit`` whose character fails the matcher."""
    if kind == C.M_SET:
        while p < limit and inp[p] in data:
            p += 1
    elif kind == C.M_NSET:
        while p < limit and inp[p] not in data:
            p += 1
    elif kind == C.M_CHAR:
        while p < limit and inp[p] == data:
            p += 1
    elif kind == C.M_ANY:
        p = limit
    else:
        table, starts, ends = data
        while p < limit:
            c = inp[p]
            if c < 128:
                if not table[c]:
                    break
            else:
                i = bisect_right(starts, c) - 1
                if i < 0 or c > ends[i]:
                    break
            p += 1
    return p


def _scan_backward(kind: int, data: Any, inp: list[int], p: int, limit: int) -> int:
    """The smallest ``q`` in ``limit..p`` with every character of ``inp[q:p]`` matching."""
    if kind == C.M_SET:
        while p > limit and inp[p - 1] in data:
            p -= 1
    elif kind == C.M_NSET:
        while p > limit and inp[p - 1] not in data:
            p -= 1
    elif kind == C.M_CHAR:
        while p > limit and inp[p - 1] == data:
            p -= 1
    elif kind == C.M_ANY:
        p = limit
    else:
        while p > limit and _test(kind, data, inp[p - 1]):
            p -= 1
    return p


def _find_first(kind: int, data: Any, inp: list[int], start: int, n: int) -> int:
    """The first index at or after ``start`` whose character passes, or ``n``."""
    if kind == C.M_CHAR:
        try:
            return inp.index(data, start)
        except ValueError:
            return n
    if kind == C.M_SET:
        while start < n and inp[start] not in data:
            start += 1
        return start
    while start < n and not _test(kind, data, inp[start]):
        start += 1
    return start


def _find_prefix(prefix: tuple[int, ...], inp: list[int], start: int, n: int) -> int:
    """The first index at or after ``start`` where ``prefix`` occurs, or ``n``."""
    c0 = prefix[0]
    k = len(prefix)
    want = list(prefix)
    while True:
        try:
            i = inp.index(c0, start)
        except ValueError:
            return n
        if k == 1 or inp[i : i + k] == want:
            return i
        start = i + 1


def find_start(prog: C.Program, inp: list[int], start: int, n: int, hay: str | None) -> int:
    """The first index at or after ``start`` where a match could begin, by the
    program's literal prefix or first character set, or ``n`` if there is none
    (or ``start`` when the program has neither). ``hay``, when given, is a
    string whose characters are those of ``inp``. Finding it costs no steps."""
    if prog.prefix:
        if hay is not None:
            i = hay.find(prog.prefix_str, start)
            return n if i < 0 else i
        return _find_prefix(prog.prefix, inp, start, n)
    first = prog.first
    if first is None:
        return start
    return _find_first(first[0], first[1], inp, start, n)


def execute(
    prog: C.Program, inp: list[int], start: int, sticky: bool, budget: Budget, hay: str | None = None
) -> list[int] | None:
    """Finds the first match at or after ``start`` (exactly at it if ``sticky``).

    Returns the capture registers, ``[start0, end0, start1, end1, ...]`` with -1
    for groups that did not participate, or None if there is no match.
    ``hay`` is optional: a string whose characters are those of ``inp``, which
    makes finding where a match could begin faster.
    """
    ops = prog.ops
    A1 = prog.a1
    A2 = prog.a2
    A3 = prog.a3
    memo_info = prog.memo_info
    plen = len(ops)
    n = len(inp)
    nregs = prog.nregs
    ncap = 2 * (prog.group_count + 1)
    seek = bool(prog.prefix) or prog.first is not None
    memo_allowed = not prog.has_backrefs
    memo: set[object] = set()
    max_entries = budget.max_entries
    used = 0  # steps charged to the budget so far by this call
    # Normally the memo switches on at a tick, once _MEMO_AFTER steps are used;
    # with _MEMO_AFTER at zero (as the tests set it) it is on from the start.
    memo_on = memo_allowed and used >= _MEMO_AFTER

    regs = [-1] * nregs
    undo: list[int] = []
    stack: list[tuple[int, ...]] = []
    barriers: list[int] = []

    # No match can start after last_start: it would not fit.
    last_start = n - prog.min_length
    if start > last_start:
        return None
    if seek and not sticky:
        start = find_start(prog, inp, start, n, hay)
        if start > last_start:
            return None
    pc = 0
    pos = start
    tick = _TICK

    while True:
        if tick <= 0:
            used += _TICK - tick
            tick = _TICK
            if used > budget.steps:
                budget.steps = -1
                raise budget.exceeded()
            if len(stack) + len(undo) + len(memo) > max_entries:
                if memo_on:
                    memo_on = False
                    memo.clear()
                if len(stack) + len(undo) > max_entries:
                    budget.steps = -1
                    raise budget.exceeded()
            if memo_allowed and not memo_on and used >= _MEMO_AFTER:
                memo_on = True
        tick -= 1
        op = ops[pc]

        if op == C.CHAR:
            if pos < n and inp[pos] == A1[pc]:
                pos += 1
                pc += 1
                continue
        elif op == C.SET:
            if pos < n and inp[pos] in A1[pc]:
                pos += 1
                pc += 1
                continue
        elif op == C.SPLIT:
            if memo_on and _memo_hit(memo, memo_info[pc], regs, pc, pos, plen):
                pass
            else:
                stack.append((A2[pc], pos, len(undo)))
                pc = A1[pc]
                continue
        elif op == C.JMP:
            pc = A1[pc]
            continue
        elif op == C.SAVE:
            s = A1[pc]
            undo.append(s)
            undo.append(regs[s])
            regs[s] = pos
            pc += 1
            continue
        elif op == C.STAR:
            if memo_on and _memo_hit(memo, memo_info[pc], regs, pc, pos, plen):
                pass
            else:
                kind, data = A1[pc]
                lo, hi = A2[pc]
                greedy, backward = A3[pc]
                if not backward:
                    if greedy:
                        limit = n if hi < 0 else min(n, pos + hi)
                        info = memo_info[pc]
                        if memo_on and hi < 0 and info is not None:
                            scanned, p = _star_memo_scan(memo, info, regs, pc, pos, plen, kind, data, inp, limit, lo)
                            tick -= scanned - pos
                        else:
                            p = _scan_forward(kind, data, inp, pos, limit)
                            tick -= p - pos
                        stop = pos + lo
                        if p >= stop:
                            if p > stop:
                                stack.append((-1, pc + 1, stop, p, -1, len(undo)))
                            pos = p
                            pc += 1
                            continue
                    else:
                        p = _scan_forward(kind, data, inp, pos, min(n, pos + lo))
                        tick -= p - pos
                        if p - pos == lo:
                            limit = n if hi < 0 else min(n, pos + hi)
                            if p < limit:
                                stack.append((-3, pc, limit, p, len(undo)))
                            pos = p
                            pc += 1
                            continue
                elif greedy:
                    limit = 0 if hi < 0 else max(0, pos - hi)
                    p = _scan_backward(kind, data, inp, pos, limit)
                    tick -= pos - p
                    stop = pos - lo
                    if p <= stop:
                        if p < stop:
                            stack.append((-1, pc + 1, stop, p, 1, len(undo)))
                        pos = p
                        pc += 1
                        continue
                else:
                    p = _scan_backward(kind, data, inp, pos, max(0, pos - lo))
                    tick -= pos - p
                    if pos - p == lo:
                        limit = 0 if hi < 0 else max(0, pos - hi)
                        if p > limit:
                            stack.append((-3, pc, limit, p, len(undo)))
                        pos = p
                        pc += 1
                        continue
        elif op == C.NSET:
            if pos < n and inp[pos] not in A1[pc]:
                pos += 1
                pc += 1
                continue
        elif op == C.RANGES:
            if pos < n and _test(C.M_RANGES, A1[pc], inp[pos]):
                pos += 1
                pc += 1
                continue
        elif op == C.ANY:
            if pos < n:
                pos += 1
                pc += 1
                continue
        elif op == C.MATCH:
            budget.steps -= used + (_TICK - tick)
            if budget.steps < 0:
                raise budget.exceeded()
            regs[0] = start
            regs[1] = pos
            return regs[:ncap]
        elif op == C.LOOP_INIT:
            r = A1[pc]
            undo.append(r)
            undo.append(regs[r])
            regs[r] = 0
            pc += 1
            continue
        elif op == C.LOOP:
            if memo_on and _memo_hit(memo, memo_info[pc], regs, pc, pos, plen):
                pass
            else:
                r, lo, hi, greedy, exit_pc = A1[pc]
                count = regs[r]
                if count == hi:
                    pc = exit_pc
                elif count < lo:
                    pc += 1
                elif greedy:
                    stack.append((exit_pc, pos, len(undo)))
                    pc += 1
                else:
                    stack.append((pc + 1, pos, len(undo)))
                    pc = exit_pc
                continue
        elif op == C.LOOP_ITER:
            mark, s0, s1 = A1[pc]
            undo.append(mark)
            undo.append(regs[mark])
            regs[mark] = pos
            for s in range(s0, s1 + 1):
                if regs[s] != -1:
                    undo.append(s)
                    undo.append(regs[s])
                    regs[s] = -1
            pc += 1
            continue
        elif op == C.LOOP_END:
            r, mark, lo, head = A1[pc]
            count = regs[r]
            if count < lo or pos != regs[mark]:
                undo.append(r)
                undo.append(count)
                regs[r] = count + 1
                pc = head
                continue
        elif op == C.RESET:
            for s in range(A1[pc], A2[pc] + 1):
                if regs[s] != -1:
                    undo.append(s)
                    undo.append(regs[s])
                    regs[s] = -1
            pc += 1
            continue
        elif op == C.CHAR_B:
            if pos > 0 and inp[pos - 1] == A1[pc]:
                pos -= 1
                pc += 1
                continue
        elif op == C.SET_B:
            if pos > 0 and inp[pos - 1] in A1[pc]:
                pos -= 1
                pc += 1
                continue
        elif op == C.NSET_B:
            if pos > 0 and inp[pos - 1] not in A1[pc]:
                pos -= 1
                pc += 1
                continue
        elif op == C.RANGES_B:
            if pos > 0 and _test(C.M_RANGES, A1[pc], inp[pos - 1]):
                pos -= 1
                pc += 1
                continue
        elif op == C.ANY_B:
            if pos > 0:
                pos -= 1
                pc += 1
                continue
        elif op == C.BOL:
            if pos == 0:
                pc += 1
                continue
        elif op == C.EOL:
            if pos == n:
                pc += 1
                continue
        elif op == C.MBOL:
            if pos == 0 or inp[pos - 1] in C.LINE_TERMINATORS:
                pc += 1
                continue
        elif op == C.MEOL:
            if pos == n or inp[pos] in C.LINE_TERMINATORS:
                pc += 1
                continue
        elif op == C.WORDB or op == C.NWORDB:
            word = A1[pc]
            before = pos > 0 and inp[pos - 1] in word
            after = pos < n and inp[pos] in word
            if (before != after) == (op == C.WORDB):
                pc += 1
                continue
        elif op == C.LOOK:
            barriers.append(len(stack))
            stack.append((-4, pc, pos, len(undo)))
            pc += 1
            continue
        elif op == C.LOOK_END:
            b = barriers.pop()
            frame = stack[b]
            del stack[b:]
            if not A1[frame[1]]:
                pos = frame[2]
                pc += 1
                continue
            # A negative lookaround whose body matched: fail.
        elif op == C.BACKREF or op == C.BACKREF_B:
            s = e = -1
            for g in A1[pc]:
                if regs[2 * g] >= 0 and regs[2 * g + 1] >= 0:
                    s = regs[2 * g]
                    e = regs[2 * g + 1]
                    break
            if s < 0:
                pc += 1
                continue
            length = e - s
            tick -= length
            table = A2[pc]
            if op == C.BACKREF:
                if pos + length <= n:
                    if table is None:
                        ok = inp[s:e] == inp[pos : pos + length]
                    else:
                        ok = _equal_canonical(inp, s, pos, length, table)
                    if ok:
                        pos += length
                        pc += 1
                        continue
            elif pos - length >= 0:
                if table is None:
                    ok = inp[s:e] == inp[pos - length : pos]
                else:
                    ok = _equal_canonical(inp, s, pos - length, length, table)
                if ok:
                    pos -= length
                    pc += 1
                    continue
        elif op == C.STRINGS or op == C.STRINGS_B:
            trie, (kind, data), has_empty, fold = A1[pc]
            ends: list[int] = []
            node = trie
            if op == C.STRINGS:
                p = pos
                while p < n:
                    c = inp[p]
                    if fold is not None:
                        c = fold.get(c, c)
                    node = node.get(c)
                    if node is None:
                        break
                    p += 1
                    if C.TRIE_END in node:
                        ends.append(p)
                ends.reverse()
                if pos < n and _test(kind, data, inp[pos]):
                    ends.append(pos + 1)
            else:
                p = pos
                while p > 0:
                    c = inp[p - 1]
                    if fold is not None:
                        c = fold.get(c, c)
                    node = node.get(c)
                    if node is None:
                        break
                    p -= 1
                    if C.TRIE_END in node:
                        ends.append(p)
                ends.reverse()
                if pos > 0 and _test(kind, data, inp[pos - 1]):
                    ends.append(pos - 1)
            tick -= len(ends)
            if has_empty:
                ends.append(pos)
            if ends:
                ul = len(undo)
                for i in range(len(ends) - 1, 0, -1):
                    stack.append((pc + 1, ends[i], ul))
                pos = ends[0]
                pc += 1
                continue
        else:
            raise AssertionError(f"pyecma262 internal error: bad opcode {op} at {pc}")

        # ---- failure: resume the most recent alternative
        while True:
            if stack:
                frame = stack.pop()
                ul = frame[-1]
                while len(undo) > ul:
                    v = undo.pop()
                    regs[undo.pop()] = v
                k = frame[0]
                if k >= 0:
                    pc = k
                    pos = frame[1]
                    break
                if k == -1:
                    _, next_pc, stop, cur, step, _ = frame
                    cur += step
                    if cur != stop:
                        stack.append((-1, next_pc, stop, cur, step, ul))
                    pc = next_pc
                    pos = cur
                    break
                if k == -3:
                    _, star_pc, limit, cur, _ = frame
                    kind, data = A1[star_pc]
                    tick -= 1
                    if A3[star_pc][1]:
                        if cur > limit and _test(kind, data, inp[cur - 1]):
                            cur -= 1
                            if cur > limit:
                                stack.append((-3, star_pc, limit, cur, ul))
                            pc = star_pc + 1
                            pos = cur
                            break
                    elif cur < limit and _test(kind, data, inp[cur]):
                        cur += 1
                        if cur < limit:
                            stack.append((-3, star_pc, limit, cur, ul))
                        pc = star_pc + 1
                        pos = cur
                        break
                    continue
                # k == -4: a lookaround body failed.
                barriers.pop()
                look_pc = frame[1]
                if A1[look_pc]:  # negative: that is success
                    pos = frame[2]
                    pc = A2[look_pc]
                    break
                continue
            # No alternatives left: try the next start position.
            if undo:
                for i in range(len(undo) - 2, -1, -2):
                    regs[undo[i]] = undo[i + 1]
                undo.clear()
            if sticky or start >= last_start:
                budget.steps -= used + (_TICK - tick)
                if budget.steps < 0:
                    raise budget.exceeded()
                return None
            start += 1
            if seek:
                start = find_start(prog, inp, start, n, hay)
                if start > last_start:
                    budget.steps -= used + (_TICK - tick)
                    if budget.steps < 0:
                        raise budget.exceeded()
                    return None
            pc = 0
            pos = start
            break


def _equal_canonical(inp: list[int], a: int, b: int, length: int, table: dict[int, int]) -> bool:
    get = table.get
    for i in range(length):
        x = inp[a + i]
        y = inp[b + i]
        if x != y and get(x, x) != get(y, y):
            return False
    return True


def _memo_key(
    info: tuple[tuple[int, int, bool, int], ...],
    regs: list[int],
    pc: int,
    pos: int,
    plen: int,
) -> object:
    """The memo's name for the state at a choice point (``info`` not None)."""
    if not info:
        return pos * plen + pc
    parts = [pc, pos]
    for counter, lo, bounded, mark in info:
        count = regs[counter]
        parts.append(count if bounded or count < lo else lo)
        if mark >= 0:
            parts.append(regs[mark] == pos)
    return tuple(parts)


def _memo_hit(
    memo: set[object],
    info: tuple[tuple[int, int, bool, int], ...] | None,
    regs: list[int],
    pc: int,
    pos: int,
    plen: int,
) -> bool:
    """Records the state at a choice point; True if it was seen before."""
    if info is None:
        return False
    key = _memo_key(info, regs, pc, pos, plen)
    if key in memo:
        return True
    memo.add(key)
    return False


def _star_memo_scan(
    memo: set[object],
    info: tuple[tuple[int, int, bool, int], ...],
    regs: list[int],
    pc: int,
    pos: int,
    plen: int,
    kind: int,
    data: Any,
    inp: list[int],
    limit: int,
    lo: int,
) -> tuple[int, int]:
    """The greedy forward scan of an unbounded STAR at ``pos``, with the memo on.

    Returns ``(scanned, top)``: how far the scan went, and the furthest
    position the loop must still offer its continuation from (it backs off
    from ``top`` towards ``pos + lo``).

    The STAR writes no registers, so a STAR entered at a later position ``x``
    with the registers it has now would offer exactly the continuations from
    ``x + lo`` up to the end of the run, a subset of this one's. Each position
    the scan passes is therefore recorded as such a STAR state, and the scan
    stops at the first one already recorded: that state failed (forward
    matching outside lookarounds cannot come back to a smaller position while
    it is in progress), and so does every continuation from its ``x + lo`` on.
    Each position is scanned once per state of the enclosing loops, which
    keeps a STAR inside a loop, such as ``(?:a*)*b``, linear instead of
    quadratic. A recorded state cannot be mistaken for a STAR entered at the
    start of a loop iteration, as the iteration's mark is at ``x`` then and
    before ``x`` here.
    """
    x = pos
    while x < limit and _test(kind, data, inp[x]):
        x += 1
        key = _memo_key(info, regs, pc, x, plen)
        if key in memo:
            # Continuations from x + lo on are known to fail.
            if lo == 0:
                return x, x - 1
            return x, _scan_forward(kind, data, inp, x, min(limit, x + lo - 1))
        memo.add(key)
    return x, x
