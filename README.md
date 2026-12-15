# pyecma262

ECMAScript (JavaScript) regular expressions for Python, following the
ECMA-262 specification: the same patterns, the same matches, the same errors as
JavaScript's `RegExp`.

- Every flag: `d`, `g`, `i`, `m`, `s`, `u`, `v`, `y`.
- Lookbehind, named groups, duplicate named groups, pattern modifiers
  (`(?i:...)`), Unicode property escapes, and the `v` flag's class set
  operations and properties of strings.
- Annex B's web-compatible syntax by default (what browsers and Node accept),
  or strict ECMA-262 on request.
- JavaScript's `exec`, `test`, `match`, `matchAll`, `search`, `replace`
  (with `$` templates or a function), `split` and `RegExp.escape`.
- Unicode 18.0 tables built in, so results do not depend on the Python version.
- Safe on untrusted patterns and input: nothing recurses on pattern structure,
  and every operation runs under a step budget.
- Fast: matching runs in a native (Rust) matcher, about as fast as Python's
  `re`, with a pure-Python matcher that gives identical results as a fallback.
- No dependencies. Python 3.12 or later.

## Installation

```
uv add pyecma262
```

## Quick start

```python
>>> import pyecma262 as ecma
>>> date = ecma.compile(r"(?<year>\d{4})-(?<month>\d{2})", "d")
>>> m = date.exec("released 2026-12")
>>> m
<pyecma262.Match ['2026-12', '2026', '12'] index=9>
>>> m["year"], m.index
('2026', 9)
>>> m.groups
{'year': '2026', 'month': '12'}
>>> m.indices
[(9, 16), (9, 13), (14, 16)]

```

`compile(pattern, flags)` and `RegExp(pattern, flags)` are the same thing.
A `Match` is JavaScript's match array: index it by group number or name, take
its `len`, iterate it, and read `index`, `input` and `groups` (and, with `d`,
`indices` and `indices_groups`). `span`, `start` and `end` work as in `re`.

### The String and RegExp methods

```python
>>> ecma.compile(r"(\w+)\s(\w+)", "g").replace("hello world, good day", "$2 $1")
'world hello, day good'
>>> ecma.compile(r"\d+", "g").replace("3 apples and 12 pears", lambda m: str(int(m[0]) * 2))
'6 apples and 24 pears'
>>> ecma.compile(r"\s*(,)\s*").split("a , b,c")
['a', ',', 'b', ',', 'c']
>>> ecma.compile("o", "g").match("foo boo")
['o', 'o', 'o', 'o']
>>> [m[0] for m in ecma.compile(r"\b\w", "g").match_all("one two three")]
['o', 't', 't']
>>> ecma.compile("o").search("foo")
1
>>> ecma.escape("1.5*x")
'\\x31\\.5\\*x'

```

