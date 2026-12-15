"""Unicode queries the engine needs, backed by the generated ``_unicode_tables``.

Nothing here consults ``unicodedata``: its version follows the running Python,
so the answers would change with the interpreter. The tables are pinned to one
Unicode version instead (``UNICODE_VERSION``).

Code point sets are lists of inclusive ``(lo, hi)`` ranges, sorted, disjoint
and non-adjacent.
"""

from __future__ import annotations

import base64
from bisect import bisect_left, bisect_right
from functools import cache

from . import _unicode_tables as _t

UNICODE_VERSION: str = _t.UNICODE_VERSION
MAX_CODE_POINT = 0x10FFFF

Ranges = list[tuple[int, int]]


def _varints(encoded: str) -> list[int]:
    data = base64.b64decode(encoded)
    out: list[int] = []
    append = out.append
    value = 0
    shift = 0
    for b in data:
        value |= (b & 0x7F) << shift
        if b & 0x80:
            shift += 7
        else:
            append(value)
            value = 0
            shift = 0
    if shift:
        raise ValueError("truncated varint table")
    return out


def _decode_ranges(encoded: str) -> Ranges:
    vals = _varints(encoded)
    out: Ranges = []
    prev = 0
    for i in range(0, len(vals), 2):
        start = prev + vals[i]
        end = start + vals[i + 1]
        out.append((start, end))
        prev = end + 1
    return out


def _decode_sequences(encoded: str) -> list[tuple[int, ...]]:
    vals = _varints(encoded)
    out: list[tuple[int, ...]] = []
    i = 0
    while i < len(vals):
        n = vals[i]
        out.append(tuple(vals[i + 1 : i + 1 + n]))
        i += 1 + n
    return out


def _decode_gaps(encoded: str) -> list[int]:
    out: list[int] = []
    prev = 0
    for gap in _varints(encoded):
        prev += gap
        out.append(prev)
    return out


# ------------------------------------------------------------------ properties


@cache
def general_category(value: str) -> Ranges | None:
    key = _t.GENERAL_CATEGORY_SPELLINGS.get(value)
    return None if key is None else _decode_ranges(_t.GENERAL_CATEGORY[key])


@cache
def script(value: str) -> Ranges | None:
    key = _t.SCRIPT_SPELLINGS.get(value)
    return None if key is None else _decode_ranges(_t.SCRIPT[key])


@cache
def script_extensions(value: str) -> Ranges | None:
    key = _t.SCRIPT_SPELLINGS.get(value)
    return None if key is None else _decode_ranges(_t.SCRIPT_EXTENSIONS[key])


@cache
def binary_property(name: str) -> Ranges | None:
    key = _t.BINARY_SPELLINGS.get(name)
    return None if key is None else _decode_ranges(_t.BINARY[key])


def resolve_property(expression: str) -> Ranges | None:
    """The code points of the body of ``\\p{...}``, or None if ECMA-262 rejects it.

    ``Name=Value`` is accepted for General_Category, Script and
    Script_Extensions under each of their spellings; a lone name must be a
    General_Category value or a binary property. Matching is exact, as the
    specification requires: ``Lu`` resolves, ``lu`` does not. Properties of
    strings are not resolved here (see ``resolve_property_of_strings``).
    """
    if "=" in expression:
        name, _, value = expression.partition("=")
        if name in ("General_Category", "gc"):
            return general_category(value)
        if name in ("Script", "sc"):
            return script(value)
        if name in ("Script_Extensions", "scx"):
            return script_extensions(value)
        return None
    gc = general_category(expression)
    if gc is not None:
        return gc
    return binary_property(expression)


@cache
def resolve_property_of_strings(name: str) -> tuple[tuple[int, ...], ...] | None:
    """The members of a property of strings (``v`` flag only), or None."""
    encoded = _t.STRING_PROPERTIES.get(name)
    return None if encoded is None else tuple(_decode_sequences(encoded))


