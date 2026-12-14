"""The ECMA-262 pattern parser.

One pass over the pattern's UTF-16 code units, without recursion: open groups
and nested ``v``-mode classes live on explicit stacks, so how deeply a pattern
nests is bounded by ``MAX_NESTING_DEPTH`` and never by Python's own stack.

Three grammars are accepted, chosen by the flags and ``Syntax``:

* ``u`` or ``v``: the Unicode grammar of ECMA-262 section 22.2.1, which Annex B
  never touches. Source characters are code points (surrogate pairs combine).
* neither, with ``Syntax.ANNEX_B`` (the default, and what browsers do): the
  grammar as amended by Annex B.1.2 -- legacy octal escapes, identity escapes,
  literal ``]``/``{``/``}``, quantifiable lookaheads and the rest.
* neither, with ``Syntax.STRICT``: the main grammar of section 22.2.1 alone.

Without ``u``/``v`` every source character is a code unit, so an astral
character in the pattern is two pattern characters, as in JavaScript.

The parser produces the final character sets (see ``_ast``): escapes and
classes are evaluated here, under the flags in effect where they appear.
"""

from __future__ import annotations

import enum

from . import _ast as A
from . import _unicode as U
from ._errors import RegExpLimitError, RegExpSyntaxError
from ._flags import Flags

MAX_NESTING_DEPTH = 200
"""How deeply groups, lookarounds and ``v``-mode classes may nest, together."""

# Quantifier bounds beyond this are stored as this; no input is long enough
# for the difference to be observable (the step budget ends the match first).
# Out-of-order bounds are still detected exactly, from the digits.
_BOUND_CLAMP = 1 << 62


class Syntax(enum.Enum):
    """Which pattern grammar applies when neither ``u`` nor ``v`` is given."""

    ANNEX_B = "annex-b"
    """ECMA-262 Annex B (web compatibility), what JavaScript engines implement."""

    STRICT = "strict"
    """The main grammar only: Annex B's extensions are syntax errors."""


def _cps(text: str) -> frozenset[int]:
    return frozenset(map(ord, text))


_SYNTAX_CHARACTERS = _cps("^$\\.*+?()[]{}|")
_CONTROL_ESCAPES = {ord("f"): 0x0C, ord("n"): 0x0A, ord("r"): 0x0D, ord("t"): 0x09, ord("v"): 0x0B}
_CLASS_ESCAPES = _cps("dDsSwW")
_PROPERTY_ESCAPES = _cps("pP")
_CLASS_SET_SYNTAX = _cps("()[]{}/-\\|")
_CLASS_SET_DOUBLE = _cps("&!#$%*+,.:;<=>?@^`~")
_CLASS_SET_RESERVED_PUNCTUATOR = _cps("&-!#%,:;<=>@`~")
_MODIFIER_FLAGS = {ord("i"): 1, ord("m"): 2, ord("s"): 4}
_HEX = {
    **{0x30 + i: i for i in range(10)},
    **{0x41 + i: 10 + i for i in range(6)},
    **{0x61 + i: 10 + i for i in range(6)},
}

_BACKSLASH = 0x5C
_DASH = 0x2D
_LINE_TERMINATORS: U.Ranges = [(0x0A, 0x0A), (0x0D, 0x0D), (0x2028, 0x2029)]
_DIGITS: U.Ranges = [(0x30, 0x39)]


def _is_digit(c: int) -> bool:
    return 0x30 <= c <= 0x39


def _is_ascii_letter(c: int) -> bool:
    return 0x41 <= c <= 0x5A or 0x61 <= c <= 0x7A


def to_code_units(text: str) -> list[int]:
    """The UTF-16 code units of a Python string (lone surrogates kept)."""
    if text.isascii():
        return list(text.encode("ascii"))
    return memoryview(text.encode("utf-16-le", "surrogatepass")).cast("H").tolist()


# --------------------------------------------------------------------- frames

_ROOT = 0
_CAPTURE = 1
_NONCAPTURE = 2
_LOOK = 3


class _Frame:
    """An open group (or the pattern itself) and what has been parsed in it."""

    __slots__ = (
        "alternatives",
        "behind",
        "dot_all",
        "groups_before",
        "ignore_case",
        "index",
        "items",
        "kind",
        "multiline",
        "name",
        "names_done",
        "names_here",
        "negated",
        "start",
    )

    def __init__(self, kind: int, start: int, groups_before: int, ic: bool, ml: bool, da: bool) -> None:
        self.kind = kind
        self.start = start
        self.alternatives: list[A.Node] = []
        self.items: list[A.Node] = []
        self.index = 0
        self.name: str | None = None
        self.behind = False
        self.negated = False
        self.ignore_case = ic
        self.multiline = ml
        self.dot_all = da
        self.groups_before = groups_before
        # Group names declared in the current alternative (including inside
        # closed subgroups), and in the alternatives already finished. Two
        # groups may share a name only if some disjunction puts them in
        # different alternatives (MightBothParticipate is false).
        self.names_here: set[str] = set()
        self.names_done: set[str] = set()

    def end_alternative(self) -> None:
        items = self.items
        self.alternatives.append(items[0] if len(items) == 1 else A.Seq(items))
        self.items = []
        self.names_done |= self.names_here
        self.names_here = set()

    def body(self) -> A.Node:
        self.end_alternative()
        alts = self.alternatives
        return alts[0] if len(alts) == 1 else A.Alt(alts)


