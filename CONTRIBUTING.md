# Contributing to pyecma262

The priorities are, in order: correctness, security, performance. A change
that makes the engine faster at the cost of a wrong answer, or of an unbounded
match, is not an improvement. The library has no runtime dependencies and
should keep it that way; the native matcher depends on PyO3 and `memchr` only.

## Development setup

You need [uv](https://docs.astral.sh/uv/) and a stable Rust toolchain
([rustup](https://rustup.rs/)). Node.js (any current LTS) is only needed to
regenerate test data or to check the hand-written test tables.

```
uv sync                                          # builds the native matcher (release mode)
PYECMA262_BACKEND=native uv run pytest           # about eight minutes
PYECMA262_BACKEND=python uv run pytest           # about two and a half
uv run ruff check .
uv run ruff format --check .
uv run mypy                                      # strict, over src, tests and tools
(cd native && cargo fmt --check && cargo clippy --release -- -D warnings)
```

`uv sync` rebuilds the extension whenever a file under `native/` changes.
Without a Rust toolchain the build skips it with a warning and the package
uses the pure-Python matcher, which is why the native run should set
`PYECMA262_BACKEND=native`: then a missing extension is an import error, not a
quietly slower test run. `PYECMA262_PURE=1 uv build --wheel` builds a
pure-Python wheel.

CI runs the suite on both matchers on Python 3.12 to 3.15, plus the linters,
`check_tables.py` (below) and the wheel builds. A change is ready when they
all pass.

## Two matchers

`src/pyecma262/_vm.py` (Python) and `native/src/lib.rs` (Rust) are the same
matcher, instruction for instruction, and must stay so: the same results, the
same backtracking order, the same step charges, the same budget checks and
the same moment the failure memo switches on. A change to one is a change to
both, in the same commit. `test_backends.py` runs the differential fixture,
the hand-written tables, generated loop cases and long inputs on both and
compares results and the steps left after every operation, also under step
budgets cut to just below and exactly at what an operation needs, a tiny
entry limit, and the memo on from the first step. It is skipped when the
native matcher is not installed.

`_bridge.py` flattens a compiled `Program` into the integer lists the Rust
`Program` takes. The Rust side validates every index on construction, so a
malformed program is a `ValueError`, and reports a broken invariant it meets
while matching as a `RuntimeError` instead of panicking. The crate forbids
`unsafe` code, but its dependencies do not: a type that needs more than
16-byte alignment must be boxed before it goes into a pyclass, because Python
allocates pyclass memory (see docs/architecture.md); compile-time assertions
enforce it. After changing the Rust matcher, run

```
uv run python tools/native/fuzz_programs.py --seed <n> --programs 200000
```

which feeds it random programs and fails on any panic.

## What the tests are

| File                          | What it checks                                                           |
| ----------------------------- | ------------------------------------------------------------------------ |
| `test_test262.py`             | every applicable RegExp assertion and syntax test of Test262             |
| `test_backends.py`            | the native matcher against the Python one: results and step counts       |
| `test_unicode_properties.py`  | Test262's property escape tests, against the Unicode 18 tables           |
| `test_differential.py`        | about 380,000 cases recorded from Node, with the memo off and forced on  |
| `test_semantics.py`           | hand-written matching cases, with the memo off and forced on             |
| `test_syntax.py`              | which patterns compile under Annex B, strict, `u` and `v`                |
| `test_api.py`                 | the Python API: flags, `Match`, `last_index`, replace, split, escape     |
| `test_surrogates.py`          | positions inside surrogate pairs                                         |
| `test_limits.py`              | step and entry budgets, nesting, large quantifiers, ReDoS shapes         |
| `test_readme.py`              | the README's examples                                                    |

Every expectation states what JavaScript does. Never change an expectation to
match the engine without checking it against Node first.

### The hand-written tables

`tests/semantics_cases.py` holds the matching and syntax tables. After adding
or changing a case, run

```
uv run python tools/difftest/check_tables.py
```

which runs every matching case, and every syntax case under the Annex B, `u`
and `v` grammars, in Node, and fails on any disagreement. Node has no strict
mode, so the strict column follows the specification's main grammar.

Write non-ASCII characters in test files as `\N{...}` names or `chr()` calls,
so the files stay reviewable and survive editors and tools that mangle them.

### A test must be seen to fail

Before relying on a new test, break the code it is meant to watch and check
that it fails, then restore the code. In the Rust matcher, rebuild after each
edit: `uv sync --reinstall-package pyecma262`, or, faster,
`PYO3_PYTHON=$PWD/.venv/bin/python cargo build --release --manifest-path
native/Cargo.toml --features pyo3/abi3-py312` and copy
`native/target/release/lib_native.so` over the extension in
`src/pyecma262/` (`_native.cpython-*.so`). Without `PYO3_PYTHON`, PyO3
builds for whichever Python it finds first, and the module may then fail to
load; the native tests are skipped, not failed, when it is missing, so check
`pyecma262.BACKEND` or run with `PYECMA262_BACKEND=native`, which makes a
missing native matcher an error. In Python, disable bytecode caching: a same-size edit undone within the same
second can otherwise leave Python running the stale bytecode of the edit.

```
export PYTHONDONTWRITEBYTECODE=1
find . -name __pycache__ -not -path "./.venv/*" -exec rm -rf {} +
```

## Differential testing against Node

`tools/difftest/fuzz.py` generates cases (a structured corpus from
`corpus.mjs` crossed with flags and inputs, random patterns, and a family of
nested loops) and compares pyecma262 with Node:

```
uv run python tools/difftest/fuzz.py run --random 50000 --loops 20000 --seed 3
```

It prints every disagreement. The oracle (`fuzz-oracle.mjs`) marks results
that hit a known V8 defect, and those are skipped and counted. Use a new seed
to explore; a disagreement is either a bug here, a V8 defect (document it in
the oracle), or V8 answering differently because of what ran before it in the
same process. Always re-run a disagreement in a fresh `node`, and work out
the specification's answer by hand. Two such cases have been seen, both with
a modifier group that adds `i` (`(?si-m:...)`, `(?mi-s:...)`), in about
500,000 cases. Fresh `node`, in every regexp tier, agreed with pyecma262 on
both. One reproduces every time after the same 27,851 preceding cases (seed
11, `--no-corpus --random 60000 --loops 60000`, case 27,851).

`test_differential.py` replays a recorded fixture without Node. To regenerate
it:

```
uv run python tools/difftest/fuzz.py fixture --random 30000 --loops 30000 \
    --seed 7 --out tests/data/difftest.json.gz
```

Cases that exceed the default step budget are run again with a larger one and
must still agree with Node; they must also be listed in `KNOWN_OVER_BUDGET` in
`test_differential.py`, with their step count. Each one there is exponential
backtracking that the failure memo cannot help with (the pattern has a
backreference). A new one means the engine got slower.

## Regenerating Test262 data

The fixtures in `tests/data` come from Test262 commit
`e4a5a93b463b02653ce963c58c9fabbfaec528d3`. The extractors run each test file
in Node with an instrumented harness and record each assertion's own expected
value, so the data does not depend on Node's answers.

```
git clone https://github.com/tc39/test262.git /tmp/test262
git -C /tmp/test262 checkout <commit>

node tools/test262/extract.mjs --test262 /tmp/test262 --out /tmp/test262_cases.json
node tools/test262/extract_property_escapes.mjs --test262 /tmp/test262 \
    --out /tmp/test262_property_escapes.json
node tools/test262/extract_escape.mjs --test262 /tmp/test262 \
    --out tests/data/test262_escape.json

gzip -9n < /tmp/test262_cases.json > tests/data/test262_cases.json.gz
gzip -9n < /tmp/test262_property_escapes.json > tests/data/test262_property_escapes.json.gz
```

At the pinned commit this reproduces the committed files byte for byte. After
moving to a newer commit, run the suite and look at every new failure: a
Test262 test the engine fails is a bug unless it cannot apply to a library
(those are listed in `NOT_APPLICABLE` in `test_test262.py`, with the reason).
Update `TEST262_LICENSE` if Test262's license changes.

## Regenerating the Unicode tables

```
uv run python -I tools/unicode/fetch_ucd.py /tmp/ucd
uv run python -I tools/unicode/generate.py /tmp/ucd src/pyecma262/_unicode_tables.py
```

The version is pinned in `tools/unicode/generate.py` (`UNICODE_VERSION`), and
the generator refuses files that declare another. To move to a new Unicode
version, change it there, regenerate, and review what
`test_unicode_properties.py` reports: Test262's data is generated from its own
Unicode version, and every difference between the two must be checked against
the UCD files before it is listed as expected.

## Commits

Keep commits focused, and describe what changed and why. Include the evidence:
which tests cover the change, and that they fail without it.

## Releasing

`.github/workflows/wheels.yml` builds every distribution on each pull request
and push to `main`, and publishes them when a GitHub release is published.
Each run makes:

- one stable-ABI wheel per platform, which cibuildwheel tests on every
  supported Python, and one wheel per free-threaded Python (3.14t, 3.15t) per
  platform. The platforms are manylinux and musllinux on x86_64 and aarch64,
  macOS on arm64 and x86_64, and Windows on x64 and arm64.
- the sdist, and a pure-Python wheel that pip falls back to where no native
  wheel fits, instead of building the sdist, which needs Rust.

Each native wheel is installed and tested with `PYECMA262_BACKEND=native`,
so a wheel whose module does not load fails instead of skipping the native
tests. The settings are under `[tool.cibuildwheel]` in `pyproject.toml`.
A check job then fails the run unless every expected file is there, with
valid metadata and no Linux tag that PyPI would reject.

Publishing uses PyPI's trusted publishing: PyPI trusts this workflow, so no
API token exists anywhere. After the upload, the workflow installs the release
from PyPI and uses it. That check comes too late to stop a release, since
every wheel was already tested before the upload; it reports a release that
does not install as users get it.

### One-time setup

1. On [pypi.org](https://pypi.org/manage/account/publishing/), add a
   pending trusted publisher:
   - project name: `pyecma262`
   - owner: `mgilbir`, repository: `pyecma262`
   - workflow name: `wheels.yml`
   - environment name: `pypi`
2. In the repository settings, create the environment `pypi`. Add yourself
   as a required reviewer, so that every upload waits for your approval, and
   allow deployments only from tags matching `v*`.

### Each release

1. Set `version` in `pyproject.toml` and merge that to `main`.
2. Publish a GitHub release whose tag is `v` followed by that version, such
   as `v0.1.0`. The workflow refuses a tag that does not match.

PyPI accepts each file name only once, and a release's metadata cannot be
edited, so a flawed release is fixed by releasing the next version. Files
missing from a release can still be added to it.
