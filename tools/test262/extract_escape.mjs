// Extracts test262's RegExp.escape assertions as (input, expected) pairs.
//
//   node tools/test262/extract_escape.mjs --test262 /path/to/test262 \
//       --out tests/data/test262_escape.json
//
// Each test file in test/built-ins/RegExp/escape runs with RegExp.escape
// wrapped to remember its last call, and assert.sameValue recording the pair
// when its actual value is that call's result. The expectation is the test's
// own (the second argument), so a wrong engine would still record the right
// answer. Strings are stored as arrays of UTF-16 code units, so lone
// surrogates survive JSON intact.

import { execFileSync } from "child_process";
import fs from "fs";
import path from "path";
import process from "process";
import vm from "vm";

const args = process.argv.slice(2);
let root = "";
let outPath = "";
for (let i = 0; i < args.length; i++) {
  if (args[i] === "--test262") root = args[++i];
  else if (args[i] === "--out") outPath = args[++i];
}
if (!root || !outPath) {
  console.error("usage: node extract_escape.mjs --test262 <dir> --out <file>");
  process.exit(2);
}

const units = (s) => Array.from({ length: s.length }, (_, i) => s.charCodeAt(i));
const dir = path.join(root, "test/built-ins/RegExp/escape");
const harness = ["assert.js", "sta.js", "compareArray.js", "propertyHelper.js"].map((f) =>
  fs.readFileSync(path.join(root, "harness", f), "utf8"),
);
const commit = execFileSync("git", ["-C", root, "rev-parse", "HEAD"], { encoding: "utf8" }).trim();

const cases = [];
const skipped = [];
let asserts = 0;
for (const f of fs.readdirSync(dir).filter((x) => x.endsWith(".js")).sort()) {
  const ctx = vm.createContext({ console });
  for (const h of harness) vm.runInContext(h, ctx);
  let last = null;
  ctx.__record = (input, output) => {
    last = { input, output };
  };
  ctx.__assert = (actual, expected) => {
    asserts++;
    if (last !== null && typeof expected === "string" && Object.is(actual, last.output)) {
      cases.push({ file: f, input: units(last.input), expected: units(expected) });
    }
    last = null;
  };
  vm.runInContext(
    `{
      const orig = RegExp.escape;
      RegExp.escape = function (s) { const r = orig.call(this, s); if (typeof s === "string") __record(s, r); return r; };
      const same = assert.sameValue;
      assert.sameValue = function (a, e, m) { __assert(a, e); return same(a, e, m); };
    }`,
    ctx,
  );
  try {
    vm.runInContext(fs.readFileSync(path.join(dir, f), "utf8"), ctx, { filename: f });
  } catch (e) {
    // Tests of the function object itself (realms, property descriptors)
    // need host hooks this runner does not provide; they assert nothing
    // about escaping.
    skipped.push(`${f}: ${e.message}`);
  }
}
fs.writeFileSync(outPath, JSON.stringify({ meta: { test262Commit: commit, cases: cases.length, asserts, skipped }, cases }));
console.error(`recorded ${cases.length} cases from ${asserts} assertions; skipped ${skipped.join('; ') || 'none'}`);
