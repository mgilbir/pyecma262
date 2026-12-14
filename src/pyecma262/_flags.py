"""ECMA-262 regular expression flags."""

from __future__ import annotations

import enum

from ._errors import RegExpSyntaxError


class Flags(enum.IntFlag):
    """The flags of a regular expression.

    ``str(flags)`` is the canonical flag string, in the order JavaScript's
    ``RegExp.prototype.flags`` uses (``dgimsuvy``).
    """

    HAS_INDICES = 1  # d
    GLOBAL = 2  # g
    IGNORE_CASE = 4  # i
    MULTILINE = 8  # m
    DOT_ALL = 16  # s
    UNICODE = 32  # u
    UNICODE_SETS = 64  # v
    STICKY = 128  # y

    @classmethod
    def parse(cls, text: str) -> Flags:
        """Parses a flag string such as ``"gimu"``.

        Raises ``RegExpSyntaxError`` for an unknown flag, a repeated flag, or
        ``u`` together with ``v`` - the three cases JavaScript rejects.
        """
        if not isinstance(text, str):
            raise TypeError(f"flags must be a str, not {type(text).__name__}")
        bits = 0
        for i, ch in enumerate(text):
            bit = _BIT.get(ch)
            if bit is None:
                raise RegExpSyntaxError(f"invalid regular expression flag {ch!r}", i)
            if bits & bit:
                raise RegExpSyntaxError(f"duplicate regular expression flag {ch!r}", i)
            bits |= bit
        if bits & cls.UNICODE and bits & cls.UNICODE_SETS:
            raise RegExpSyntaxError("the u and v flags cannot be used together")
        return cls(bits)

    def __str__(self) -> str:
        return "".join(ch for ch, bit in _ORDER if self & bit)

    def __format__(self, spec: str) -> str:
        return format(str(self), spec)

    @property
    def unicode_mode(self) -> bool:
        """True under ``u`` or ``v``: matching by code point, Annex B withdrawn."""
        return bool(self & (Flags.UNICODE | Flags.UNICODE_SETS))


_ORDER: tuple[tuple[str, int], ...] = (
    ("d", 1),
    ("g", 2),
    ("i", 4),
    ("m", 8),
    ("s", 16),
    ("u", 32),
    ("v", 64),
    ("y", 128),
)
_BIT: dict[str, int] = dict(_ORDER)
