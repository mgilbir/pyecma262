"""Exceptions raised by pyecma262."""

from __future__ import annotations


class RegExpError(Exception):
    """Base class of every exception this library raises on purpose."""


class RegExpSyntaxError(RegExpError, ValueError):
    """A pattern or flag string that ECMA-262 rejects.

    JavaScript reports each of these as a ``SyntaxError``. ``position`` is the
    index in the pattern (a Python string index) at which the problem was
    found, or ``None`` when it is not positional (a bad flag string, for one).
    """

    def __init__(self, message: str, position: int | None = None) -> None:
        super().__init__(message if position is None else f"{message} (at position {position})")
        self.reason = message
        self.position = position


class RegExpLimitError(RegExpError, ValueError):
    """A valid pattern that exceeds one of this implementation's compile-time limits.

    ECMA-262 accepts the pattern; this library refuses it because compiling it
    would cost more than the limits allow (see ``limits``). It is deliberately
    not a ``RegExpSyntaxError``, so a caller can tell a pattern that is wrong
    from one that is merely too large.
    """


class StepLimitError(RegExpError, RuntimeError):
    """A match operation exhausted its execution budget.

    This means "no answer", never "no match": the input may or may not match.
    The engine is a backtracker, and the budget is what keeps a pathological
    pattern and input from running for exponential time or holding unbounded
    memory.
    """


class SurrogateSplitError(RegExpError, ValueError):
    """A match result that has no Python index.

    Without the ``u`` or ``v`` flag, JavaScript matches a string as UTF-16 code
    units, so a character above U+FFFF is two characters to the pattern and a
    match may begin or end between its halves. A Python string index cannot
    name that position. Operations that return positions raise this for such a
    result; ``replace`` and ``split``, whose results are strings, do not need
    to.
    """
