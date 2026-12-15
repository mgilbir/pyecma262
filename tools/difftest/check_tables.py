"""Checks the hand-written case tables of the test suite against node.

    uv run python tools/difftest/check_tables.py

Every matching case in tests/semantics_cases.py is run under node, and every
syntax case is compiled under node without flags, with u and with v; a case
whose expectation node does not share is printed, and the exit status is 1.
(The syntax table's strict column has no node counterpart.) Run it
after adding or changing cases, so that the tables keep stating what
JavaScript does rather than what pyecma262 does.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "tests"))

import semantics_cases

SCRIPT = r"""
const cases = JSON.parse(require("fs").readFileSync(0, "utf8"));
const s = (u) => u === null ? null : String.fromCharCode(...u);
const out = [];
for (const [p, f, input, want] of cases) {
  let got;
  try {
    const m = new RegExp(s(p), s(f)).exec(s(input));
    got = m === null ? null : [...m].map((x) => x === undefined ? null : x);
  } catch (e) {
    got = "SyntaxError: " + e.message;
  }
  const w = want === null ? null : want.map(s);
  if (JSON.stringify(got) !== JSON.stringify(w)) out.push([s(p), s(f), s(input), got, w]);
}
console.log(JSON.stringify(out));
"""

SYNTAX_SCRIPT = r"""
const cases = JSON.parse(require("fs").readFileSync(0, "utf8"));
const s = (u) => String.fromCharCode(...u);
const ok = (p, f) => { try { new RegExp(p, f); return true; } catch (e) { return false; } };
const out = [];
for (const [p, annexB, u, v] of cases) {
  const got = [ok(s(p), ""), ok(s(p), "u"), ok(s(p), "v")];
  if (JSON.stringify(got) !== JSON.stringify([annexB, u, v])) out.push([s(p), got, [annexB, u, v]]);
}
console.log(JSON.stringify(out));
"""


def node(script: str, payload: object) -> list[list[object]]:
    result = subprocess.run(
        ["node", "-e", script], input=json.dumps(payload), capture_output=True, text=True, check=True
    )
    out: list[list[object]] = json.loads(result.stdout)
    return out


def units(s: str | None) -> list[int] | None:
    if s is None:
        return None
    b = s.encode("utf-16-le", "surrogatepass")
    return [int.from_bytes(b[i : i + 2], "little") for i in range(0, len(b), 2)]


def main() -> int:
    payload = [
        [units(p), units(f), units(s), None if want is None else [units(x) for x in want]]
        for p, f, s, want in semantics_cases.ALL
    ]
    bad = node(SCRIPT, payload)
    for p, f, s, got, want in bad:
        print(f"/{p}/{f} on {s!r}: node {got!r}, table {want!r}")
    print(f"{len(payload)} matching cases, {len(bad)} disagree with node")
    syntax = [[units(p), annex_b, u, v] for p, annex_b, _strict, u, v in semantics_cases.SYNTAX]
    bad_syntax = node(SYNTAX_SCRIPT, syntax)
    for p, got, want in bad_syntax:
        print(f"/{p}/ compiles (Annex B, u, v): node {got}, table {want}")
    print(f"{len(syntax)} syntax cases, {len(bad_syntax)} disagree with node")
    return 1 if bad or bad_syntax else 0


if __name__ == "__main__":
    sys.exit(main())
