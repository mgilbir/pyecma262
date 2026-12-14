# pyecma262

ECMAScript (JavaScript) regular expressions in pure Python, following the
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

The test suite runs about 5,700 tests:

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

The tests have been checked to fail when bugs are planted in the engine.
See [CONTRIBUTING.md](CONTRIBUTING.md) to run and regenerate them, and
[docs/architecture.md](docs/architecture.md) for how the engine works.

## License

MIT License - see [LICENSE](LICENSE). The test data extracted from Test262 is
under Test262's own license, in `tests/data/TEST262_LICENSE`.
