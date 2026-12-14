"""The public RegExp and Match types and the String/RegExp built-ins over them.

JavaScript strings are sequences of UTF-16 code units, and every index the
built-ins compute is a code unit index. This module runs those algorithms in
the matcher's own index space instead -- code units without ``u``/``v``, code
points with them -- which is equivalent because every position involved is a
character boundary of that space, and translates to Python string indices only
at the API boundary. A Python index always names a code point boundary, so a
position strictly inside a surrogate pair, which only a pattern without
``u``/``v`` can produce, has no Python index: asking for one raises
SurrogateSplitError. Results that are strings (captures, ``replace``,
``split``, ``match``) never need one and are always available, with any lone
surrogate halves as lone surrogate code points.
"""

from __future__ import annotations

import functools
import re as _re
import sys
from array import array
from collections.abc import Callable, Iterator
from typing import Any

from . import _bridge, _vm
from . import _compiler as C
from . import _parser as P
from . import _unicode as U
from ._errors import RegExpSyntaxError, SurrogateSplitError
from ._flags import Flags
from ._parser import Syntax

_native_exec: Any = None if _bridge.native is None else _bridge.native.exec
_native_exec_ascii: Any = None if _bridge.native is None else _bridge.native.exec_ascii
# The longest string _native_exec_ascii takes (the native DETACH_AT, less one).
_ASCII_MAX = (1 << 14) - 1

# Compiled programs are immutable, so RegExp objects with the same pattern,
# flags and syntax share them (each keeps its own last_index). Long patterns
# are not cached, which bounds what the cache holds.
_COMPILE_CACHE_SIZE = 512
_MAX_CACHED_PATTERN = 4096


def _compile(pattern: str, flags: Flags, syntax: Syntax, native: bool) -> tuple[C.Program, Any]:
    """The compiled program, and its native form when ``native``."""
    program = C.compile_pattern(P.parse(pattern, flags, syntax), flags.unicode_mode)
    return program, (_bridge.to_native(program) if native else None)


_compiled = functools.lru_cache(maxsize=_COMPILE_CACHE_SIZE)(_compile)


def _read_flags(flags: str | Flags) -> tuple[Flags, bool, bool, bool]:
    """The flags, parsed and checked, and the g, y and u-or-v tests."""
    parsed = flags if isinstance(flags, Flags) else Flags.parse(flags)
    if parsed & Flags.UNICODE and parsed & Flags.UNICODE_SETS:
        raise RegExpSyntaxError("the u and v flags cannot be combined")
    return parsed, bool(parsed & Flags.GLOBAL), bool(parsed & Flags.STICKY), parsed.unicode_mode


_flag_info = functools.lru_cache(maxsize=256)(_read_flags)

_SURROGATE = _re.compile("[\ud800-\udfff]")

# memoryview.cast reads in the machine's byte order, so the Python matcher's
# character lists are decoded from encodings in that order; the native
# matcher always receives little-endian bytes.
_UTF16_NATIVE = "utf-16-le" if sys.byteorder == "little" else "utf-16-be"
_UTF32_NATIVE = "utf-32-le" if sys.byteorder == "little" else "utf-32-be"
_U32_TYPECODE = next(t for t in "ILQ" if array(t).itemsize == 4)

DEFAULT_STEP_LIMIT = 1_000_000
"""Steps every operation may take, plus ``STEPS_PER_CHARACTER`` per character of input."""

STEPS_PER_CHARACTER = 100

DEFAULT_ENTRY_LIMIT = 1_000_000
"""Backtrack stack plus undo log entries a match may hold, plus two per character."""