class _ClassFrame:
    """An open ``v``-mode class: ClassUnion, ClassIntersection or ClassSubtraction."""

    __slots__ = ("count", "expect", "last_operand", "mcs", "negated", "op", "ranges", "start", "strings")

    def __init__(self, start: int, negated: bool) -> None:
        self.start = start
        self.negated = negated
        self.op = 0  # 0: union (or undecided), 1: intersection, 2: subtraction
        self.count = 0  # union items so far
        self.last_operand = False  # whether the only union item is a ClassSetOperand
        self.expect = False  # an operator was read and its right operand is due
        self.ranges: list[tuple[int, int]] = []
        self.strings: set[tuple[int, ...]] = set()
        self.mcs = False  # MayContainStrings


class _ClassValue:
    __slots__ = ("mcs", "ranges", "strings")

    def __init__(self, ranges: U.Ranges, strings: set[tuple[int, ...]], mcs: bool) -> None:
        self.ranges = ranges
        self.strings = strings
        self.mcs = mcs


# --------------------------------------------------------------------- parser


class _Parser:
    def __init__(self, text: str, flags: Flags, syntax: Syntax) -> None:
        self.text = text
        self.src = to_code_units(text)
        self.n = len(self.src)
        self.pos = 0
        self.u = bool(flags & (Flags.UNICODE | Flags.UNICODE_SETS))
        self.v = bool(flags & Flags.UNICODE_SETS)
        self.annex_b = syntax is Syntax.ANNEX_B and not self.u
        self.named = True
        self.flags = flags
        self.top = U.MAX_CODE_POINT if self.u else 0xFFFF
        self.group_count = 0
        self.group_names: list[str | None] = []
        self.names: dict[str, list[int]] = {}
        self.numeric_refs: list[tuple[A.Backref, int, int]] = []
        self.named_refs: list[tuple[A.Backref, str, int]] = []
        self.prescan_count = 0
        self.prescan_named = False
        self.depth = 0
        self.saw_named_group = False

    # ------------------------------------------------------------ errors

    def error(self, message: str, at: int | None = None) -> RegExpSyntaxError:
        unit = self.pos if at is None else at
        return RegExpSyntaxError(message, self.python_index(unit))

    def python_index(self, unit: int) -> int:
        """The Python index of the character containing code unit ``unit``."""
        if self.text.isascii() or unit <= 0:
            return min(max(unit, 0), len(self.text))
        units = 0
        for i, ch in enumerate(self.text):
            units += 2 if ord(ch) > 0xFFFF else 1
            if units > unit:
                return i
        return len(self.text)

    # ------------------------------------------------------------ scanning

    def read_char(self) -> int:
        """One source character: a code point under ``u``/``v``, else a code unit."""
        src = self.src
        c = src[self.pos]
        self.pos += 1
        if self.u and 0xD800 <= c <= 0xDBFF and self.pos < self.n and 0xDC00 <= src[self.pos] <= 0xDFFF:
            c = 0x10000 + ((c - 0xD800) << 10) + (src[self.pos] - 0xDC00)
            self.pos += 1
        return c

    def peek(self, offset: int = 0) -> int:
        i = self.pos + offset
        return self.src[i] if i < self.n else -1

    def prescan(self) -> None:
        """Counts capturing groups and detects group names before parsing.

        Annex B needs both up front: whether ``\\N`` is a backreference depends
        on the total number of groups (CountLeftCapturingParensWithin), and
        whether ``\\k`` is an escape at all depends on whether the pattern has
        a GroupName. For a pattern that parses, a scan that skips escapes and
        class contents finds exactly the groups the parser does, and the
        parser checks that it did.
        """
        src = self.src
        n = self.n
        i = 0
        count = 0
        named = False
        in_class = False
        while i < n:
            c = src[i]
            if c == _BACKSLASH:
                i += 2
                continue
            if in_class:
                if c == 0x5D:
                    in_class = False
            elif c == 0x5B:
                in_class = True
            elif c == 0x28:
                if i + 1 < n and src[i + 1] == 0x3F:
                    if i + 2 < n and src[i + 2] == 0x3C and i + 3 < n and src[i + 3] not in (0x3D, 0x21):
                        count += 1
                        named = True
                else:
                    count += 1
            i += 1
        self.prescan_count = count
        self.prescan_named = named

    # ------------------------------------------------------------ entry

    def parse(self) -> A.Pattern:
        if not self.u:
            self.prescan()
            if self.annex_b:
                self.named = self.prescan_named
        root = _Frame(
            _ROOT,
            0,
            0,
            bool(self.flags & Flags.IGNORE_CASE),
            bool(self.flags & Flags.MULTILINE),
            bool(self.flags & Flags.DOT_ALL),
        )
        stack = [root]
        src = self.src
        n = self.n
        while True:
            if self.pos >= n:
                if len(stack) > 1:
                    raise self.error("unterminated group", stack[-1].start)
                break
            c = src[self.pos]
            frame = stack[-1]
            if c == 0x7C:  # |
                self.pos += 1
                frame.end_alternative()
            elif c == 0x29:  # )
                if len(stack) == 1:
                    raise self.error("unmatched ')'")
                self.pos += 1
                self.close_group(stack)
            elif c == 0x28:  # (
                self.open_group(stack)
            elif c == 0x5E:  # ^
                self.pos += 1
                frame.items.append(A.Assertion(A.Assertion.START, frame.multiline))
            elif c == 0x24:  # $
                self.pos += 1
                frame.items.append(A.Assertion(A.Assertion.END, frame.multiline))
            elif c == _BACKSLASH and self.peek(1) in (0x62, 0x42):  # \b \B
                kind = A.Assertion.WORD if src[self.pos + 1] == 0x62 else A.Assertion.NOT_WORD
                self.pos += 2
                frame.items.append(A.Assertion(kind, False, U.word_characters(self.u, frame.ignore_case)))
            else:
                atom = self.parse_atom(frame)
                frame.items.append(self.quantify(atom, self.group_count + 1, self.group_count))

        body = root.body()
        self.resolve_backreferences()
        if not self.u:
            if self.group_count != self.prescan_count or (self.annex_b and self.saw_named_group != self.prescan_named):
                raise AssertionError("pyecma262 internal error: the group prescan disagrees with the parser")
        if self.group_count >= 2**32 - 1:
            raise self.error("too many capturing groups", 0)
        return A.Pattern(body, self.group_count, self.group_names)

    def resolve_backreferences(self) -> None:
        for node, value, at in self.numeric_refs:
            if value > self.group_count:
                raise self.error("backreference to a group that does not exist", at)
            node.groups = (value,)
        for node, name, at in self.named_refs:
            indices = self.names.get(name)
            if indices is None:
                raise self.error(f"reference to undefined group name {name!r}", at)
            node.groups = tuple(indices)

    # ------------------------------------------------------------ groups

    def open_group(self, stack: list[_Frame]) -> None:
        start = self.pos
        parent = stack[-1]
        self.depth += 1
        if self.depth > MAX_NESTING_DEPTH:
            raise RegExpLimitError(f"pattern nests more than {MAX_NESTING_DEPTH} levels deep")
        ic, ml, da = parent.ignore_case, parent.multiline, parent.dot_all
        self.pos += 1
        if self.peek() != 0x3F:  # not '?': a capturing group
            frame = self.new_capture(stack, start, None)
            stack.append(frame)
            return
        self.pos += 1
        c = self.peek()
        kind = _NONCAPTURE
        behind = negated = False
        if c == 0x3D or c == 0x21:  # (?= (?!
            kind = _LOOK
            negated = c == 0x21
            self.pos += 1
        elif c == 0x3C:  # (?<
            c2 = self.peek(1)
            if c2 == 0x3D or c2 == 0x21:
                kind = _LOOK
                behind = True
                negated = c2 == 0x21
                self.pos += 2
            else:
                self.pos += 1
                name = self.parse_group_name(start)
                stack.append(self.new_capture(stack, start, name))
                return
        elif c == 0x3A:  # (?:
            self.pos += 1
        elif c in _MODIFIER_FLAGS or c == _DASH:
            ic, ml, da = self.parse_modifiers(start, ic, ml, da)
        else:
            raise self.error("invalid group", start)
        frame = _Frame(kind, start, self.group_count, ic, ml, da)
        frame.behind = behind
        frame.negated = negated
        stack.append(frame)

    def new_capture(self, stack: list[_Frame], start: int, name: str | None) -> _Frame:
        parent = stack[-1]
        if name is not None:
            self.saw_named_group = True
            for open_frame in stack:
                if name in open_frame.names_here:
                    raise self.error(f"duplicate capture group name {name!r}", start)
            parent.names_here.add(name)
        frame = _Frame(_CAPTURE, start, self.group_count, parent.ignore_case, parent.multiline, parent.dot_all)
        self.group_count += 1
        frame.index = self.group_count
        frame.name = name
        self.group_names.append(name)
        if name is not None:
            self.names.setdefault(name, []).append(frame.index)
        return frame

    def parse_modifiers(self, start: int, ic: bool, ml: bool, da: bool) -> tuple[bool, bool, bool]:
        """``(?ims-ims:``, positioned after ``(?``; returns the flags inside."""
        add = remove = 0
        seen_dash = False
        while True:
            c = self.peek()
            if c == 0x3A:
                self.pos += 1
                break
            if c == _DASH and not seen_dash:
                seen_dash = True
                self.pos += 1
                continue
            bit = _MODIFIER_FLAGS.get(c)
            if bit is None:
                raise self.error("invalid group", start)
            target = remove if seen_dash else add
            if target & bit:
                raise self.error("repeated flag in modifiers", start)
            if seen_dash:
                remove |= bit
            else:
                add |= bit
            self.pos += 1
        if seen_dash and not add and not remove:
            raise self.error("modifiers group with no flags", start)
        if add & remove:
            raise self.error("flag both added and removed in modifiers", start)
        if remove & 1:
            ic = False
        elif add & 1:
            ic = True
        if remove & 2:
            ml = False
        elif add & 2:
            ml = True
        if remove & 4:
            da = False
        elif add & 4:
            da = True
        return ic, ml, da

    def close_group(self, stack: list[_Frame]) -> None:
        frame = stack.pop()
        self.depth -= 1
        parent = stack[-1]
        body = frame.body()
        parent.names_here |= frame.names_done
        node: A.Node
        if frame.kind == _CAPTURE:
            node = A.Group(frame.index, frame.name, body)
            quantifiable = True
        elif frame.kind == _NONCAPTURE:
            node = body
            quantifiable = True
        else:
            node = A.Look(frame.behind, frame.negated, body)
            quantifiable = self.annex_b and not frame.behind
        if quantifiable:
            node = self.quantify(node, frame.groups_before + 1, self.group_count)
        if type(node) is A.Seq:
            parent.items.extend(node.items)
        else:
            parent.items.append(node)

    def parse_group_name(self, start: int) -> str:
        """RegExpIdentifierName ``>``, positioned after ``<``."""
        out: list[str] = []
        first = True
        src = self.src
        while True:
            if self.pos >= self.n:
                raise self.error("unterminated group name", start)
            c = src[self.pos]
            if c == 0x3E and not first:
                self.pos += 1
                return "".join(out)
            at = self.pos
            if c == _BACKSLASH:
                self.pos += 1
                if self.peek() != 0x75:
                    raise self.error("invalid escape in group name", at)
                cp = self.unicode_escape(unicode_mode=True)
                if cp is None:
                    raise self.error("invalid Unicode escape in group name", at)
                ok = U.is_id_start(cp) if first else U.is_id_continue(cp)
            else:
                self.pos += 1
                cp = c
                if 0xD800 <= c <= 0xDBFF and self.pos < self.n and 0xDC00 <= src[self.pos] <= 0xDFFF:
                    cp = 0x10000 + ((c - 0xD800) << 10) + (src[self.pos] - 0xDC00)
                    self.pos += 1
                if cp > 0xFFFF:
                    ok = U.is_unicode_id_start(cp) if first else U.is_unicode_id_continue(cp)
                else:
                    ok = U.is_id_start(cp) if first else U.is_id_continue(cp)
            if not ok:
                raise self.error("invalid character in group name", at)
            out.append(chr(cp))
            first = False

    # ------------------------------------------------------------ quantifiers

    def quantify(self, atom: A.Node, first_group: int, last_group: int) -> A.Node:
        c = self.peek()
        if c == 0x2A:
            lo, hi = 0, None
            self.pos += 1
        elif c == 0x2B:
            lo, hi = 1, None
            self.pos += 1
        elif c == 0x3F:
            lo, hi = 0, 1
            self.pos += 1
        elif c == 0x7B:
            start = self.pos
            bounds = self.braced_quantifier()
            if bounds is None:
                return atom  # not a quantifier: the '{' is read again as an atom
            lo, hi = bounds
            if hi is not None and lo > hi:
                raise self.error("numbers out of order in {} quantifier", start)
        else:
            return atom
        greedy = True
        if self.peek() == 0x3F:
            greedy = False
            self.pos += 1
        return A.Quant(lo, hi, greedy, atom, first_group, last_group)

    def braced_quantifier(self) -> tuple[int, int | None] | None:
        """``{n}``, ``{n,}`` or ``{n,m}`` at ``pos``, or None (``pos`` unchanged).

        Bounds are compared exactly (a longer digit string without leading
        zeros is larger) and stored clamped, so ``{99999999999999999999}``
        neither overflows nor costs a huge integer conversion.
        """
        save = self.pos
        self.pos += 1
        lo = self.read_bound()
        if lo is None:
            self.pos = save
            return None
        hi: tuple[int, str] | None = lo
        if self.peek() == 0x2C:
            self.pos += 1
            hi = self.read_bound() if _is_digit(self.peek()) else None
        if self.peek() != 0x7D:
            self.pos = save
            return None
        self.pos += 1
        if hi is not None and (len(lo[1]), lo[1]) > (len(hi[1]), hi[1]):
            return lo[0], -1  # out of order; reported by the caller
        return lo[0], None if hi is None else hi[0]

    def read_bound(self) -> tuple[int, str] | None:
        start = self.pos
        while _is_digit(self.peek()):
            self.pos += 1
        if self.pos == start:
            return None
        digits = bytes(self.src[start : self.pos]).decode("ascii").lstrip("0") or "0"
        value = int(digits) if len(digits) <= 18 else _BOUND_CLAMP
        return min(value, _BOUND_CLAMP), digits

    def braced_quantifier_ahead(self) -> bool:
        save = self.pos
        found = self.braced_quantifier() is not None
        self.pos = save
        return found

    # ------------------------------------------------------------ atoms

    def parse_atom(self, frame: _Frame) -> A.Node:
        c = self.src[self.pos]
        if c == 0x2E:  # .
            self.pos += 1
            return A.Dot(frame.dot_all)
        if c == _BACKSLASH:
            return self.atom_escape(frame)
        if c == 0x5B:  # [
            if self.v:
                return self.class_set(frame.ignore_case)
            return self.character_class(frame.ignore_case)
        if c in (0x2A, 0x2B, 0x3F):
            raise self.error("nothing to repeat")
        if c == 0x7B:  # {
            if not self.annex_b:
                raise self.error("lone quantifier bracket")
            if self.braced_quantifier_ahead():
                raise self.error("nothing to repeat")
            self.pos += 1
            return A.Char(c, frame.ignore_case)
        if c == 0x7D or c == 0x5D:  # } ]
            if not self.annex_b:
                raise self.error("lone quantifier bracket" if c == 0x7D else "lone ']'")
            self.pos += 1
            return A.Char(c, frame.ignore_case)
        return A.Char(self.read_char(), frame.ignore_case)

    def atom_escape(self, frame: _Frame) -> A.Node:
        start = self.pos
        if start + 1 >= self.n:
            raise self.error("\\ at end of pattern")
        c = self.src[start + 1]
        ic = frame.ignore_case
        if 0x31 <= c <= 0x39:  # DecimalEscape
            self.pos = start + 1
            digits_start = self.pos
            while _is_digit(self.peek()):
                self.pos += 1
            ndigits = self.pos - digits_start
            value = int(bytes(self.src[digits_start : self.pos]).decode("ascii")) if ndigits <= 10 else 1 << 40
            if not self.annex_b:
                node = A.Backref((), ic)
                self.numeric_refs.append((node, value, start))
                return node
            if value <= self.prescan_count:
                return A.Backref((value,), ic)
            # Not a backreference: a legacy octal escape or an identity escape,
            # re-read from the first digit.
            self.pos = start + 1
            return A.Char(self.character_escape(), ic)
        if c == 0x6B and self.named:  # \k<name>
            self.pos = start + 2
            if self.peek() != 0x3C:
                raise self.error("invalid named reference", start)
            self.pos += 1
            name = self.parse_group_name(start)
            node = A.Backref((), ic, name)
            self.named_refs.append((node, name, start))
            return node
        if c in _CLASS_ESCAPES or (self.u and c in _PROPERTY_ESCAPES):
            self.pos = start + 1
            escaped = self.class_escape(ic)
            if self.v and ic:
                escaped = self.fold_value(escaped)
            if escaped.strings or escaped.mcs:
                return self.strings_node(escaped, ic)
            return A.CharSet(self.close_and_finish(escaped.ranges, ic, negate=False))
        if c == 0x63 and self.annex_b and not _is_ascii_letter(self.peek(2)):
            # ExtendedAtom :: \ [lookahead = c]: the backslash alone.
            self.pos = start + 1
            return A.Char(_BACKSLASH, ic)
        self.pos = start + 1
        return A.Char(self.character_escape(), ic)

    def character_escape(self) -> int:
        """CharacterEscape (with Annex B's additions when they apply), after ``\\``."""
        at = self.pos - 1
        c = self.peek()
        if c < 0:
            raise self.error("\\ at end of pattern", at)
        ctl = _CONTROL_ESCAPES.get(c)
        if ctl is not None:
            self.pos += 1
            return ctl
        if c == 0x63:  # c
            letter = self.peek(1)
            if _is_ascii_letter(letter):
                self.pos += 2
                return letter % 32
            raise self.error("invalid control escape", at)
        if c == 0x30 and not _is_digit(self.peek(1)):
            self.pos += 1
            return 0
        if _is_digit(c):
            if self.annex_b and c <= 0x37:
                return self.legacy_octal()
            if not self.annex_b:
                raise self.error("invalid decimal escape", at)
            # \8 and \9 fall through to the identity escape.
        elif c == 0x78:  # x
            h1 = _HEX.get(self.peek(1), -1)
            h2 = _HEX.get(self.peek(2), -1)
            if h1 >= 0 and h2 >= 0:
                self.pos += 3
                return h1 * 16 + h2
            if not self.annex_b:
                raise self.error("invalid hexadecimal escape", at)
        elif c == 0x75:  # u
            value = self.unicode_escape(self.u)
            if value is not None:
                return value
            if not self.annex_b:
                raise self.error("invalid Unicode escape", at)
        # IdentityEscape
        if self.u:
            if c in _SYNTAX_CHARACTERS or c == 0x2F:
                self.pos += 1
                return c
            raise self.error("invalid escape", at)
        if self.annex_b:
            if c == 0x6B and self.named:
                raise self.error("invalid named reference", at)
            self.pos += 1
            return c
        if U.is_unicode_id_continue(c):
            raise self.error("invalid escape", at)
        self.pos += 1
        return c

    def legacy_octal(self) -> int:
        first = self.src[self.pos] - 0x30
        self.pos += 1
        value = first
        for _ in range(2 if first <= 3 else 1):
            d = self.peek()
            if not (0x30 <= d <= 0x37):
                break
            value = value * 8 + d - 0x30
            self.pos += 1
        return value

    def unicode_escape(self, unicode_mode: bool) -> int | None:
        """RegExpUnicodeEscapeSequence at the ``u``, or None leaving ``pos`` unchanged."""
        save = self.pos
        p = self.pos + 1
        src = self.src
        n = self.n
        if unicode_mode and p < n and src[p] == 0x7B:
            p += 1
            value = 0
            digits = 0
            while p < n and src[p] in _HEX:
                value = value * 16 + _HEX[src[p]]
                if value > U.MAX_CODE_POINT:
                    return None
                digits += 1
                p += 1
            if digits == 0 or p >= n or src[p] != 0x7D:
                return None
            self.pos = p + 1
            return value
        unit = self.hex4(p)
        if unit is None:
            self.pos = save
            return None
        value = unit
        p += 4
        if unicode_mode and 0xD800 <= value <= 0xDBFF and p + 1 < n and src[p] == _BACKSLASH and src[p + 1] == 0x75:
            trail = self.hex4(p + 2)
            if trail is not None and 0xDC00 <= trail <= 0xDFFF:
                value = 0x10000 + ((value - 0xD800) << 10) + (trail - 0xDC00)
                p += 6
        self.pos = p
        return value

    def hex4(self, p: int) -> int | None:
        if p + 4 > self.n:
            return None
        value = 0
        for i in range(p, p + 4):
            h = _HEX.get(self.src[i], -1)
            if h < 0:
                return None
            value = value * 16 + h
        return value

    # ------------------------------------------------------------ class escapes

    def class_escape(self, ic: bool) -> _ClassValue:
        """``\\d \\D \\s \\S \\w \\W \\p{..} \\P{..}``, positioned at the letter.

        The result is not closed under case; ``close_and_finish`` does that
        where the class is assembled, and complements here are taken over all
        characters, as CharacterComplement does.
        """
        at = self.pos - 1
        c = self.src[self.pos]
        self.pos += 1
        ranges: U.Ranges
        if c in (0x64, 0x44):
            ranges = _DIGITS
        elif c in (0x73, 0x53):
            ranges = U.white_space_ranges()
        elif c in (0x77, 0x57):
            ranges = U.word_characters(self.u, ic)
        else:
            return self.property_escape(c == 0x50, at, ic)
        if c in (0x44, 0x53, 0x57):
            if self.v and ic:
                ranges = U.close_over_case(ranges, True)
            ranges = U.complement(ranges, self.top)
        return _ClassValue(ranges, set(), False)

    def property_escape(self, negated: bool, at: int, ic: bool) -> _ClassValue:
        if self.peek() != 0x7B:
            raise self.error("invalid property name", at)
        self.pos += 1
        start = self.pos
        while True:
            c = self.peek()
            if c == 0x7D:
                break
            if not (_is_ascii_letter(c) or _is_digit(c) or c == 0x5F or c == 0x3D):
                raise self.error("invalid property name", at)
            self.pos += 1
        body = bytes(self.src[start : self.pos]).decode("ascii")
        self.pos += 1
        name, eq, value = body.partition("=")
        valid_shape = bool(name) and (
            (not eq and all(ch.isalnum() or ch == "_" for ch in name))
            or (eq and bool(value) and "=" not in value and all(ch.isalpha() or ch == "_" for ch in name))
        )
        ranges = U.resolve_property(body) if valid_shape else None
        if ranges is not None:
            if negated:
                if self.v and ic:
                    ranges = U.close_over_case(ranges, True)
                ranges = U.complement(ranges)
            return _ClassValue(ranges, set(), False)
        if valid_shape and not eq and self.v and U.is_property_of_strings(body):
            if negated:
                raise self.error("negated property of strings", at)
            members = U.resolve_property_of_strings(body)
            assert members is not None
            singles: list[tuple[int, int]] = []
            strings: set[tuple[int, ...]] = set()
            for seq in members:
                if len(seq) == 1:
                    singles.append((seq[0], seq[0]))
                else:
                    strings.add(seq)
            return _ClassValue(U.normalize(singles), strings, True)
        raise self.error("invalid property name", at)

    def close_and_finish(self, ranges: U.Ranges, ic: bool, negate: bool) -> U.Ranges:
        if ic:
            ranges = U.close_over_case(ranges, self.u)
        if negate:
            ranges = U.complement(ranges, self.top)
        return ranges

    # ------------------------------------------------------------ classes (no v)

    def character_class(self, ic: bool) -> A.Node:
        start = self.pos
        self.pos += 1
        negate = False
        if self.peek() == 0x5E:
            negate = True
            self.pos += 1
        items: list[tuple[int, int]] = []
        while True:
            if self.pos >= self.n:
                raise self.error("unterminated character class", start)
            if self.src[self.pos] == 0x5D:
                self.pos += 1
                break
            atom_start = self.pos
            a = self.class_atom(ic)
            if self.peek() == _DASH and self.peek(1) not in (0x5D, -1):
                self.pos += 1
                b = self.class_atom(ic)
                if isinstance(a, int) and isinstance(b, int):
                    if a > b:
                        raise self.error("range out of order in character class", atom_start)
                    items.append((a, b))
                elif self.annex_b:
                    # CharacterRangeOrUnion: [\d-a] is \d, '-' and 'a'.
                    for x in (a, b):
                        if isinstance(x, int):
                            items.append((x, x))
                        else:
                            items.extend(x)
                    items.append((_DASH, _DASH))
                else:
                    raise self.error("invalid character class range", atom_start)
            elif isinstance(a, int):
                items.append((a, a))
            else:
                items.extend(a)
        return A.CharSet(self.close_and_finish(U.normalize(items), ic, negate))

    def class_atom(self, ic: bool) -> int | U.Ranges:
        """A ClassAtom: its character value, or the set of a class escape."""
        if self.pos >= self.n:
            raise self.error("unterminated character class")
        if self.src[self.pos] != _BACKSLASH:
            return self.read_char()
        at = self.pos
        c = self.peek(1)
        if c < 0:
            raise self.error("\\ at end of pattern")
        if c == 0x62:  # \b is backspace in a class
            self.pos += 2
            return 0x08
        if c == _DASH and self.u:
            self.pos += 2
            return _DASH
        if c == 0x63 and self.annex_b:
            d = self.peek(2)
            if _is_ascii_letter(d) or _is_digit(d) or d == 0x5F:
                self.pos += 3
                return d % 32
            self.pos += 1  # ClassAtomNoDash :: \ [lookahead = c]
            return _BACKSLASH
        if c in _CLASS_ESCAPES or (self.u and c in _PROPERTY_ESCAPES):
            self.pos += 1
            value = self.class_escape(ic)
            if value.mcs:
                raise self.error("property of strings in a class without v", at)
            return value.ranges
        self.pos += 1
        return self.character_escape()

    # ------------------------------------------------------------ classes (v)

    def class_set(self, ic: bool) -> A.Node:
        """A ``v``-mode CharacterClass, nested classes included, without recursion."""
        src = self.src
        stack = [self.open_class_frame()]
        while True:
            frame = stack[-1]
            if self.pos >= self.n:
                raise self.error("unterminated character class", stack[0].start)
            c = src[self.pos]
            if c == 0x5D:  # ]
                if frame.expect or (frame.count == 0 and frame.op):
                    raise self.error("missing operand in character class")
                self.pos += 1
                value = self.finish_class_frame(frame)
                stack.pop()
                self.depth -= 1
                if not stack:
                    return self.strings_node(value, ic) if value.strings or value.mcs else A.CharSet(value.ranges)
                self.add_operand(stack[-1], value)
                continue
            nxt = self.peek(1)
            if (c == 0x26 and nxt == 0x26) or (c == _DASH and nxt == _DASH):  # && --
                op = 1 if c == 0x26 else 2
                if frame.op == 0:
                    if frame.count != 1 or not frame.last_operand:
                        raise self.error("invalid set operation in character class")
                    frame.op = op
                elif frame.op != op or frame.expect:
                    raise self.error("invalid set operation in character class")
                self.pos += 2
                if op == 1 and self.peek() == 0x26:
                    raise self.error("invalid set operation in character class")
                frame.expect = True
                continue
            if frame.op and not frame.expect:
                raise self.error("invalid set operation in character class")
            if c == 0x5B:  # [
                stack.append(self.open_class_frame())
                continue
            if c == _BACKSLASH:
                e = self.peek(1)
                if e == 0x71:  # \q{
                    if self.peek(2) != 0x7B:
                        raise self.error("invalid escape")
                    self.pos += 3
                    self.add_operand(frame, self.class_string_disjunction(ic))
                    continue
                if e in _CLASS_ESCAPES or e in _PROPERTY_ESCAPES:
                    self.pos += 1
                    value = self.class_escape(ic)
                    if ic:
                        value = self.fold_value(value)
                    self.add_operand(frame, value)
                    continue
            at = self.pos
            lo = self.class_set_character()
            if frame.op == 0 and self.peek() == _DASH and self.peek(1) != _DASH:
                self.pos += 1
                hi = self.class_set_character()
                if lo > hi:
                    raise self.error("range out of order in character class", at)
                ranges: U.Ranges = [(lo, hi)]
                if ic:
                    ranges = U.close_over_case(ranges, True)
                frame.ranges.extend(ranges)
                frame.count += 1
                frame.last_operand = False
                continue
            ranges = [(lo, lo)]
            if ic:
                ranges = U.close_over_case(ranges, True)
            self.add_operand(frame, _ClassValue(ranges, set(), False))

    def open_class_frame(self) -> _ClassFrame:
        self.depth += 1
        if self.depth > MAX_NESTING_DEPTH:
            raise RegExpLimitError(f"pattern nests more than {MAX_NESTING_DEPTH} levels deep")
        start = self.pos
        self.pos += 1
        negated = False
        if self.peek() == 0x5E:
            negated = True
            self.pos += 1
        return _ClassFrame(start, negated)

    def add_operand(self, frame: _ClassFrame, value: _ClassValue) -> None:
        if frame.op == 0:
            frame.ranges.extend(value.ranges)
            frame.strings |= value.strings
            frame.mcs = frame.mcs or value.mcs
            frame.count += 1
            frame.last_operand = True
            return
        current = _ClassValue(U.normalize(frame.ranges), frame.strings, frame.mcs)
        if frame.op == 1:
            frame.ranges = U.intersect(current.ranges, U.normalize(value.ranges))
            frame.strings = current.strings & value.strings
            frame.mcs = current.mcs and value.mcs
        else:
            frame.ranges = U.subtract(current.ranges, U.normalize(value.ranges))
            frame.strings = current.strings - value.strings
        frame.expect = False

    def finish_class_frame(self, frame: _ClassFrame) -> _ClassValue:
        ranges = U.normalize(frame.ranges)
        if frame.negated:
            if frame.mcs:
                raise self.error("negated character class may contain strings", frame.start)
            assert not frame.strings
            ranges = U.complement(ranges)
        return _ClassValue(ranges, frame.strings, frame.mcs)

    def class_set_character(self) -> int:
        at = self.pos
        if self.pos >= self.n:
            raise self.error("unterminated character class")
        c = self.src[self.pos]
        if c == _BACKSLASH:
            e = self.peek(1)
            if e == 0x62:
                self.pos += 2
                return 0x08
            if e in _CLASS_SET_RESERVED_PUNCTUATOR:
                self.pos += 2
                return e
            self.pos += 1
            return self.character_escape()
        if c in _CLASS_SET_SYNTAX:
            raise self.error("invalid character in character class", at)
        if c in _CLASS_SET_DOUBLE and self.peek(1) == c:
            raise self.error("invalid set operation in character class", at)
        return self.read_char()

    def class_string_disjunction(self, ic: bool) -> _ClassValue:
        """``\\q{...}``, positioned after the ``{``."""
        strings: set[tuple[int, ...]] = set()
        singles: list[tuple[int, int]] = []
        mcs = False
        current: list[int] = []
        while True:
            if self.pos >= self.n:
                raise self.error("unterminated class string disjunction")
            c = self.src[self.pos]
            if c == 0x7C or c == 0x7D:
                self.pos += 1
                if len(current) == 1:
                    singles.append((current[0], current[0]))
                else:
                    mcs = True
                    strings.add(tuple(current))
                current = []
                if c == 0x7D:
                    break
                continue
            current.append(self.class_set_character())
        value = _ClassValue(U.normalize(singles), strings, mcs)
        return self.fold_value(value) if ic else value

    def fold_value(self, value: _ClassValue) -> _ClassValue:
        """MaybeSimpleCaseFolding, in this parser's representation: single
        characters as a set closed under case, strings folded."""
        ranges = U.close_over_case(value.ranges, True)
        if not value.strings:
            return _ClassValue(ranges, value.strings, value.mcs)
        fold = U.simple_case_fold
        strings = {tuple(fold(cp) for cp in s) for s in value.strings}
        return _ClassValue(ranges, strings, value.mcs)

    def strings_node(self, value: _ClassValue, ic: bool) -> A.Node:
        ranges = U.normalize(value.ranges)
        has_empty = () in value.strings
        longer = sorted((s for s in value.strings if len(s) > 1), key=lambda s: (-len(s), s))
        if not longer and not has_empty:
            return A.CharSet(ranges)
        return A.ClassStrings(ranges, longer, has_empty, ic)


def parse(pattern: str, flags: Flags, syntax: Syntax = Syntax.ANNEX_B) -> A.Pattern:
    """Parses ``pattern`` under ``flags``; raises RegExpSyntaxError if invalid."""
    return _Parser(pattern, flags, syntax).parse()
