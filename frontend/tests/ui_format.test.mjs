import assert from "node:assert/strict";
import test from "node:test";

const { formatMoney, renderTable } = await import("../src/components/ui.js");

test("money formatting preserves zero and does not display unavailable values as zero", () => {
  assert.match(formatMoney(0), /0\.00/);
  assert.equal(formatMoney(null), "—");
  assert.equal(formatMoney(undefined), "—");
  assert.equal(formatMoney(Number.NaN), "—");
  assert.equal(formatMoney(Number.POSITIVE_INFINITY), "—");
});

function makeElement(tag = "div") {
  return {
    tagName: tag,
    className: "",
    textContent: "",
    children: [],
    append(...nodes) {
      this.children.push(...nodes);
    },
    replaceChildren(...nodes) {
      this.children = nodes;
    },
  };
}

test("renderTable applies per-column tone classes without changing cell text", () => {
  const container = makeElement();
  globalThis.document = {
    createElement: (tag) => makeElement(tag),
    getElementById: (id) => (id === "tone-table" ? container : null),
  };

  renderTable(
    "tone-table",
    [
      { label: "Label", key: "label" },
      {
        label: "P/L",
        key: "pnl",
        render: (row) => (row.pnl > 0 ? `+${row.pnl}` : row.pnl < 0 ? `-${Math.abs(row.pnl)}` : "0"),
        tone: (row) => (row.pnl > 0 ? "positive" : row.pnl < 0 ? "negative" : "zero"),
      },
      {
        label: "Price",
        key: "price",
        render: (row) => (row.price === null ? "Unavailable" : String(row.price)),
        tone: (row) => (row.price === null ? "unavailable" : "neutral"),
      },
    ],
    [
      { label: "gain", pnl: 4, price: 10 },
      { label: "loss", pnl: -3, price: 9 },
      { label: "flat", pnl: 0, price: null },
    ],
    ""
  );

  const rows = container.children[0].children[1].children;
  assert.deepEqual(rows.map((row) => row.children.map((cell) => cell.textContent)), [
    ["gain", "+4", "10"],
    ["loss", "-3", "9"],
    ["flat", "0", "Unavailable"],
  ]);
  assert.deepEqual(rows.map((row) => row.children[1].className), [
    "value-positive",
    "value-negative",
    "value-zero",
  ]);
  assert.deepEqual(rows.map((row) => row.children[2].className), [
    "value-neutral",
    "value-neutral",
    "value-unavailable",
  ]);
});