class _Text:
    """A Python string prepared for matching.

    ``chars`` is what the Python matcher sees, ``native_input()`` what the
    native one sees; each is built on first use. ``v2p[i]`` is the Python
    index of matcher index ``i``, or -1 inside a surrogate pair; ``v2p`` is
    None when the two index spaces coincide, which is the case for every
    string without surrogate code points under ``u``/``v`` and every string
    without astral characters otherwise.
    """

    __slots__ = ("_chars", "_form", "_input", "n", "p2v", "s", "unicode", "v2p")

    def __init__(self, s: str, unicode: bool) -> None:
        self.s = s
        self.unicode = unicode
        self.v2p: list[int] | None = None
        self.p2v: list[int] | None = None
        self._chars: list[int] | None = None
        self._input: Any = None
        # How the matcher's characters derive from s: 1, its ASCII bytes;
        # 2, its UTF-16 code units (one per character); 4, its code points;
        # 0, a mapping (see _map) that leaves the characters in _chars.
        self._form = 0
        self.n = len(s)
        if s.isascii():
            self._form = 1
        elif unicode and _SURROGATE.search(s) is None:
            self._form = 4
        elif not unicode and len(s.encode("utf-16-le", "surrogatepass")) == 2 * len(s):
            self._form = 2
        else:
            chars = self._map(memoryview(s.encode(_UTF16_NATIVE, "surrogatepass")).cast("H").tolist())
            self._chars = chars
            self.n = len(chars)

    @property
    def chars(self) -> list[int]:
        """The characters the Python matcher works on."""
        chars = self._chars
        if chars is None:
            if self._form == 1:
                chars = list(self.s.encode("ascii"))
            elif self._form == 4:
                chars = memoryview(self.s.encode(_UTF32_NATIVE)).cast("I").tolist()
            else:
                chars = memoryview(self.s.encode(_UTF16_NATIVE, "surrogatepass")).cast("H").tolist()
            self._chars = chars
        return chars

    def native_input(self) -> Any:
        """The characters as the native matcher's Input."""
        inp = self._input
        if inp is None:
            form = self._form
            if form == 1:
                # Read in place, without a copy.
                inp = _bridge.native.Input.ascii(self.s)
            elif form == 4:
                inp = _bridge.native.Input(self.s.encode("utf-32-le"), 4)
            elif form == 2:
                inp = _bridge.native.Input(self.s.encode("utf-16-le", "surrogatepass"), 2)
            else:
                packed = array(_U32_TYPECODE, self.chars)
                if sys.byteorder == "big":
                    packed.byteswap()
                inp = _bridge.native.Input(packed.tobytes(), 4)
            self._input = inp
        return inp

    def _map(self, units: list[int]) -> list[int]:
        """Sets up v2p and p2v; returns the matcher's characters."""
        s = self.s
        nu = len(units)
        # Code unit offset of every Python index, and back (-1 inside an
        # astral character).
        p2u = [0] * (len(s) + 1)
        u = 0
        for p, ch in enumerate(s):
            p2u[p] = u
            u += 2 if ord(ch) > 0xFFFF else 1
        p2u[len(s)] = u
        u2p = [-1] * (nu + 1)
        for p, x in enumerate(p2u):
            u2p[x] = p
        # Code unit offset of every matcher index.
        chars: list[int]
        if not self.unicode:
            chars = units
            v2u = list(range(nu + 1))
        else:
            chars = []
            v2u = []
            i = 0
            while i < nu:
                c = units[i]
                v2u.append(i)
                if 0xD800 <= c <= 0xDBFF and i + 1 < nu and 0xDC00 <= units[i + 1] <= 0xDFFF:
                    chars.append(0x10000 + ((c - 0xD800) << 10) + (units[i + 1] - 0xDC00))
                    i += 2
                else:
                    chars.append(c)
                    i += 1
            v2u.append(nu)
        # The matcher index of the character containing each code unit.
        u2v = [0] * (nu + 1)
        for v in range(len(v2u) - 1):
            for x in range(v2u[v], v2u[v + 1]):
                u2v[x] = v
        u2v[nu] = len(v2u) - 1
        self.v2p = [u2p[x] for x in v2u]
        self.p2v = [u2v[x] for x in p2u]
        return chars

    def to_python(self, v: int) -> int:
        if self.v2p is None:
            return v
        p = self.v2p[v]
        if p < 0:
            raise SurrogateSplitError(
                "a match boundary falls inside a surrogate pair, which has no Python index"
                " (the u or v flag matches by code point instead)"
            )
        return p

    def from_python(self, p: int) -> int:
        """The matcher index for Python index ``p`` (beyond the end stays beyond it)."""
        if self.p2v is None:
            return p
        if p >= len(self.p2v):
            return self.n + 1
        return self.p2v[p]

    def substring(self, a: int, b: int) -> str:
        if self.v2p is None:
            return self.s[a:b]
        pa = self.v2p[a]
        pb = self.v2p[b]
        if pa >= 0 and pb >= 0:
            return self.s[pa:pb]
        return array("H", self.chars[a:b]).tobytes().decode(_UTF16_NATIVE, "surrogatepass")


