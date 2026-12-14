"""ECMAScript (ECMA-262) regular expressions for Python.

A pure-Python implementation of the RegExp pattern language and matching
semantics of ECMA-262, the JavaScript standard: every flag (``dgimsuvy``),
lookbehind, named and duplicate named groups, modifiers, Unicode property
escapes and ``v``-mode set operations, with Annex B's web-compatible syntax by
default. It never recurses on pattern structure, and every match runs under a
step budget.
"""

from ._bridge import BACKEND
from ._errors import (
    RegExpError,
    RegExpLimitError,
    RegExpSyntaxError,
    StepLimitError,
    SurrogateSplitError,
)
from ._flags import Flags
from ._parser import MAX_NESTING_DEPTH, Syntax
from ._regexp import Match, RegExp, compile, escape
from ._unicode import UNICODE_VERSION

__all__ = [
    "BACKEND",
    "MAX_NESTING_DEPTH",
    "UNICODE_VERSION",
    "Flags",
    "Match",
    "RegExp",
    "RegExpError",
    "RegExpLimitError",
    "RegExpSyntaxError",
    "StepLimitError",
    "SurrogateSplitError",
    "Syntax",
    "compile",
    "escape",
]
