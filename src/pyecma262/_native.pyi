"""Type stub of the native matcher (native/src/lib.rs)."""

class Program:
    def __init__(
        self,
        ops: list[list[int]],
        matchers: list[list[tuple[int, int]]],
        tables: list[list[tuple[int, int]]],
        tries: list[list[list[int]]],
        memo_info: list[list[tuple[int, int, bool, int]] | None],
        first: int | None,
        min_length: int,
        nregs: int,
        ncap: int,
        has_backrefs: bool,
    ) -> None: ...

class Input:
    def __init__(self, data: bytes, width: int) -> None: ...
    @staticmethod
    def ascii(s: str) -> Input: ...
    def __len__(self) -> int: ...

def exec(
    prog: Program,
    subject: Input,
    start: int,
    sticky: bool,
    steps: int,
    max_entries: int,
    memo_after: int,
) -> tuple[list[int] | None, int]: ...
def exec_ascii(
    prog: Program,
    s: str,
    start: int,
    sticky: bool,
    steps: int,
    max_entries: int,
    memo_after: int,
) -> tuple[list[int] | None, int]: ...
def exec_all(
    prog: Program,
    subject: Input,
    start: int,
    sticky: bool,
    max_matches: int,
    steps: int,
    max_entries: int,
    memo_after: int,
) -> tuple[list[int], int]: ...
def split(
    prog: Program,
    subject: Input,
    limit: int,
    steps: int,
    max_entries: int,
    memo_after: int,
) -> tuple[list[int], list[int], int]: ...
def match_strs(
    prog: Program,
    subject: Input,
    sticky: bool,
    steps: int,
    max_entries: int,
    memo_after: int,
) -> tuple[list[str] | None, int]: ...
def replace_strs(
    prog: Program,
    subject: Input,
    tokens: list[tuple[int, list[int]]],
    sticky: bool,
    steps: int,
    max_entries: int,
    memo_after: int,
) -> tuple[str | None, int]: ...
def split_strs(
    prog: Program,
    subject: Input,
    limit: int,
    steps: int,
    max_entries: int,
    memo_after: int,
) -> tuple[list[str | None] | None, int]: ...
