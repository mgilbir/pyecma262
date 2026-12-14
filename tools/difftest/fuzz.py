"""Differential testing of pyecma262 against Node.js (V8).

    uv run python tools/difftest/fuzz.py run --random 20000 --seed 1
    uv run python tools/difftest/fuzz.py fixture --random 30000 --loops 30000 \\
        --seed 7 --out tests/data/difftest.json.gz

``run`` sends cases to the oracle (fuzz-oracle.mjs, under node), computes the
same results with pyecma262 and reports every disagreement. ``fixture`` records
the cases with node's answers, for tests/test_differential.py to replay without
node. Cases are the structured corpus of corpus.mjs (every pattern crossed with
every flag set and input) plus random patterns from the generator below.

The oracle marks results that hit a known V8 defect with a leading character
(see fuzz-oracle.mjs); those are skipped and counted. A pyecma262 StepLimitError
is reported separately: it means no answer, not a wrong one.
"""

from __future__ import annotations

import argparse
import base64
import gzip
import json
import queue
import random
import subprocess
import sys
import threading
from pathlib import Path
from typing import IO

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent.parent / "src"))

import pyecma262 as R

ORACLE = HERE / "fuzz-oracle.mjs"
SKIP_MARKS = "!~%&@*"


# ------------------------------------------------------------------ encoding


def encode(s: str) -> str:
    return base64.b64encode(s.encode("utf-16-le", "surrogatepass")).decode("ascii")


def decode(b: str) -> str:
    return base64.b64decode(b).decode("utf-16-le", "surrogatepass")


def request(op: str, pattern: str, flags: str, text: str, extra: str | None) -> str:
    parts = [op, encode(pattern), encode(flags), encode(text)]
    if extra is not None:
        parts.append(encode(extra))
    return " ".join(parts)


# ------------------------------------------------------------------ our side


def _unit_index(m: R.Match, v: int) -> int:
    text = m._text
    if not text.unicode:
        return v
    return sum(2 if c > 0xFFFF else 1 for c in text.chars[:v])


def _render_match(m: R.Match) -> str:
    groups = ["-" if g is None else encode(g) for g in m]
    return f"{_unit_index(m, m._regs[0])} {len(groups)} {' '.join(groups)}"


def ours(op: str, pattern: str, flags: str, text: str, extra: str | None, step_limit: int | None = None) -> str:
    """pyecma262's result for a case, rendered as the oracle renders node's.

    ``step_limit`` replaces the default step budget; "BUDGET" is returned when
    the operation exceeds it.
    """
    try:
        re = R.compile(pattern, flags, step_limit=step_limit)
    except R.RegExpSyntaxError:
        return "E"
    except R.RegExpLimitError:
        return "LIMIT"
    try:
        if op == "x":
            # exec from lastIndex 0, without exec's own update of last_index,
            # which raises SurrogateSplitError when (under g or y) the match
            # ends inside a surrogate pair.
            prepared = re._text(text)
            regs = re._exec_at(prepared, 0, re._budget(prepared))
            return "N" if regs is None else f"M {_render_match(R.Match(re, prepared, regs))}"
        if op == "a":
            all_ = list(re.match_all(text))
            return f"A {len(all_)} {' | '.join(_render_match(m) for m in all_)}"
        if op == "r":
            assert extra is not None
            re.last_index = 0
            return f"R {encode(re.replace(text, extra))}"
        assert extra is not None
        limit = int(extra)
        parts = re.split(text) if limit < 0 else re.split(text, limit)
        rendered = ["-" if p is None else encode(p) for p in parts]
        return f"S {len(parts)} {' '.join(rendered)}"
    except R.StepLimitError:
        return "BUDGET"


# ------------------------------------------------------------------ generator