class Match:
    """The result of a successful match: JavaScript's match array, as an object.

    ``m[0]`` is the matched text, ``m[i]`` the i-th capture (None if the group
    did not participate) and ``m["name"]`` a named capture. ``index`` is where
    the match starts, ``input`` the string searched and ``groups`` the
    named-groups object (None when the pattern has no named groups).
    """

    __slots__ = ("_regexp", "_regs", "_text")

    def __init__(self, regexp: RegExp, text: _Text, regs: list[int]) -> None:
        self._regexp = regexp
        self._text = text
        self._regs = regs

    def __getitem__(self, key: int | str) -> str | None:
        regs = self._regs
        if type(key) is int and 0 <= key < len(regs) >> 1:
            # The common case, first.
            s = regs[2 * key]
            if s < 0:
                return None
            text = self._text
            e = regs[2 * key + 1]
            return text.s[s:e] if text.v2p is None else text.substring(s, e)
        if isinstance(key, str):
            groups = self.groups
            if groups is None or key not in groups:
                raise KeyError(key)
            return groups[key]
        if not isinstance(key, int):
            raise TypeError(f"match indices must be integers or names, not {type(key).__name__}")
        count = len(self._regs) // 2
        if key < 0:
            key += count
        if not 0 <= key < count:
            raise IndexError("no such group")
        s = self._regs[2 * key]
        if s < 0:
            return None
        return self._text.substring(s, self._regs[2 * key + 1])

    def __len__(self) -> int:
        return len(self._regs) // 2

    def __iter__(self) -> Iterator[str | None]:
        for i in range(len(self._regs) // 2):
            yield self[i]

    def __repr__(self) -> str:
        start = self._regs[0] if self._text.v2p is None else self._text.v2p[self._regs[0]]
        where = "inside a surrogate pair" if start < 0 else start
        return f"<pyecma262.Match {list(self)!r} index={where}>"

    @property
    def index(self) -> int:
        """The Python index where the match starts."""
        return self._text.to_python(self._regs[0])

    @property
    def input(self) -> str:
        return self._text.s

    @property
    def regexp(self) -> RegExp:
        return self._regexp

    @property
    def groups(self) -> dict[str, str | None] | None:
        """Named captures by name, in order of first appearance, or None
        when the pattern has no named groups. With duplicate names, the value
        is that of whichever group of the name participated."""
        names = self._regexp._program.group_names
        if not any(name is not None for name in names):
            return None
        out: dict[str, str | None] = {}
        for i, name in enumerate(names, start=1):
            if name is None:
                continue
            value = self[i]
            if value is not None or name not in out:
                out[name] = value
        return out

    def span(self, group: int | str = 0) -> tuple[int, int] | None:
        """The Python ``(start, end)`` of a group, or None if it did not participate."""
        i = self._group_index(group)
        if i is None:
            return None
        s = self._regs[2 * i]
        if s < 0:
            return None
        return self._text.to_python(s), self._text.to_python(self._regs[2 * i + 1])

    def start(self, group: int | str = 0) -> int:
        """Python index where a group starts, or -1 if it did not participate
        (as ``re`` does)."""
        return self._boundary(group, 0)

    def end(self, group: int | str = 0) -> int:
        """Python index where a group ends, or -1 if it did not participate
        (as ``re`` does)."""
        return self._boundary(group, 1)

    def _boundary(self, group: int | str, which: int) -> int:
        # Each end on its own: a group may start at a Python index and end
        # inside a surrogate pair, or the other way round.
        i = self._group_index(group)
        if i is None or self._regs[2 * i] < 0:
            return -1
        return self._text.to_python(self._regs[2 * i + which])

    @property
    def indices(self) -> list[tuple[int, int] | None] | None:
        """The ``d`` flag's ``indices`` array: each group's span, or None
        without the ``d`` flag."""
        if not self._regexp.has_indices:
            return None
        return [self.span(i) for i in range(len(self))]

    @property
    def indices_groups(self) -> dict[str, tuple[int, int] | None] | None:
        """``indices.groups``: each named group's span, or None (without the
        ``d`` flag or without named groups)."""
        if not self._regexp.has_indices:
            return None
        names = self._regexp._program.group_names
        if not any(name is not None for name in names):
            return None
        out: dict[str, tuple[int, int] | None] = {}
        for i, name in enumerate(names, start=1):
            if name is None:
                continue
            span = self.span(i)
            if span is not None or name not in out:
                out[name] = span
        return out

    def _group_index(self, group: int | str) -> int | None:
        if isinstance(group, str):
            names = self._regexp._program.group_names
            found = [i for i, name in enumerate(names, start=1) if name == group]
            if not found:
                raise KeyError(group)
            for i in found:
                if self._regs[2 * i] >= 0:
                    return i
            return found[0]
        count = len(self._regs) // 2
        if not 0 <= group < count:
            raise IndexError("no such group")
        return group


class RegExp:
    """A compiled ECMAScript regular expression.

    Like a JavaScript RegExp object it carries ``last_index``, which ``exec``
    and the methods built on it read and update when the ``g`` or ``y`` flag
    is set, so an instance is not safe to share between threads that match
    with it concurrently.
    """

    __slots__ = (
        "_cache",
        "_entry_limit",
        "_flags",
        "_global",
        "_last_index",
        "_last_unit",
        "_native",
        "_pattern",
        "_program",
        "_step_limit",
        "_sticky",
        "_syntax",
        "_tracks",
        "_unicode",
    )

    def __init__(
        self,
        pattern: str,
        flags: str | Flags = "",
        *,
        syntax: Syntax = Syntax.ANNEX_B,
        step_limit: int | None = None,
        entry_limit: int | None = None,
    ) -> None:
        if not isinstance(pattern, str):
            raise TypeError(f"pattern must be a str, not {type(pattern).__name__}")
        if not isinstance(syntax, Syntax):
            raise TypeError("syntax must be a pyecma262.Syntax")
        if type(flags) is str or type(flags) is Flags:
            parsed_flags, global_, sticky, unicode = _flag_info(flags)
        else:
            parsed_flags, global_, sticky, unicode = _read_flags(flags)
        for name, value in (("step_limit", step_limit), ("entry_limit", entry_limit)):
            if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value <= 0):
                raise ValueError(f"{name} must be a positive int or None")
        self._pattern = pattern
        self._flags = parsed_flags
        self._syntax = syntax
        if type(pattern) is str and len(pattern) <= _MAX_CACHED_PATTERN:
            self._program, self._native = _compiled(pattern, parsed_flags, syntax, _bridge.native is not None)
        else:
            self._program, self._native = _compile(pattern, parsed_flags, syntax, _bridge.native is not None)
        # Flag tests as plain booleans: IntFlag operations are slow.
        self._global = global_
        self._sticky = sticky
        self._tracks = global_ or sticky
        self._unicode = unicode
        self._last_index = 0
        self._last_unit: int | None = None
        self._step_limit = step_limit
        self._entry_limit = entry_limit
        self._cache: _Text | None = None

    # ------------------------------------------------------------ properties

    @property
    def pattern(self) -> str:
        """The pattern text exactly as given."""
        return self._pattern

    @property
    def source(self) -> str:
        """The pattern as JavaScript's ``source`` shows it (EscapeRegExpPattern)."""
        return _escape_pattern(self._pattern)

    @property
    def flags(self) -> str:
        """The flags in canonical order (``"dgimsuvy"``)."""
        return str(self._flags)

    @property
    def flag_set(self) -> Flags:
        return self._flags

    @property
    def syntax(self) -> Syntax:
        return self._syntax

    has_indices = property(lambda self: bool(self._flags & Flags.HAS_INDICES), doc="The ``d`` flag.")
    global_ = property(lambda self: bool(self._flags & Flags.GLOBAL), doc="The ``g`` flag.")
    ignore_case = property(lambda self: bool(self._flags & Flags.IGNORE_CASE), doc="The ``i`` flag.")
    multiline = property(lambda self: bool(self._flags & Flags.MULTILINE), doc="The ``m`` flag.")
    dot_all = property(lambda self: bool(self._flags & Flags.DOT_ALL), doc="The ``s`` flag.")
    unicode = property(lambda self: bool(self._flags & Flags.UNICODE), doc="The ``u`` flag.")
    unicode_sets = property(lambda self: bool(self._flags & Flags.UNICODE_SETS), doc="The ``v`` flag.")
    sticky = property(lambda self: bool(self._flags & Flags.STICKY), doc="The ``y`` flag.")

    @property
    def group_count(self) -> int:
        return self._program.group_count

    @property
    def group_names(self) -> list[str]:
        """The distinct group names, in order of first appearance."""
        out: list[str] = []
        for name in self._program.group_names:
            if name is not None and name not in out:
                out.append(name)
        return out

    @property
    def last_index(self) -> int:
        """JavaScript's ``lastIndex``, as a Python index into the last string matched.

        Without ``u``/``v`` a match can end between the halves of a surrogate
        pair. ``last_index`` then has no Python value and reading it raises
        SurrogateSplitError, but matching continues from there exactly as in
        JavaScript.
        """
        if self._last_unit is not None:
            raise SurrogateSplitError("last_index falls inside a surrogate pair, which has no Python index")
        return self._last_index

    @last_index.setter
    def last_index(self, value: int) -> None:
        if not isinstance(value, int) or isinstance(value, bool):
            raise TypeError("last_index must be an int")
        self._last_index = max(value, 0)
        self._last_unit = None

    def _read_last(self, text: _Text) -> int:
        """``last_index`` in matcher indices for ``text``."""
        if self._last_unit is not None:
            # Only a pattern without u/v produces such a position, and for it
            # matcher indices are code unit indices.
            return self._last_unit
        return text.from_python(self._last_index)

    def _write_last(self, text: _Text, v: int) -> None:
        p = v if text.v2p is None else text.v2p[v]
        if p < 0:
            self._last_unit = v
        else:
            self._last_index = p
            self._last_unit = None

    def __repr__(self) -> str:
        return f"pyecma262.RegExp({self._pattern!r}, {self.flags!r})"

    # ------------------------------------------------------------ machinery

    def _text(self, s: str) -> _Text:
        if not isinstance(s, str):
            raise TypeError(f"expected a str, not {type(s).__name__}")
        cached = self._cache
        if cached is not None and cached.s is s:
            return cached
        text = _Text(s, self._unicode)
        self._cache = text
        return text

    def _budget(self, text: _Text) -> _vm.Budget:
        return _vm.Budget(*self._limits(text.n))

    def _seek(self, text: _Text, start: int, sticky: bool) -> int:
        """Where a search from ``start`` can first match, as far as the
        literal prefix every match begins with shows, or -1 when it cannot
        match at all. The Python matcher skips to the same place at no cost
        in steps, so finding it with ``str.find`` first changes nothing but
        the time taken: no match is found without building the character
        list. The native matcher does not use it: converting the string and
        searching with ``memmem`` is several times faster than ``str.find``."""
        program = self._program
        if not program.prefix or sticky or text.v2p is not None:
            return start
        i = text.s.find(program.prefix_str, start)
        if i < 0 or i > text.n - program.min_length:
            return -1
        return i

    def _run(self, text: _Text, start: int, sticky: bool, budget: _vm.Budget) -> list[int] | None:
        """One match from ``start``, on whichever matcher is in use."""
        prog = self._native
        if prog is None:
            start = self._seek(text, start, sticky)
            if start < 0:
                return None
            return _vm.execute(self._program, text.chars, start, sticky, budget, text.s if text.v2p is None else None)
        regs: list[int] | None
        left: int
        regs, left = _bridge.native.exec(
            prog, text.native_input(), start, sticky, budget.steps, budget.max_entries, _vm._MEMO_AFTER
        )
        _charge(budget, left)
        return regs

    def _exec_at(self, text: _Text, last: int, budget: _vm.Budget) -> list[int] | None:
        """RegExpBuiltinExec's matching, in matcher indices: the match found
        from ``last`` (honouring ``y``), without touching ``last_index``."""
        if last > text.n:
            return None
        return self._run(text, last, self._sticky, budget)

    def _exec_all(self, text: _Text, budget: _vm.Budget) -> list[int]:
        """The registers of every match of a global search from 0, one after
        another (``2 * (group_count + 1)`` per match)."""
        prog = self._native
        if prog is not None:
            flat: list[int]
            left: int
            flat, left = _bridge.native.exec_all(
                prog,
                text.native_input(),
                0,
                self._sticky,
                sys.maxsize,
                budget.steps,
                budget.max_entries,
                _vm._MEMO_AFTER,
            )
            _charge(budget, left)
            return flat
        out: list[int] = []
        last = 0
        while True:
            regs = self._exec_at(text, last, budget)
            if regs is None:
                return out
            out.extend(regs)
            last = regs[1] + 1 if regs[0] == regs[1] else regs[1]

    def _builtin_exec(self, text: _Text, budget: _vm.Budget) -> list[int] | None:
        """RegExpBuiltinExec, including its reads and writes of ``last_index``."""
        tracks = self._global or self._sticky
        last = self._read_last(text) if tracks else 0
        regs = self._exec_at(text, last, budget)
        if tracks:
            self._write_last(text, 0 if regs is None else regs[1])
        return regs

    def _once(self, string: str, tracks: bool, want_text: bool = True) -> tuple[_Text | None, list[int] | None]:
        """One match, as RegExpBuiltinExec finds it when ``tracks`` (reading
        and writing ``last_index`` under ``g`` or ``y``), or from 0 without
        touching ``last_index``: the prepared string (None when there is no
        match, or when not ``want_text`` and it was not needed; a short ASCII
        string's indices are its matcher indices) and the registers. The
        native paths are written out in full: they are what a single exec,
        test or search costs."""
        prog = self._native
        if prog is None:
            text = self._text(string)
            budget = self._budget(text)
            if tracks:
                return text, self._builtin_exec(text, budget)
            return text, self._exec_at(text, 0, budget)
        cached = self._cache
        if cached is not None and cached.s is string:
            text = cached
        elif type(string) is str and len(string) <= _ASCII_MAX and string.isascii():
            # A short ASCII string is matched in place, without preparing it:
            # its indices are matcher indices.
            n = len(string)
            if tracks:
                last = self._last_index if self._last_unit is None else self._last_unit
            else:
                last = 0
            regs: list[int] | None = None
            if last <= n:
                # As _limits computes them (a limit is never 0), inline here
                # and below: these lines are what a single exec costs.
                steps = self._step_limit or DEFAULT_STEP_LIMIT + STEPS_PER_CHARACTER * n
                entries = self._entry_limit or DEFAULT_ENTRY_LIMIT + 2 * n
                left: int
                regs, left = _native_exec_ascii(prog, string, last, self._sticky, steps, entries, _vm._MEMO_AFTER)
                if left < 0:
                    raise _vm.Budget(steps, entries).exceeded()
            if tracks:
                self._last_index = 0 if regs is None else regs[1]
                self._last_unit = None
            if regs is None or not want_text:
                return None, regs
            text = self._cache = _Text(string, self._unicode)
            return text, regs
        else:
            text = self._text(string)
        n = text.n
        last = self._read_last(text) if tracks else 0
        regs = None
        if last <= n:
            steps = self._step_limit or DEFAULT_STEP_LIMIT + STEPS_PER_CHARACTER * n
            entries = self._entry_limit or DEFAULT_ENTRY_LIMIT + 2 * n
            regs, left = _native_exec(prog, text.native_input(), last, self._sticky, steps, entries, _vm._MEMO_AFTER)
            if left < 0:
                raise _vm.Budget(steps, entries).exceeded()
        if tracks:
            self._write_last(text, 0 if regs is None else regs[1])
        return text, regs

    def _limits(self, n: int) -> tuple[int, int]:
        """The step and entry budgets of an operation on ``n`` characters."""
        steps = self._step_limit
        if steps is None:
            steps = DEFAULT_STEP_LIMIT + STEPS_PER_CHARACTER * n
        entries = self._entry_limit
        if entries is None:
            entries = DEFAULT_ENTRY_LIMIT + 2 * n
        return steps, entries

    # ------------------------------------------------------------ methods

    def exec(self, string: str) -> Match | None:
        """``RegExp.prototype.exec``: the next match, or None."""
        text, regs = self._once(string, self._tracks)
        if regs is None:
            return None
        assert text is not None
        return Match(self, text, regs)

    def test(self, string: str) -> bool:
        """``RegExp.prototype.test``."""
        return self._once(string, self._tracks, want_text=False)[1] is not None

    def match(self, string: str) -> Match | list[str] | None:
        """``RegExp.prototype[Symbol.match]`` (what ``string.match(re)`` does).

        Without ``g`` this is ``exec``. With it, the list of every matched
        string, or None if there are none.
        """
        if not self._global:
            return self.exec(string)
        text = self._text(string)
        budget = self._budget(text)
        self._write_last(text, 0)
        if self._native is not None and text.v2p is None:
            # The native matcher builds the strings itself.
            strs: list[str] | None
            left: int
            strs, left = _bridge.native.match_strs(
                self._native, text.native_input(), self._sticky, budget.steps, budget.max_entries, _vm._MEMO_AFTER
            )
            _charge(budget, left)
            assert strs is not None
            self._write_last(text, 0)
            return strs or None
        flat = self._exec_all(text, budget)
        self._write_last(text, 0)
        k = 2 * (self._program.group_count + 1)
        starts, ends = flat[0::k], flat[1::k]
        substring = text.substring
        out = [substring(a, b) for a, b in zip(starts, ends, strict=True)]
        return out or None

    def match_all(self, string: str) -> Iterator[Match]:
        """``RegExp.prototype[Symbol.matchAll]``: an iterator of matches.

        Like JavaScript it iterates a copy of this RegExp that starts at
        ``last_index``, so this object's ``last_index`` is not changed. Without
        ``g`` it yields at most one match (``String.prototype.matchAll``
        rejects such a RegExp; this method, like ``RegExp.prototype
        [Symbol.matchAll]``, does not).
        """
        text = self._text(string)
        start = self._read_last(text)
        return self._iterate(text, start)

    def _iterate(self, text: _Text, last: int) -> Iterator[Match]:
        budget = self._budget(text)
        tracks = self._global or self._sticky
        global_ = self._global
        prog = self._native
        if prog is not None and global_:
            # Matches come from the native matcher in batches that grow, so
            # that a consumer who stops early does not pay for the rest. A
            # budget that runs out is reported once the matches found before
            # it have been yielded, where the one-at-a-time search would.
            k = 2 * (self._program.group_count + 1)
            batch = 16
            while True:
                flat: list[int]
                left: int
                flat, left = _bridge.native.exec_all(
                    prog,
                    text.native_input(),
                    last,
                    self._sticky,
                    batch,
                    budget.steps,
                    budget.max_entries,
                    _vm._MEMO_AFTER,
                )
                for i in range(0, len(flat), k):
                    yield Match(self, text, flat[i : i + k])
                _charge(budget, left)
                if len(flat) < batch * k:
                    return
                last = flat[-k + 1] + 1 if flat[-k] == flat[-k + 1] else flat[-k + 1]
                batch = min(batch * 4, 4096)
        while True:
            regs = self._exec_at(text, last if tracks else 0, budget)
            if regs is None:
                return
            yield Match(self, text, regs)
            if not global_:
                return
            last = regs[1] + 1 if regs[0] == regs[1] else regs[1]

    def search(self, string: str) -> int:
        """``RegExp.prototype[Symbol.search]``: the index of the first match, or -1.

        ``last_index`` is used as 0 and left unchanged.
        """
        text, regs = self._once(string, False, want_text=False)
        if regs is None:
            return -1
        # Without the prepared string, the indices are Python indices.
        return regs[0] if text is None else text.to_python(regs[0])

    def replace(self, string: str, replacement: str | Callable[[Match], str]) -> str:
        """``RegExp.prototype[Symbol.replace]``.

        ``replacement`` is a template string (``$&``, ``$1``, ``$<name>``,
        ``$$``, ``$``` and ``$'`` are substituted as in JavaScript) or a
        function, which is called with each Match and returns its
        replacement. Without ``g`` only the first match is replaced.
        """
        text = self._text(string)
        if not callable(replacement) and not isinstance(replacement, str):
            raise TypeError("replacement must be a str or a callable")
        budget = self._budget(text)
        if self._global and self._native is not None and text.v2p is None and isinstance(replacement, str):
            # The native matcher builds the new string itself.
            tokens = _parse_template(replacement, self._program.group_count, self._program.group_names)
            self._write_last(text, 0)
            new: str | None
            left: int
            new, left = _bridge.native.replace_strs(
                self._native,
                text.native_input(),
                [_native_token(t) for t in tokens],
                self._sticky,
                budget.steps,
                budget.max_entries,
                _vm._MEMO_AFTER,
            )
            _charge(budget, left)
            self._write_last(text, 0)
            return string if new is None else new
        matches: list[list[int]] = []
        if self._global:
            self._write_last(text, 0)
            flat = self._exec_all(text, budget)
            self._write_last(text, 0)
            k = 2 * (self._program.group_count + 1)
            matches = [flat[i : i + k] for i in range(0, len(flat), k)]
        else:
            regs = self._builtin_exec(text, budget)
            if regs is not None:
                matches.append(regs)
        if not matches:
            return string
        n = text.n
        substring = text.substring
        pieces: list[str] = []
        nxt = 0
        if callable(replacement):
            append = pieces.append
            s = text.s if text.v2p is None else None
            for regs in matches:
                rep = replacement(Match(self, text, regs))
                if rep.__class__ is not str and not isinstance(rep, str):
                    raise TypeError(f"the replacement function returned {type(rep).__name__}, not str")
                append(substring(nxt, regs[0]) if s is None else s[nxt : regs[0]])
                append(rep)
                nxt = regs[1]
        else:
            tokens = _parse_template(replacement, self._program.group_count, self._program.group_names)
            for regs in matches:
                pieces.append(substring(nxt, regs[0]))
                for t in tokens:
                    if isinstance(t, str):
                        pieces.append(t)
                        continue
                    if isinstance(t, tuple):
                        # $<name>: the group of that name that participated.
                        g = -1
                        for i in t:
                            if regs[2 * i] >= 0:
                                g = i
                        if g < 0:
                            continue
                    else:
                        g = t
                    if g >= 0:
                        a = regs[2 * g]
                        if a >= 0:
                            pieces.append(substring(a, regs[2 * g + 1]))
                    elif g == _PREFIX:
                        pieces.append(substring(0, regs[0]))
                    else:
                        pieces.append(substring(regs[1], n))
                nxt = regs[1]
        pieces.append(substring(nxt, n))
        return "".join(pieces)

    def split(self, string: str, limit: int | None = None) -> list[str | None]:
        """``RegExp.prototype[Symbol.split]`` (what ``string.split(re)`` does).

        Captures are spliced into the result (None for those that did not
        participate). ``limit`` is converted as JavaScript's ToUint32 does, so
        a negative limit means no limit; ``last_index`` and the ``g`` and
        ``y`` flags are ignored.
        """
        if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool)):
            raise TypeError("limit must be an int or None")
        lim = 2**32 - 1 if limit is None else limit % 2**32
        out: list[str | None] = []
        if lim == 0:
            return out
        text = self._text(string)
        budget = self._budget(text)
        prog = self._program
        size = text.n
        if size == 0:
            if self._run(text, 0, True, budget) is not None:
                return out
            return [string]
        p = q = 0
        ncap = prog.group_count
        if self._native is not None and text.v2p is None:
            # The native matcher builds the pieces itself.
            pieces: list[str | None] | None
            left: int
            pieces, left = _bridge.native.split_strs(
                self._native, text.native_input(), lim, budget.steps, budget.max_entries, _vm._MEMO_AFTER
            )
            _charge(budget, left)
            assert pieces is not None
            return pieces
        if self._native is not None:
            qs, flat, left = _bridge.native.split(
                self._native, text.native_input(), lim, budget.steps, budget.max_entries, _vm._MEMO_AFTER
            )
            _charge(budget, left)
            k = 2 * (ncap + 1)
            for j, q in enumerate(qs):
                regs = flat[j * k : (j + 1) * k]
                out.append(text.substring(p, q))
                if len(out) == lim:
                    return out
                p = min(regs[1], size)
                for i in range(1, ncap + 1):
                    s = regs[2 * i]
                    out.append(None if s < 0 else text.substring(s, regs[2 * i + 1]))
                    if len(out) == lim:
                        return out
            out.append(text.substring(p, size))
            return out
        while q < size:
            regs = _vm.execute(prog, text.chars, q, True, budget)
            if regs is None:
                q += 1
                continue
            e = min(regs[1], size)
            if e == p:
                q += 1
                continue
            out.append(text.substring(p, q))
            if len(out) == lim:
                return out
            p = e
            for i in range(1, ncap + 1):
                s = regs[2 * i]
                out.append(None if s < 0 else text.substring(s, regs[2 * i + 1]))
                if len(out) == lim:
                    return out
            q = p
        out.append(text.substring(p, size))
        return out


