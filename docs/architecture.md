# Architecture

pyecma262 is a backtracking matcher, because ECMAScript's semantics are
backtracking semantics. Backreferences, lookarounds and the exact order in which
alternatives and quantifiers are tried (which decides what the captures hold)
are defined by the specification's continuation-passing matcher, and an
automaton cannot reproduce them in general. The engine follows that matcher
step for step and bounds what it costs (see "Bounded execution").

## Pipeline

```
pattern ──> _parser ──> AST (_ast) ──> _compiler ──> Program ──┬──> _vm.execute
                                                              └──> _bridge ──> _native
string ──> _regexp._Text (index maps, characters) ──> either matcher
```

- **`_parser`** reads the pattern as UTF-16 code units (combining surrogate
  pairs under `u`/`v`) in a single pass, with explicit stacks for open groups
  and for nested `v`-mode classes. It produces the final character sets:
  escapes, classes, case closure and `v`-mode set operations are all evaluated
  here, under the flags in effect where they appear (modifiers included). It
  checks every early error, counts groups and resolves group names.
- **`_compiler`** turns the AST into a flat instruction list. Every walk over
  the AST uses an explicit work stack.
- **`_vm`** runs a program over a list of integers (the characters) from a
  start position.
- **`_native`** (`native/src/lib.rs`, Rust) is the same matcher compiled. When
  it is installed, `_bridge` converts each compiled program for it once, and
  all matching runs there; see "Two matchers".
- **`_regexp`** is the public API: the String and RegExp built-ins written
  against the matcher, and the translation between the matcher's indices and
  Python's.

Nothing recurses on the structure of the pattern anywhere, so no pattern can
exhaust Python's stack. `MAX_NESTING_DEPTH` (200) bounds how deeply groups and
`v`-mode classes may nest; deeper patterns raise `RegExpLimitError`.

## Grammars

- `u` or `v`: the Unicode grammar of ECMA-262 22.2.1. Annex B never applies.
- Neither, with `Syntax.ANNEX_B` (the default): the grammar as amended by
  Annex B.1.2, which is what browsers and Node accept.
- Neither, with `Syntax.STRICT`: the main grammar alone.

Annex B needs to know, before parsing, whether the pattern has named groups
(`\k` means something else without them) and how many groups it has (a
DecimalEscape larger than the count is a legacy octal escape). A prescan
computes both; the parser then checks its own counts agree with it.

## Index spaces

JavaScript strings are UTF-16. Without `u`/`v` the matcher works on code
units; with them, on code points. `_Text` converts a Python string into that
list of characters once and keeps maps between matcher indices and Python
indices. The built-in algorithms (`exec`, `replace`, `split`, `matchAll`, ...)
run in matcher indices, which is equivalent to the specification's code unit
indices because every position they touch is a character boundary in that
space.

A Python index is always a code point boundary. Without `u`/`v` a match can
begin or end between the halves of a surrogate pair; such a position has no
Python index. Strings are still available (a half is a lone surrogate, as in
JavaScript), but asking for the position raises `SurrogateSplitError`. A
`RegExp` whose `lastIndex` falls inside a pair keeps that code unit position
internally, so global and sticky matching continue exactly as in JavaScript;
only reading `last_index` raises.

A Python string can hold a pair as two separate lone surrogates, which as
UTF-16 is the same string as the character they encode, and is treated so.
Under `u`/`v` a `last_index` between them names the middle of a code point;
matching then starts at the code point's start and the match reports that
start as its index, as V8 does. (The specification would report the
`lastIndex` itself as the index.)

## The program

Registers hold, for each group `g`, its start and end in slots `2g` and
`2g + 1` (-1 when undefined; group 0 is the whole match), then a counter and an
iteration mark for each counted loop.

Quantifiers are loops, never copies of their body:

- A quantifier over a single character (a character, a set, `.`) is one `STAR`
  instruction that scans as far as it may in one step and then gives characters
  back one at a time on backtracking.
- `?`, `*` and `+` over a body that cannot match empty are a `SPLIT` and a
  `JMP`, with a `RESET` of the body's captures for each iteration.