ATOMS = [
    "a",
    "b",
    "c",
    "x",
    "A",
    "B",
    ".",
    "\\d",
    "\\D",
    "\\w",
    "\\W",
    "\\s",
    "\\S",
    "[ab]",
    "[^a]",
    "[a-c]",
    "[\\d-]",
    "[^\\w]",
    "[A-Z]",
    "[^b-y]",
    "[\\s\\S]",
    "\\b",
    "\\B",
    "^",
    "$",
    "\\n",
    "\\t",
    "\\.",
    "-",
    "_",
    "1",
    " ",
    "\u017f",
    "\u212a",
    "k",
    "K",
    "s",
    "S",
    "\u03c3",
    "\u03a3",
    "\u03c2",
    "\u00df",
    "\U0001f600",
    "\\u{1F600}",
    "\\ud83d",
    "\\ude00",
    "\\ud83d\\ude00",
    "\\x41",
    "\\u0061",
    "\\0",
    "\\cJ",
    "[\\b]",
    "\\p{Lu}",
    "\\P{Ll}",
    "\\p{L}",
    "\\p{Script=Greek}",
    "[\\p{Nd}a]",
    "[^\\P{Lu}]",
    "\\k<g0>",
    "\\1",
    "\\2",
]
ANNEX_B_ATOMS = ["\\8", "\\18", "\\c", "\\c1", "[\\c1]", "{", "}", "]", "a{,2}", "\\q", "[\\d-z]", "\\01"]
QUANTS = [
    "",
    "",
    "",
    "",
    "*",
    "+",
    "?",
    "*?",
    "+?",
    "??",
    "{2}",
    "{1,2}",
    "{0,2}",
    "{2,}",
    "{1,3}?",
    "{0}",
    "{0,1}",
    "{3,5}",
    "{0,}?",
]
FLAG_SETS = [
    "",
    "",
    "i",
    "m",
    "s",
    "u",
    "iu",
    "ms",
    "im",
    "is",
    "su",
    "imsu",
    "v",
    "vi",
    "vs",
    "d",
    "du",
    "dv",
    "y",
    "iy",
    "uy",
]
CLASS_SET_ATOMS = [
    "[[a][b]]",
    "[a--b]",
    "[[a-z]--[aeiou]]",
    "[a&&b]",
    "[[a-c]&&[b-d]]",
    "[\\q{ab}]",
    "[\\q{a|bc}]",
    "[\\q{}]",
    "[a\\q{ab}]",
    "[^[a][b]]",
    "[\\p{L}--\\p{Lu}]",
    "[&]",
    "[\\-]",
    "[\\q{ab|a}]",
    "[\\q{AB|k}]",
    "\\p{RGI_Emoji}",
    "[\\p{Basic_Emoji}]",
    "[\\p{Emoji_Keycap_Sequence}\\q{ab}]",
    "[^\\q{a}]",
    "[\\w--\\d]",
    "[[^a-z]&&\\p{L}]",
    "[\\P{Lu}--[a-c]]",
]
INPUT_ALPHABET = [
    *"aabbccxyzAB01 _-\n\t.\u00e4\u00c4\u017fK\u212ak\u03a3\u03c3\u03c2\u00dfS",
    "\U0001f600",
    "\ufe0f",
    "\u20e3",
    "\u200d",
    "#",
    "\ud83d",
    "\ude00",
    "\U0001f44d",
    "\U0001f3fd",
]
SYNTAX_SOUP = "abc019 _-^$.*+?()[]{}|/\\<>=!:,&#~%@`'\"wWdDsSbBpPkqQuUxXvVnrtfc"
REPLACEMENTS = [
    "X",
    "",
    "-",
    "$&",
    "[$&]",
    "$1",
    "$2",
    "$12",
    "$0",
    "$99",
    "$<g0>",
    "$<nope>",
    "$`",
    "$'",
    "$$",
    "$$1",
    "a$&b$1c",
    "$<g1>$&",
    "$01",
    "$<g0",
    "$",
]
SPLIT_LIMITS = ["-1", "-1", "-1", "0", "1", "2", "3", "5"]