def _charge(budget: _vm.Budget, left: int) -> None:
    """Records what a native call left of the budget; raises if it ran out."""
    if left < 0:
        budget.steps = -1
        raise budget.exceeded()
    budget.steps = left


_PREFIX = -1  # $`
_SUFFIX = -2  # $'

Token = str | int | tuple[int, ...]


def _native_token(t: Token) -> tuple[int, list[int]]:
    """A template token as native.replace_strs takes it."""
    if isinstance(t, str):
        return (-3, [ord(c) for c in t])
    if isinstance(t, tuple):
        return (-4, list(t))
    return (t, [])


def _parse_template(template: str, ncap: int, names: list[str | None]) -> list[Token]:
    """GetSubstitution's reading of a replacement template, done once for all
    matches: literal text, a group number (0 for ``$&``), ``_PREFIX`` or
    ``_SUFFIX``, or for ``$<name>`` the numbers of the groups of that name."""
    if "$" not in template:
        return [template] if template else []
    has_names = any(name is not None for name in names)
    out: list[Token] = []
    i = 0
    n = len(template)
    while i < n:
        j = template.find("$", i)
        if j < 0:
            out.append(template[i:])
            break
        if j > i:
            out.append(template[i:j])
        i = j
        nxt = template[i + 1] if i + 1 < n else ""
        if nxt == "$":
            out.append("$")
            i += 2
        elif nxt == "`":
            out.append(_PREFIX)
            i += 2
        elif nxt == "&":
            out.append(0)
            i += 2
        elif nxt == "'":
            out.append(_SUFFIX)
            i += 2
        elif "0" <= nxt <= "9":
            two = i + 2 < n and "0" <= template[i + 2] <= "9"
            index = int(template[i + 1 : i + 3]) if two else int(nxt)
            width = 2 if two else 1
            if two and index > ncap:
                index = int(nxt)
                width = 1
            if 1 <= index <= ncap:
                out.append(index)
            else:
                out.append(template[i : i + 1 + width])
            i += 1 + width
        elif nxt == "<":
            gt = template.find(">", i)
            if gt < 0 or not has_names:
                out.append("$<")
                i += 2
            else:
                name = template[i + 2 : gt]
                out.append(tuple(g for g, x in enumerate(names, start=1) if x == name))
                i = gt + 1
        else:
            out.append("$")
            i += 1
    return out