- Everything else is a counted loop: `LOOP_INIT` zeroes a counter, `LOOP`
  decides whether to iterate (greedy or lazy, by the counter against the
  bounds), `LOOP_ITER` records where the iteration began and resets the body's
  captures, and `LOOP_END` rejects an iteration past the minimum that matched
  empty (the specification's empty check) and counts the iteration.

So `a{1000000}` or `(?:ab){3,99999999999999999999}` is a handful of
instructions, and a program is linear in the size of its pattern. Bounds above
2^62 are clamped, which is unreachable by any input.

Lookbehind bodies are compiled backwards: their items in reverse order, with
`_B` opcodes that read the character before the position, which is the
specification's `direction = backward`. Backreferences inside a lookbehind
compare backwards for the same reason.

The compiler also records a set every match must begin with (used to skip
start positions quickly) and a lower bound on the length of any match (start
positions closer than that to the end are never tried).

## The matcher

`execute` is one loop over the instructions with an explicit backtrack stack.
Its frames are a resume point (`pc`, position), a greedy `STAR` that can give
back characters, a lazy `STAR` that can take more, and a lookaround barrier.
Register writes go to an undo log; every frame remembers the log's length, so
backtracking restores the registers it saw.

A lookaround pushes a barrier frame and runs its body on the same stack. When
the body succeeds, everything above the barrier is discarded, which is what
makes lookarounds atomic. When backtracking reaches the barrier, the body has
failed. Negative lookarounds swap the two outcomes.

## Two matchers

The native matcher is a port of `_vm`, not a different engine: it takes the
same program (flattened by `_bridge` into integer lists, sets as sorted ranges
with an ASCII table), backtracks in the same order and charges the same steps,
and its failure memo switches on at the same step with the same keys. Results
and step counts must be identical, which `tests/test_backends.py` checks
directly; a budget therefore runs out at the same point on either.

The string crosses once per `_Text` as bytes of a fixed width: its ASCII bytes,
its UTF-16 code units when it has no astral characters (without `u`/`v`), its
code points when it has no surrogates (with them), and otherwise the mapped
characters as 32-bit values. Rust copies them into its own array, except an
ASCII string's: the `Input` holds a reference to the `str` and reads the UTF-8
form the C API gives (`PyUnicode_AsUTF8AndSize`, through PyO3's
`PyBackedStr`), which for an ASCII string is the string's own storage. Nothing
depends on CPython's string layout either way, and no `unsafe` code is
involved. Not copying matters beyond the copy itself: two fresh megabyte
buffers per call can cost more in page faults than the search. Calls on
inputs of 16,384 characters or more release the GIL.

Crossing back costs more than crossing in, so the native matcher does as much
as it can per call. When the matcher's characters are the string's own (every
form but the mapped one), `match` with `g`, `split` and `replace` with `g`
and a template build their result, strings included, in Rust: the template is
parsed once, in Python, into literal text and group references. `match_all`
fetches matches in batches that grow from 16 to 4,096, so a consumer that
stops early pays little; when the budget runs out inside a batch, the matches
found before that point are yielded first and the error comes after them, as
it would one match at a time. A replacement function, and strings in the
mapped form, go through Python. A single `exec`, `test` or `search` is one
native call with the budget computed inline, and a string of ASCII
characters shorter than 16,384 is not prepared at all: Rust borrows it the
same way for the length of the call (its indices are matcher indices), and a
`_Text` is built only for a match that needs one. The registers, undo log,
backtracking stack and failure memo are allocated once per call and reused
for every start position and every match of a `g` operation.

Compiling stays in Python, so `compile` caches its programs: the 512 most
recently used, keyed by pattern, flags, syntax and whether the native
matcher is loaded, for patterns of at most 4,096 characters given as plain
`str`. A program is immutable once built, so sharing it between `RegExp`
objects is safe. Quantifiers compile to counted loops rather than copies, so
a program grows with its pattern; filled with 512 distinct patterns built to
make large programs (4,000 characters of `v`-mode set differences), the cache
held about 55 MB.

The wheel is built for the stable ABI, which free-threaded Pythons cannot
load; on those the build makes a wheel for that interpreter alone. The
module declares that it does not need the GIL, and its programs are frozen.
A `RegExp`, like its JavaScript counterpart, holds `last_index` and must not
be used from two threads at once.

Programs are validated when they are built (every jump, register, matcher,
table and trie index in range, repetition bounds, a `MATCH` at the end,
lookaround ends where they belong). What validation cannot see, such as a
jump into the middle of a lookaround, the matcher reports as an internal
`RuntimeError`; pyecma262's compiler never produces such programs, and a
fuzzer that feeds random programs to the matcher has found no panics. The
crate forbids `unsafe` code, so every index is bounds-checked. The stacks
are heap vectors bounded by the entry budget.

Its one dependency besides PyO3 is `memchr` (see "Finding where a match can
start"). A `memmem::Finder` holds AVX2 vectors and needs 32-byte alignment,
while a pyclass lives in memory Python allocated and aligned to 16 bytes; read
in place, it faulted. It is therefore boxed, and compile-time assertions keep
every pyclass at an alignment of 16 or less.

## Finding where a match can start

The compiler records two things every match must begin with: the characters
of the `CHAR` instructions that open the program (past any `SAVE`s), and a set
containing every possible first character. Assertions and lookarounds consume
nothing, so the set looks through them: the first character of `\b(?=a)\w`
is a word character. Outside sticky mode both matchers
skip ahead to the next position where the prefix occurs, or failing a prefix,
where the first character can match, before trying a start. Skipping costs no
steps, and since both skip to the same places, step counts stay identical.

The Python matcher searches with `str.find` on the original string whenever the
index spaces coincide, and, when the prefix does not occur at all, answers
"no match" before building its character list. The native matcher uses
`memchr`'s SIMD searches on byte input (`memmem` for a prefix, `memchr`,
`memchr2` or `memchr3` for a first set of up to three characters), and a
plain scan on wider input.

## Case-insensitive matching

Canonicalize (ECMA-262 22.2.2.7.3) is the legacy uppercase rule without
`u`/`v` and simple case folding with them. Rather than canonicalize at match
time, the compiler closes every set under case: a character or set matches
whatever canonicalizes to the same value as one of its members. A
backreference compares canonical values through a table.

Under `v`, a negated escape (`\P{...}`, `\W`, `\D`, `\S`) complements the case
closed set (MaybeSimpleCaseFolding then CharacterComplement), while under `u`
the complement is taken first and the class is closed afterwards. The two
differ for sets that are not closed under case: `/\P{Lu}/iu` matches `A`,
`/\P{Lu}/iv` does not. Strings in `v`-mode classes are stored folded and
compared against folded input.

## Bounded execution

Two budgets bound every operation, where an operation is one `exec`, `test`
or `search`, or a whole `replace`, `split`, `match` or `match_all`, which
share one budget across all the matching they do:

- **Steps**: every instruction is a step, and a `STAR` scan or a
  backreference comparison costs a step per character. The default is
  1,000,000 plus 100 per character of input.
- **Entries**: the backtrack stack, the undo log and the memo together may hold
  1,000,000 entries plus 2 per character.

Running out raises `StepLimitError`. Both budgets are checked every 4,096 steps
and charged in full when a match ends, so the overshoot is small and bounded.

### The failure memo

Without backreferences, captures cannot affect whether the rest of a match
succeeds. What can is the program counter, the position, and, for each counted
loop around the instruction, its counter (or just "at least the minimum" when
the loop is unbounded) and whether its iteration began at this position (for
the empty check). After 32,768 steps the matcher starts recording that state
at every choice point outside lookarounds. A state recorded before has either
failed or is in progress, so it is not explored again. That makes the classic
catastrophic patterns, `(a+)+b`, `(a|a)*b`, `(a*)*b`, polynomial, and most of
them linear.

A `STAR` explores many positions in one instruction, so with the memo on, a
greedy unbounded forward `STAR` scans one character at a time and records each
position it passes as a `STAR` state with the current registers. It stops at
the first position already recorded: every continuation from there on belongs
to a state that has failed. This keeps a `STAR` inside a loop, such as
`(?:a*)*b`, linear; without it each start of the inner loop would scan to the
end of the run and back, which is quadratic.

The memo counts toward the entry budget. If it grows too large it is dropped
and matching continues without it. Patterns with backreferences cannot use it
and rely on the step budget alone.

## Unicode data

All Unicode data is generated from one pinned version of the Unicode Character
Database (18.0.0) into `_unicode_tables.py`, by `tools/unicode/generate.py`.
Nothing comes from Python's `unicodedata`, whose version follows the
interpreter: the library answers the same on every Python.

Test262's property escape tests were generated from Unicode 17. The test
accepts exactly the differences Unicode 18 makes: newly assigned code points,
and a short list of property changes between the two versions, each checked
against the UCD 18 files (see `tests/test_unicode_properties.py`).

## Where JavaScript engines differ from the specification

pyecma262 follows the specification, with one exception that follows V8: the
reported index of a match from a `last_index` inside a surrogate pair under
`u`/`v` (see "Index spaces"). `RegExp.prototype.source` is escaped as V8
escapes it (`/` and line terminators), which the specification leaves to the
implementation.
