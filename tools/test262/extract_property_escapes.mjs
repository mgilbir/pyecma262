// Extracts Test262's generated Unicode property escape tests as code point ranges.
//
//   node tools/test262/extract_property_escapes.mjs --test262 /path/to/test262 \
//       --out tests/data/test262_property_escapes.json
//
// Each file in test/built-ins/RegExp/property-escapes/generated/ builds strings
// spanning whole Unicode ranges with buildString({loneCodePoints, ranges}) and
// checks them with testPropertyEscapes(regExp, string, expression): the regex,
// such as /^\p{Alphabetic}+$/u, must match the whole string. Embedding those
// strings would take hundreds of megabytes, so this records the ranges instead
// and the Python test rebuilds the strings.
//
// Nothing here asks the engine running it for an answer: the expectations are
// the test files' own, so they do not depend on that engine's Unicode version.
// The files declare the version they were generated from, which is recorded.

import { execFileSync } from "child_process";
import fs from "fs";
import path from "path";
import process from "process";
import vm from "vm";

const args = process.argv.slice(2);
let test262Root = "";
let outPath = "";
for (let i = 0; i < args.length; i++) {
  if (args[i] === "--test262") test262Root = args[++i];
  else if (args[i] === "--out") outPath = args[++i];
}
if (!test262Root || !outPath) {
  console.error("usage: node extract_property_escapes.mjs --test262 <dir> --out <file>");
  process.exit(2);
}

const dir = path.join(test262Root, "test/built-ins/RegExp/property-escapes/generated");
let test262Commit = "";
try {
  test262Commit = execFileSync("git", ["-C", test262Root, "rev-parse", "HEAD"], { encoding: "utf8" }).trim();
} catch {
  // Not a git checkout.
}

const files = fs.readdirSync(dir).filter((f) => f.endsWith(".js")).sort();
const cases = [];
const versions = new Set();
const looseAsserts = [];
for (const f of files) {
  const rel = `test/built-ins/RegExp/property-escapes/generated/${f}`;
  const content = fs.readFileSync(path.join(dir, f), "utf8");
  const m = /Unicode v(\d+\.\d+\.\d+)/.exec(content);
  if (!m) {
    console.error(`${rel}: no Unicode version line`);
    process.exit(1);
  }
  versions.add(m[1]);

  let checks = 0;
  const context = {
    buildString(spec) {
      // A marker standing for the string; only testPropertyEscapes reads it.
      return { loneCodePoints: [...spec.loneCodePoints], ranges: spec.ranges.map((r) => [r[0], r[1]]) };
    },
    testPropertyEscapes(regExp, symbols, expression) {
      checks++;
      cases.push({
        file: rel,
        name: `${f}#${checks}`,
        pattern: regExp.source,
        flags: regExp.flags,
        expression,
        loneCodePoints: symbols.loneCodePoints,
        ranges: symbols.ranges,
      });
    },
    // Any.js also asserts that \P{Any} matches nothing, through a plain
    // assert() whose expression this cannot see. It is listed in meta so
    // that a hand-written test covers it (tests/test_unicode_properties.py).
    assert() {
      looseAsserts.push(rel);
    },
  };
  vm.createContext(context);
  vm.runInContext(content, context, { filename: rel });
  if (checks === 0) {
    console.error(`${rel}: no testPropertyEscapes call`);
    process.exit(1);
  }
}

if (versions.size !== 1) {
  console.error(`expected one Unicode version, found ${[...versions].join(", ")}`);
  process.exit(1);
}

fs.mkdirSync(path.dirname(outPath), { recursive: true });
const lines = cases.map((c) => JSON.stringify(c));
fs.writeFileSync(
  outPath,
  `{"meta": ${JSON.stringify({ test262Commit, unicodeVersion: [...versions][0], files: files.length, cases: cases.length, looseAsserts })},\n"cases": [\n${lines.join(",\n")}\n]}\n`,
);
console.log(`captured ${cases.length} property escape checks from ${files.length} files (Unicode ${[...versions][0]}) -> ${outPath}`);