Each method is the JavaScript one: `re.replace(s, r)` is `s.replace(re, r)`,
`re.split(s)` is `s.split(re)`, and so on, including how `g` and `y` and
`last_index` (JavaScript's `lastIndex`) behave:

```python
>>> r = ecma.compile("o", "g")
>>> r.exec("foo").index, r.last_index
(1, 2)
>>> r.exec("foo").index, r.last_index
(2, 3)
>>> r.exec("foo"), r.last_index
(None, 0)

```

### Unicode

```python
>>> ecma.compile(r"\p{Script=Greek}+", "u").exec("abc αβγ def")[0]
'αβγ'
>>> ecma.compile(r"[\p{L}--[a-z]]+", "v").exec("abcÄÖxyz")[0]
'ÄÖ'
>>> ecma.compile(r"^\p{RGI_Emoji}$", "v").test("👍🏽")
True
>>> ecma.compile("ſ", "i").test("S"), ecma.compile("ſ", "iu").test("S")
(False, True)

```

Case-insensitive matching follows the specification exactly: without `u` or
`v` it uses JavaScript's legacy uppercase rule, with them Unicode simple case
folding, which is why `ſ` (long s) matches `S` only under `iu`.

### Annex B and strict syntax

```python
>>> ecma.compile(r"\8").exec("8")[0]
'8'
>>> ecma.compile(r"\8", syntax=ecma.Syntax.STRICT)
Traceback (most recent call last):
  ...
pyecma262._errors.RegExpSyntaxError: backreference to a group that does not exist (at position 0)

```

`Syntax.ANNEX_B` (the default) accepts the web-compatibility grammar of
ECMA-262 Annex B: legacy octal escapes, `\c` oddities, unescaped `]` and `{`,
quantified lookaheads and so on. `Syntax.STRICT` accepts only the main
grammar. The `u` and `v` flags always use the strict Unicode grammar, as in
JavaScript.

## Indices and surrogate pairs

JavaScript strings are UTF-16, Python strings are code points. pyecma262 takes
and returns ordinary Python strings, and every index it reports (`index`,
`span`, `last_index`, error positions) is a Python index.

Without `u` or `v` a pattern matches UTF-16 code units, exactly as in
JavaScript, so it can match one half of a surrogate pair. Strings it returns
then contain that half as a lone surrogate, as JavaScript's would. A position
between the two halves has no Python index, so asking for one raises
`SurrogateSplitError`:

```python
>>> m = ecma.compile(chr(0xDE00)).exec("x\U0001F600")
>>> m[0] == chr(0xDE00), m.end()
(True, 2)
>>> m.index
Traceback (most recent call last):
  ...
pyecma262._errors.SurrogateSplitError: a match boundary falls inside a surrogate pair, which has no Python index (the u or v flag matches by code point instead)

```

With `u` or `v` that cannot happen: the pattern matches code points.

## Safety

pyecma262 is a backtracking engine, as JavaScript's are, so some patterns take
exponential time in principle. It is built to be safe on patterns and input
you do not control:

- **No recursion.** Parsing, compiling and matching use explicit stacks, so no
  pattern can exhaust Python's stack. Nesting is limited to
  `MAX_NESTING_DEPTH` (200) levels, beyond which `RegExpLimitError` is raised.
  Counted quantifiers such as `a{1000000}` compile to loops with counters,
  never to copies of their body.
- **A step budget.** Every operation (one `exec`, or a whole `replace`,
  `split`, `match` or `match_all`) may take 1,000,000 steps plus 100 per
  character of input, and hold 1,000,000 backtracking entries plus 2 per
  character. Running out raises `StepLimitError`, which means "no answer",
  never "no match". Both limits can be set per pattern:
  `compile(p, step_limit=..., entry_limit=...)`.
- **A failure memo.** Once a match has run for a while, states known to fail
  are remembered, which makes the classic catastrophic patterns polynomial,
  most of them linear. Patterns with backreferences cannot use it.

```python
>>> ecma.compile(r"(a+)+b").exec("a" * 100_000 + "!") is None
True
>>> ecma.compile(r"(a*)*\1b").exec("a" * 40)
Traceback (most recent call last):
  ...
pyecma262._errors.StepLimitError: match exceeded its budget of 1004000 steps

```

## Performance

The parser and compiler are Python; matching runs in a native matcher written
in Rust, built for the stable ABI (one wheel for every Python from 3.12) and,
for free-threaded Pythons, which cannot load such wheels, for each one alone;
it does not need the GIL. It is a port of the pure-Python matcher that gives
the same results and charges the same steps, so a budget runs out at the same
point on either. Where no wheel
fits and no Rust toolchain is available, installation falls back to the
pure-Python matcher, which is correct but 10 to 50 times slower.
`pyecma262.BACKEND` says which one is running (`"native"` or `"python"`); the
environment variable `PYECMA262_BACKEND` can force either (`native` makes the
import fail when the native matcher is missing).

Time per operation, in milliseconds, best of 20 (AMD Ryzen 9 6900HX, Python
3.12, Node 26, [regress](https://crates.io/crates/regress) 0.12, the Rust
ECMAScript engine, called from Rust; `re` cannot run `\p{L}`, so it ran
`[^\W\d_]`). pyecma262 is timed on a new string object each call, so its
times include preparing the string:

| Operation                               | pyecma262 | regress | pure Python |  `re` |  Node |
| --------------------------------------- | --------: | ------: | ----------: | ----: | ----: |
| literal search, 1 MB, no match          |     0.014 |   0.014 |        0.35 |  0.21 |  0.01 |
| `\d+`, all matches, 100 KB              |      0.25 |    0.15 |         9.5 |  1.01 |  0.17 |
| `\b\w+\b`, all matches, 100 KB          |      1.28 |    0.77 |        51.7 |  2.54 |  0.49 |
| `[\w.+-]+@[\w-]+\.[\w.]+`, all, 100 KB   |      1.10 |    0.90 |        63.4 |  2.09 |  0.46 |
| `the` with `i`, all matches, 100 KB     |      0.21 |    0.11 |         9.5 |  0.67 |  0.12 |
| `fox\|dog\|cat\|bird\|fish`, all, 100 KB  |      0.61 |    0.32 |        19.8 |  0.86 |  0.24 |
| `\p{L}+` with `u`, all matches, 100 KB  |      1.02 |    1.29 |        36.0 |  2.36 |  0.43 |
| `^.*$` with `m`, all matches, 100 KB    |      0.21 |    0.14 |         9.8 |  0.20 |  0.17 |
| compile 30 small patterns               |      0.62 |    0.04 |        0.48 |  0.21 |       |
| compile the same 30 again               |     0.022 |         |       0.021 | 0.005 |       |

Over the same 100 KB of text, and on short strings, against the `re`
equivalent:

| Operation                                   | pyecma262 |  `re` |
| ------------------------------------------- | --------: | ----: |
| `replace` with `g` and `<$&>`, 21,750 words |      1.31 |  5.07 |
| `replace` with `g` and `$2$1`               |      1.14 |  4.62 |
| `replace` with `g` and a function           |      11.7 |  4.95 |
| `match_all`, 21,750 matches                 |       7.2 |   5.1 |
| `split` on `\s+`                            |      2.10 |   2.3 |
| 10,000 `exec` on one short string           |       6.5 |  0.98 |
| 10,000 `exec` on 10,000 new short strings   |       9.2 |  0.89 |
| 10,000 `test` on 10,000 new short strings   |       4.8 |  0.65 |

A replacement function, `match_all` and single matches pay for a Python
object per match or per call; `match`, `split` and template `replace` build
their results natively. An ASCII string is read where it lies, without a
copy, and a short one is matched without being prepared at all. Searches for
a pattern that starts with a literal skip ahead with `memchr`'s SIMD routines
(`str.find` in the pure-Python matcher). `compile` keeps the 512 programs it
built last; the first compilation of a pattern is Python, as is the parser.

On catastrophic patterns the failure memo (see Safety) keeps pyecma262 linear
where backtracking engines are exponential: `(a+)+b` against 24 `a`s and a `!`
takes 1,060 ms in `re`, 610 ms in regress and 145 ms in Node, and 0.3 ms here;
against 28 `a`s regress takes 10 seconds, and against 100,000 pyecma262 takes
21 ms. The native matcher releases the GIL on inputs of 16,384 characters or
more.

## Errors

All exceptions derive from `RegExpError`:

| Exception             | Also a         | Meaning                                                     |
| --------------------- | -------------- | ----------------------------------------------------------- |
| `RegExpSyntaxError`   | `ValueError`   | JavaScript would throw a `SyntaxError`; has `reason` and `position` |
| `RegExpLimitError`    | `ValueError`   | a valid pattern beyond this library's limits (nesting depth) |
| `StepLimitError`      | `RuntimeError` | an operation ran out of budget: no answer                   |
| `SurrogateSplitError` | `ValueError`   | a position inside a surrogate pair has no Python index      |

## Differences from JavaScript

- `last_index` is a Python index (see above). Assigning one inside a surrogate
  pair is impossible from Python, except in a string whose pair is made of two
  separate lone surrogates; there, under `u` or `v`, matching starts at the
  start of the pair, as V8 does.
- Match results are `Match` objects, not arrays, and a `groups` object is a
  `dict` (or `None` without named groups).
- The budgets above: JavaScript would run a catastrophic pattern for as long as
  it takes.
- The Unicode version is 18.0, which may be ahead of or behind a given
  JavaScript engine's.

## Testing

The test suite runs about 5,750 tests, on whichever matcher is installed (CI
runs it on both):

- **Test262.** Every RegExp test of the official ECMAScript conformance suite
  that can apply to a library (67,814 assertions from 1,051 files, the syntax
  tests, `RegExp.escape`, and all 3,494 Unicode property escape tests),
  extracted with each test's own expectation.
- **Differential testing against Node.** About 380,000 cases (a structured
  corpus plus generated patterns) recorded with Node's results, replayed with
  pyecma262 and required to agree exactly. A second run switches the failure
  memo on from the first step.
- **Hand-written tables** of semantics, syntax per grammar, surrogate pairs and
  limits, each checked against Node by `tools/difftest/check_tables.py`.
- **The two matchers against each other.** The differential cases and more run
  on both, which must agree on every result and on the steps each operation
  charged, including under budgets cut to just below what an operation needs.

The tests have been checked to fail when bugs are planted in either matcher.
See
[CONTRIBUTING.md](https://github.com/mgilbir/pyecma262/blob/main/CONTRIBUTING.md)
to run and regenerate them, and
[docs/architecture.md](https://github.com/mgilbir/pyecma262/blob/main/docs/architecture.md)
for how the engine works.

## License

MIT License - see
[LICENSE](https://github.com/mgilbir/pyecma262/blob/main/LICENSE). The test
data extracted from Test262 is under Test262's own license, in
`tests/data/TEST262_LICENSE`.