def is_property_of_strings(name: str) -> bool:
    return name in _t.STRING_PROPERTIES


# ------------------------------------------------------------------ case


def _mapping(keys: list[int], values: list[int]) -> dict[int, int]:
    if len(keys) != len(values):
        raise ValueError("mapping table is corrupt")
    return dict(zip(keys, values, strict=True))


@cache
def _simple_fold() -> dict[int, int]:
    return _mapping(_decode_gaps(_t.SIMPLE_FOLD_KEYS), _varints(_t.SIMPLE_FOLD_VALUES))


@cache
def _legacy_canon() -> dict[int, int]:
    return _mapping(_decode_gaps(_t.LEGACY_CANON_KEYS), _varints(_t.LEGACY_CANON_VALUES))


def simple_case_fold(cp: int) -> int:
    """scf: CaseFolding.txt statuses C and S."""
    return _simple_fold().get(cp, cp)


def canonicalize_table(unicode_mode: bool) -> dict[int, int]:
    """ECMA-262 Canonicalize under ignoreCase, as a table of the changed code points.

    With ``u``/``v`` it is simple case folding; otherwise the legacy rule
    (full uppercase, kept only when it is one code unit and does not map
    non-ASCII to ASCII), defined for code units only.
    """
    return _simple_fold() if unicode_mode else _legacy_canon()


class CaseClasses:
    """The equivalence classes of Canonicalize, for closing a set under case.

    ``members`` is every code point that shares its Canonicalize value with
    another, sorted; ``class_of`` maps each to the tuple of its class.
    """

    __slots__ = ("class_of", "members")

    def __init__(self, encoded: str) -> None:
        self.class_of: dict[int, tuple[int, ...]] = {}
        for cls in _decode_sequences(encoded):
            for cp in cls:
                self.class_of[cp] = cls
        self.members = sorted(self.class_of)


@cache
def case_classes(unicode_mode: bool) -> CaseClasses:
    return CaseClasses(_t.FOLD_CLASSES if unicode_mode else _t.LEGACY_CLASSES)


def close_over_case(ranges: Ranges, unicode_mode: bool) -> Ranges:
    """Adds to a set every code point case-equivalent to one of its members.

    A character then matches ``/[set]/i`` exactly when it is in the closed set,
    which is the CharacterSetMatcher rule "some member canonicalizes as the
    input does". Only code points with a case partner can contribute, and those
    are found by searching the sorted member list once per range, so a range as
    large as ``\\p{Any}`` costs a walk over a few thousand entries, not a
    million.
    """
    if not ranges:
        return ranges
    classes = case_classes(unicode_mode)
    members = classes.members
    extra: list[tuple[int, int]] = []
    for lo, hi in ranges:
        i = bisect_left(members, lo)
        j = bisect_right(members, hi)
        for k in range(i, j):
            for cp in classes.class_of[members[k]]:
                extra.append((cp, cp))
    if not extra:
        return ranges
    return normalize(list(ranges) + extra)


# ------------------------------------------------------------------ identifiers


def is_id_start(cp: int) -> bool:
    """ECMA-262 IdentifierStartChar: ID_Start, ``$`` or ``_``."""
    if cp < 0x80:
        return cp == 0x24 or cp == 0x5F or 0x41 <= cp <= 0x5A or 0x61 <= cp <= 0x7A
    return contains(_id_start(), cp)


def is_id_continue(cp: int) -> bool:
    """ECMA-262 IdentifierPartChar: ID_Continue, ``$``, ZWNJ or ZWJ."""
    if cp < 0x80:
        return cp == 0x24 or cp == 0x5F or 0x30 <= cp <= 0x39 or 0x41 <= cp <= 0x5A or 0x61 <= cp <= 0x7A
    if cp == 0x200C or cp == 0x200D:
        return True
    return contains(_id_continue(), cp)


def is_unicode_id_start(cp: int) -> bool:
    """The ID_Start property alone (UnicodeIDStart)."""
    return contains(_id_start(), cp)