def gen_pattern(r: random.Random, depth: int, class_sets: bool, annex_b: bool) -> str:
    x = r.random()
    if depth <= 0 or x < 0.40:
        pool = ATOMS
        if class_sets and r.randrange(3) == 0:
            pool = CLASS_SET_ATOMS
        elif annex_b and r.randrange(6) == 0:
            pool = ANNEX_B_ATOMS
        a = r.choice(pool)
        if a not in ("^", "$", "\\b", "\\B"):
            a += r.choice(QUANTS)
        return a

    def sub() -> str:
        return gen_pattern(r, depth - 1, class_sets, annex_b)

    if x < 0.56:
        return sub() + sub()
    if x < 0.66:
        return "(" + sub() + "|" + sub() + ")" + r.choice(QUANTS)
    if x < 0.74:
        return "(" + sub() + ")" + r.choice(QUANTS)
    if x < 0.80:
        return "(?:" + sub() + ")" + r.choice(QUANTS)
    if x < 0.83:
        return f"(?<g{r.randrange(3)}>" + sub() + ")" + r.choice(QUANTS)
    if x < 0.85:
        letters = ["i", "m", "s"]
        r.shuffle(letters)
        n_add = r.randrange(3)
        add = "".join(letters[:n_add])
        rest = letters[n_add:]
        remove = "".join(rest[: r.randrange(2)])
        spec = add + ("-" + remove if remove else "")
        if not spec:
            spec = "i"
        return "(?" + spec + ":" + sub() + ")" + r.choice(QUANTS)
    if x < 0.88:
        return "(?=" + sub() + ")" + (r.choice(QUANTS) if annex_b else "")
    if x < 0.91:
        return "(?!" + sub() + ")"
    if x < 0.94:
        return "(?<=" + sub() + ")"
    if x < 0.96:
        return "(?<!" + sub() + ")"
    if x < 0.98:
        return "(" + sub() + ")\\1"
    return f"(?<g{r.randrange(3)}>" + sub() + f")|(?<g{r.randrange(3)}>" + sub() + ")"


def gen_input(r: random.Random) -> str:
    return "".join(r.choice(INPUT_ALPHABET) for _ in range(r.randrange(12)))


def gen_case(r: random.Random) -> tuple[str, str, str, str, str | None]:
    flags = r.choice(FLAG_SETS)
    if r.randrange(8) == 0:
        pattern = "".join(r.choice(SYNTAX_SOUP) for _ in range(1 + r.randrange(13)))
    else:
        pattern = gen_pattern(r, 3, "v" in flags, "u" not in flags and "v" not in flags)
    k = r.randrange(8)
    if k < 2:
        return "a", pattern, flags if "g" in flags else flags + "g", gen_input(r), None
    if k < 4:
        return "r", pattern, flags, gen_input(r), r.choice(REPLACEMENTS)
    if k == 4:
        return "s", pattern, flags, gen_input(r), r.choice(SPLIT_LIMITS)
    return "x", pattern, flags, gen_input(r), None


LOOP_PREFIXES = ["", "a", "b", "[ab]", "b?", "(b)", "ba", "(?:a|b)", "\\w"]
LOOP_STARS = ["a", "b", "[ab]", "[^c]", ".", "\\w"]
LOOP_INNER = ["*", "+", "*?", "+?", "{2,}", "{0,3}", "?"]
LOOP_OUTER = ["*", "+", "*?", "+?", "{2,}", "{2,}?", "{1,3}", "?"]
LOOP_TAILS = ["a", "b", "c", "$", "a?", "(?=b)", "[ab]", "\\1", "(?!a)", "\\b"]


def gen_loop_case(r: random.Random) -> tuple[str, str, str, str, str | None]:
    """A loop whose body ends in a single-character loop, over a small alphabet.

    These are the shapes where the failure memo and the single-character loop
    meet (see _star_memo_scan in the VM); the general generator rarely builds
    them, and the long runs of one letter they need are rare in its inputs.
    """
    prefix = r.choice(LOOP_PREFIXES)
    star = r.choice(LOOP_STARS) + r.choice(LOOP_INNER)
    body = prefix + star if r.randrange(4) else "(" + prefix + star + ")"
    tail = "".join(r.choice(LOOP_TAILS) for _ in range(r.randrange(4)))
    lead = r.choice(["", "", "^", "c", "a"])
    pattern = f"{lead}(?:{body}){r.choice(LOOP_OUTER)}{tail}"
    flags = r.choice(["", "", "i", "u", "v", "s"])
    text = "".join(r.choice("aaabbc") for _ in range(r.randrange(18)))
    if r.randrange(4) == 0:
        return "a", pattern, flags + "g", text, None
    return "x", pattern, flags, text, None


def structured_corpus() -> list[tuple[str, str, str, str, str | None]]:
    out = subprocess.run(["node", str(HERE / "gen-corpus.mjs")], check=True, capture_output=True, text=True).stdout
    cases: list[tuple[str, str, str, str, str | None]] = []
    for line in out.splitlines():
        op, p, f, s = line.split(" ")[:4]
        cases.append((op, decode(p), decode(f), decode(s), None))
    return cases


# ------------------------------------------------------------------ oracle