_LINE_TERMINATORS = {
    "\n": "\\n",
    "\r": "\\r",
    "\N{LINE SEPARATOR}": "\\u2028",
    "\N{PARAGRAPH SEPARATOR}": "\\u2029",
}


def _escape_pattern(pattern: str) -> str:
    """EscapeRegExpPattern, as V8 does it: ``/`` outside a class and line
    terminators are escaped, and the empty pattern is ``(?:)``."""
    if not pattern:
        return "(?:)"
    out: list[str] = []
    in_class = False
    escaped = False
    for ch in pattern:
        if escaped:
            escaped = False
            if ch in _LINE_TERMINATORS:
                out.append(_LINE_TERMINATORS[ch][1:])
                continue
            out.append(ch)
            continue
        if ch == "\\":
            escaped = True
        elif ch == "[":
            in_class = True
        elif ch == "]":
            in_class = False
        elif ch == "/" and not in_class:
            out.append("\\/")
            continue
        elif ch in _LINE_TERMINATORS:
            out.append(_LINE_TERMINATORS[ch])
            continue
        out.append(ch)
    return "".join(out)


_OTHER_PUNCTUATORS = frozenset(",-=<>#&!%:;@~'`\"")
_CONTROL = {"\t": "t", "\n": "n", "\v": "v", "\f": "f", "\r": "r"}
_SYNTAX = frozenset("^$\\.*+?()[]{}|/")


