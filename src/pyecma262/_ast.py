"""The parsed form of a pattern.

The parser resolves everything that does not depend on where code is emitted:
character classes and escapes arrive here as final code point sets, already
closed under case where ``i`` applies, and modifier groups and non-capturing
groups have disappeared, their flags recorded on the nodes they govern. The
compiler only has to lay out control flow.

Characters are code units for a pattern without ``u``/``v`` and code points
with them, exactly as the specification's "character" is defined for each.
"""

from __future__ import annotations

from ._unicode import Ranges


class Node:
    __slots__ = ()


class Seq(Node):
    """A concatenation. An empty one matches the empty string."""

    __slots__ = ("items",)

    def __init__(self, items: list[Node]) -> None:
        self.items = items


class Alt(Node):
    """Alternatives, tried in order."""

    __slots__ = ("alternatives",)

    def __init__(self, alternatives: list[Node]) -> None:
        self.alternatives = alternatives


class Char(Node):
    """One character; under ``i`` it matches its whole case class."""

    __slots__ = ("cp", "ignore_case")

    def __init__(self, cp: int, ignore_case: bool) -> None:
        self.cp = cp
        self.ignore_case = ignore_case


class CharSet(Node):
    """A set of characters, final: case closure and negation already applied."""

    __slots__ = ("ranges",)

    def __init__(self, ranges: Ranges) -> None:
        self.ranges = ranges


class Dot(Node):
    __slots__ = ("dot_all",)

    def __init__(self, dot_all: bool) -> None:
        self.dot_all = dot_all


class ClassStrings(Node):
    """A ``v``-mode class that contains strings.

    Matched as the specification orders it: the strings of two or more
    characters longest first, then the single characters in ``ranges``, then
    the empty string if ``has_empty``. Under ``i`` the strings hold simple case
    folded code points and are compared against folded input.
    """

    __slots__ = ("has_empty", "ignore_case", "ranges", "strings")

    def __init__(
        self,
        ranges: Ranges,
        strings: list[tuple[int, ...]],
        has_empty: bool,
        ignore_case: bool,
    ) -> None:
        self.ranges = ranges
        self.strings = strings
        self.has_empty = has_empty
        self.ignore_case = ignore_case


class Assertion(Node):
    """``^`` (START), ``$`` (END), ``\\b`` (WORD) and ``\\B`` (NOT_WORD)."""

    START = 0
    END = 1
    WORD = 2
    NOT_WORD = 3

    __slots__ = ("kind", "multiline", "word")

    def __init__(self, kind: int, multiline: bool = False, word: Ranges | None = None) -> None:
        self.kind = kind
        self.multiline = multiline
        self.word = word


class Look(Node):
    __slots__ = ("behind", "body", "negated")

    def __init__(self, behind: bool, negated: bool, body: Node) -> None:
        self.behind = behind
        self.negated = negated
        self.body = body


class Group(Node):
    __slots__ = ("body", "index", "name")

    def __init__(self, index: int, name: str | None, body: Node) -> None:
        self.index = index
        self.name = name
        self.body = body


class Quant(Node):
    """``body{min,max}``; ``max`` is None for unbounded.

    ``first_group``..``last_group`` are the capture groups inside the body,
    which every iteration resets (empty when ``first_group > last_group``).
    """

    __slots__ = ("body", "first_group", "greedy", "last_group", "max", "min")

    def __init__(
        self,
        min_: int,
        max_: int | None,
        greedy: bool,
        body: Node,
        first_group: int,
        last_group: int,
    ) -> None:
        self.min = min_
        self.max = max_
        self.greedy = greedy
        self.body = body
        self.first_group = first_group
        self.last_group = last_group


class Backref(Node):
    """``\\n`` or ``\\k<name>``: the first of ``groups`` that has captured."""

    __slots__ = ("groups", "ignore_case", "name")

    def __init__(self, groups: tuple[int, ...], ignore_case: bool, name: str | None = None) -> None:
        self.groups = groups
        self.ignore_case = ignore_case
        self.name = name


class Pattern:
    __slots__ = ("body", "group_count", "group_names")

    def __init__(self, body: Node, group_count: int, group_names: list[str | None]) -> None:
        self.body = body
        self.group_count = group_count
        # group_names[i] is the name of group i + 1, or None.
        self.group_names = group_names