def ask_oracle(lines: list[str], stall: float = 20.0) -> list[str | None]:
    """Node's answer to each request line; None where node stalled.

    V8 cannot interrupt a catastrophic match, so a request that makes it spin
    is skipped by restarting node after it.
    """
    answers: list[str | None] = []
    i = 0
    while i < len(lines):
        proc = subprocess.Popen(
            ["node", str(ORACLE)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8"
        )
        assert proc.stdin is not None
        assert proc.stdout is not None
        out: queue.Queue[str] = queue.Queue()

        def reader(stream: IO[str] = proc.stdout, sink: queue.Queue[str] = out) -> None:
            for row in stream:
                sink.put(row.rstrip("\n"))

        def writer(start: int = i, stream: IO[str] = proc.stdin) -> None:
            try:
                for row in lines[start:]:
                    stream.write(row + "\n")
                stream.close()
            except (BrokenPipeError, ValueError):
                pass

        threading.Thread(target=reader, daemon=True).start()
        threading.Thread(target=writer, daemon=True).start()
        while i < len(lines):
            try:
                answers.append(out.get(timeout=stall))
                i += 1
            except queue.Empty:
                print(f"oracle stalled on case {i}; skipping it", file=sys.stderr)
                answers.append(None)
                i += 1
                break
        proc.kill()
        proc.wait()
    return answers


# ------------------------------------------------------------------ main


def compare(cases: list[tuple[str, str, str, str, str | None]], answers: list[str | None]) -> int:
    mismatches = 0
    skipped: dict[str, int] = {}
    budget = 0
    for case, expected in zip(cases, answers, strict=True):
        if expected is None:
            skipped["stall"] = skipped.get("stall", 0) + 1
            continue
        if expected[:1] in SKIP_MARKS and expected:
            skipped[expected[0]] = skipped.get(expected[0], 0) + 1
            continue
        got = ours(*case)
        if got == "BUDGET":
            budget += 1
            continue
        if got != expected:
            mismatches += 1
            if mismatches <= 60:
                op, p, f, s, extra = case
                print(f"MISMATCH {op} /{p}/{f} input={s!r} extra={extra!r}")
                print(f"  node: {render(expected)}\n  ours: {render(got)}")
    print(f"{len(cases)} cases, {mismatches} mismatches, {budget} over budget, skipped {skipped}")
    return mismatches


def render(resp: str) -> str:
    """Decodes the base64 fields of a response for reading."""
    out = []
    for tok in resp.split(" "):
        try:
            if len(tok) >= 4 and len(tok) % 4 == 0 and not tok.isdigit():
                out.append(repr(decode(tok)))
                continue
        except Exception:  # noqa: BLE001 - not every token is base64
            pass
        out.append(tok)
    return " ".join(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("mode", choices=["run", "fixture"])
    ap.add_argument("--random", type=int, default=20000, help="random cases to add")
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--loops", type=int, default=0, help="nested-loop cases to add (gen_loop_case)")
    ap.add_argument("--no-corpus", action="store_true", help="skip the structured corpus")
    ap.add_argument("--out", type=Path)
    args = ap.parse_args()

    r = random.Random(args.seed)
    cases = [] if args.no_corpus else structured_corpus()
    cases += [gen_case(r) for _ in range(args.random)]
    # A stream of its own, so adding loop cases leaves the others unchanged.
    loops = random.Random(args.seed + 1)
    cases += [gen_loop_case(loops) for _ in range(args.loops)]
    answers = ask_oracle([request(*c) for c in cases])
    if args.mode == "run":
        return 1 if compare(cases, answers) else 0
    if args.out is None:
        ap.error("fixture needs --out")
    node_version = subprocess.run(["node", "--version"], check=True, capture_output=True, text=True).stdout.strip()
    rows = [
        [op, p, f, s, extra, a]
        for (op, p, f, s, extra), a in zip(cases, answers, strict=True)
        if a is not None and a[:1] not in SKIP_MARKS
    ]
    skipped = len(cases) - len(rows)
    payload = {
        "meta": {
            "node": node_version,
            "seed": args.seed,
            "random": args.random,
            "loops": args.loops,
            "skipped": skipped,
        },
        "cases": rows,
    }
    with gzip.open(args.out, "wt", encoding="utf-8", compresslevel=9) as f:
        json.dump(payload, f, ensure_ascii=True, separators=(",", ":"))
    print(f"wrote {len(rows)} cases ({skipped} skipped) to {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