def escape(string: str) -> str:
    """``RegExp.escape``: ``string`` escaped for use as a literal in a pattern."""
    if not isinstance(string, str):
        raise TypeError(f"expected a str, not {type(string).__name__}")
    ws = U.white_space_ranges()
    ws_split = ([lo for lo, _ in ws], [hi for _, hi in ws])
    out: list[str] = []
    i = 0
    n = len(string)
    while i < n:
        ch = string[i]
        cp = ord(ch)
        width = 1
        if 0xD800 <= cp <= 0xDBFF and i + 1 < n and 0xDC00 <= ord(string[i + 1]) <= 0xDFFF:
            # A surrogate pair stored as two Python characters is one code point.
            cp = 0x10000 + ((cp - 0xD800) << 10) + (ord(string[i + 1]) - 0xDC00)
            width = 2
        if not out and cp < 0x80 and (ch.isdigit() or ch.isalpha()):
            out.append(f"\\x{cp:02x}")
        elif ch in _SYNTAX:
            out.append("\\" + ch)
        elif ch in _CONTROL:
            out.append("\\" + _CONTROL[ch])
        elif ch in _OTHER_PUNCTUATORS or U.contains(ws_split, cp) or (width == 1 and 0xD800 <= cp <= 0xDFFF):
            if cp <= 0xFF:
                out.append(f"\\x{cp:02x}")
            elif cp <= 0xFFFF:
                out.append(f"\\u{cp:04x}")
            else:
                hi = 0xD800 + ((cp - 0x10000) >> 10)
                lo = 0xDC00 + ((cp - 0x10000) & 0x3FF)
                out.append(f"\\u{hi:04x}\\u{lo:04x}")
        else:
            out.append(string[i : i + width])
        i += width
    return "".join(out)


def compile(
    pattern: str,
    flags: str | Flags = "",
    *,
    syntax: Syntax = Syntax.ANNEX_B,
    step_limit: int | None = None,
    entry_limit: int | None = None,
) -> RegExp:
    """Compiles an ECMAScript pattern; ``RegExp(pattern, flags, ...)`` does the same."""
    return RegExp(pattern, flags, syntax=syntax, step_limit=step_limit, entry_limit=entry_limit)