def is_unicode_id_continue(cp: int) -> bool:
    """The ID_Continue property alone (UnicodeIDContinue)."""
    return contains(_id_continue(), cp)


@cache
def _id_start() -> tuple[list[int], list[int]]:
    r = binary_property("ID_Start")
    assert r is not None
    return [lo for lo, _ in r], [hi for _, hi in r]


@cache
def _id_continue() -> tuple[list[int], list[int]]:
    r = binary_property("ID_Continue")
    assert r is not None
    return [lo for lo, _ in r], [hi for _, hi in r]


# ------------------------------------------------------------------ lexical sets


@cache
def white_space_ranges() -> Ranges:
    """WhiteSpace and LineTerminator: what ``\\s`` matches.

    TAB, VT, FF, ZWNBSP and every Space_Separator (Zs) code point, which is
    taken from the pinned tables rather than listed, plus LF, CR, LS and PS.
    """
    zs = general_category("Zs")
    assert zs is not None
    return normalize([(0x09, 0x0D), (0xFEFF, 0xFEFF), (0x2028, 0x2029), *zs])


@cache
def word_characters(unicode_mode: bool, ignore_case: bool) -> Ranges:
    """ECMA-262 WordCharacters: ``[0-9A-Za-z_]`` plus, under ``u``/``v`` with
    ``i``, every character that canonicalizes into that set (U+017F and
    U+212A in current Unicode)."""
    basic: Ranges = [(0x30, 0x39), (0x41, 0x5A), (0x5F, 0x5F), (0x61, 0x7A)]
    if not ignore_case:
        return basic
    split = ([lo for lo, _ in basic], [hi for _, hi in basic])
    extra = [
        (cp, cp)
        for cp, canon in canonicalize_table(unicode_mode).items()
        if contains(split, canon) and not contains(split, cp)
    ]
    return normalize(basic + extra)


def is_white_space_or_line_terminator(cp: int) -> bool:
    return contains(_white_space_split(), cp)


@cache
def _white_space_split() -> tuple[list[int], list[int]]:
    r = white_space_ranges()
    return [lo for lo, _ in r], [hi for _, hi in r]


def is_line_terminator(cp: int) -> bool:
    return cp == 0x0A or cp == 0x0D or cp == 0x2028 or cp == 0x2029


# ------------------------------------------------------------------ range algebra


def contains(split: tuple[list[int], list[int]], cp: int) -> bool:
    starts, ends = split
    i = bisect_right(starts, cp) - 1
    return i >= 0 and cp <= ends[i]


def normalize(ranges: list[tuple[int, int]]) -> Ranges:
    """Sorts and merges overlapping or adjacent ranges."""
    out: Ranges = []
    for lo, hi in sorted(ranges):
        if out and lo <= out[-1][1] + 1:
            if hi > out[-1][1]:
                out[-1] = (out[-1][0], hi)
        else:
            out.append((lo, hi))
    return out


def complement(ranges: Ranges, top: int = MAX_CODE_POINT) -> Ranges:
    out: Ranges = []
    nxt = 0
    for lo, hi in ranges:
        if lo > top:
            break
        if lo > nxt:
            out.append((nxt, lo - 1))
        nxt = max(nxt, hi + 1)
    if nxt <= top:
        out.append((nxt, top))
    return out


def intersect(a: Ranges, b: Ranges) -> Ranges:
    out: Ranges = []
    i = j = 0
    while i < len(a) and j < len(b):
        lo = max(a[i][0], b[j][0])
        hi = min(a[i][1], b[j][1])
        if lo <= hi:
            out.append((lo, hi))
        if a[i][1] < b[j][1]:
            i += 1
        else:
            j += 1
    return out


def union(a: Ranges, b: Ranges) -> Ranges:
    return normalize(a + b)


def subtract(a: Ranges, b: Ranges) -> Ranges:
    return intersect(a, complement(b))
