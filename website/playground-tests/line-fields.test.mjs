// Unit tests for the playground's reading and rewriting of `%%metro line:`
// fields, run with `node --test`. The functions are lifted from app.js, which
// is a browser script with no exports.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const source = readFileSync(
  new URL("../public/playground/app.js", import.meta.url),
  "utf8",
);

function lift(name) {
  const start = source.indexOf(`function ${name}(`);
  assert.notEqual(start, -1, `${name} not found in app.js`);
  let depth = 0;
  for (let i = source.indexOf("{", start); i < source.length; i++) {
    if (source[i] === "{") depth++;
    if (source[i] === "}" && --depth === 0) return source.slice(start, i + 1);
  }
  throw new Error(`${name} is unbalanced`);
}

const { splitColorField, colorFieldIndex, rewriteColorField, stripLineColors } =
  new Function(
    'const LINE_STYLE_WORDS = new Set(["solid", "dashed", "dotted"]);' +
      [
        lift("splitColorField"),
        lift("colorFieldIndex"),
        lift("rewriteColorField"),
        lift("stripLineColors"),
      ].join("\n") +
      "; return { splitColorField, colorFieldIndex, rewriteColorField, stripLineColors };",
  )();

test("a colour field is found by content, wherever it sits", () => {
  assert.equal(colorFieldIndex(["a", "A"]), -1);
  assert.equal(colorFieldIndex(["a", "A", "dashed"]), -1);
  assert.equal(colorFieldIndex(["a", "A", "dashed", "inactive"]), -1);
  assert.equal(colorFieldIndex(["a", "A", "#f00", "dashed"]), 2);
  assert.equal(colorFieldIndex(["a", "A", "", "#f00"]), 3);
  assert.equal(colorFieldIndex(["a", "A", "Dashed", "#f00"]), 3);
});

test("pairs split on top-level commas only", () => {
  assert.deepEqual(splitColorField("#a, #b"), ["#a", "#b"]);
  assert.deepEqual(splitColorField("light-dark(#a, #b)"), ["#a", "#b"]);
  assert.deepEqual(splitColorField("rgb(1, 2, 3), #fff"), [
    "rgb(1, 2, 3)",
    "#fff",
  ]);
  assert.deepEqual(splitColorField(""), []);
});

test("pinning, changing and clearing a colour keeps the other fields", () => {
  const set = (text, hex) => rewriteColorField(text, hex);
  assert.equal(
    set("%%metro line: a | A", "#123456"),
    "%%metro line: a | A | #123456",
  );
  assert.equal(
    set("%%metro line: a | A | dashed | inactive", "#123456"),
    "%%metro line: a | A | #123456 | dashed | inactive",
  );
  assert.equal(
    set("%%metro line: a | A | #abcdef | dashed", "#123456"),
    "%%metro line: a | A | #123456 | dashed",
  );
  assert.equal(
    set("%%metro line: a | A | #abc, #def", "#123456"),
    "%%metro line: a | A | #123456, #def",
  );
  assert.equal(
    set("%%metro line: a | A | #abcdef", null),
    "%%metro line: a | A",
  );
  assert.equal(
    set("%%metro line: a | A | dashed | #abcdef", null),
    "%%metro line: a | A | dashed",
  );
});

test("stripping every colour keeps pairs' lines, styles, inactive and names", () => {
  const before = [
    "%%metro title: T",
    "%%metro line: a | A | #123456",
    "%%metro line: b | B | #0570b0, #7ab8e6 | dashed | inactive",
    "%%metro line: c | C | light-dark(#111, #eee)",
    "%%metro line: d | D | dotted",
    "%%metro line: e | Dashed inactive | #abc | solid",
    "%%metro line: f | F |  | dashed | #fff",
    "%%metro line: g | G",
    "graph LR",
    "  n1 -->|a| n2",
  ].join("\n");
  const after = [
    "%%metro title: T",
    "%%metro line: a | A",
    "%%metro line: b | B | dashed | inactive",
    "%%metro line: c | C",
    "%%metro line: d | D | dotted",
    "%%metro line: e | Dashed inactive | solid",
    "%%metro line: f | F |  | dashed",
    "%%metro line: g | G",
    "graph LR",
    "  n1 -->|a| n2",
  ].join("\n");
  assert.equal(stripLineColors(before), after);
  assert.equal(stripLineColors(after), after);
});
