"""Feeds random programs to the native matcher, looking for panics.

pyecma262's compiler only produces well-formed programs, but the native
matcher must not panic (or worse) on any program its constructor accepts: a
malformed one is rejected with ValueError, and an invariant the matcher finds
broken while matching is a RuntimeError. Anything else is a bug.

    uv run python tools/native/fuzz_programs.py --seed 1 --programs 200000
"""

from __future__ import annotations

import argparse
import random
import sys
from typing import Any

from pyecma262 import _bridge

# A replacement template using every kind of part (see _regexp._native_token):
# group 0, the prefix, the suffix, literal text and a named group.
TOKENS = [(0, []), (-1, []), (-2, []), (-3, [0x41, 0xD800, 0x1F600]), (-4, [0])]


def random_program(r: random.Random, native: Any) -> Any:
    ops: list[list[int]] = []
    for _ in range(r.randint(1, 8)):
        operands = [r.choice([-1, 0, 1, 2, 3, r.randint(-3, 9)]) for _ in range(r.randint(0, 6))]
        ops.append([r.randint(0, 31), *operands])
    if r.random() < 0.7:
        ops[-1] = [0]
    nregs = r.randint(2, 8)
    memo = [
        None
        if r.random() < 0.6
        else [(r.randint(0, nregs - 1), r.randint(0, 3), r.random() < 0.5, r.randint(-1, nregs - 1))]
        for _ in ops
    ]
    return native.Program(
        ops,
        [[(97, 98)], [(0, 0x10FFFF)]],
        [[(97, 65)]],
        [[[97, 98], [98]]],
        memo,
        r.choice([None, 0, 1]),
        r.randint(0, 2),
        nregs,
        2 * r.randint(1, nregs // 2),
        r.random() < 0.5,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--programs", type=int, default=200_000)
    args = parser.parse_args()
    native = _bridge.native
    if native is None:
        print("the native matcher is not installed", file=sys.stderr)
        return 2
    r = random.Random(args.seed)
    inputs = [
        native.Input(b"aab\nab ", 1),
        native.Input("a\N{LATIN SMALL LETTER E WITH ACUTE}\N{GRINNING FACE}b".encode("utf-32-le"), 4),
        native.Input(("ab" + chr(0xD83D)).encode("utf-16-le", "surrogatepass"), 2),
        native.Input(b"", 1),
        native.Input.ascii("ab\nbaa a"),
        native.Input.ascii(""),
    ]
    accepted = runs = internal = 0
    for _ in range(args.programs):
        try:
            prog = random_program(r, native)
        except ValueError:
            continue
        accepted += 1
        for inp in inputs:
            for start in (0, 1, 3):
                try:
                    native.exec(prog, inp, start, r.random() < 0.5, 5000, 5000, r.choice([0, 32768]))
                    native.exec_all(prog, inp, 0, False, r.choice([1, 16, 1 << 40]), 5000, 5000, 0)
                    native.split(prog, inp, 10, 5000, 5000, 0)
                    native.match_strs(prog, inp, False, 5000, 5000, 0)
                    native.replace_strs(prog, inp, TOKENS, False, 5000, 5000, 0)
                    native.split_strs(prog, inp, r.choice([1, 3, 1 << 32]), 5000, 5000, 0)
                except RuntimeError as e:
                    if not str(e).startswith("pyecma262 internal error"):
                        raise
                    internal += 1
                runs += 1
    print(f"{accepted} programs accepted, {runs} runs, {internal} internal errors, no panics")
    return 0


if __name__ == "__main__":
    sys.exit(main())
