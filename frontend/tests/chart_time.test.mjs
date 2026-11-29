import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const chartSource = await readFile(
  new URL("../src/services/chart.js", import.meta.url),
  "utf8"
);

global.document = { createElement: () => ({}), getElementById: () => null };
const { toChartTime } = await import("../src/services/chart.js");

test("4h candles keep distinct timestamp keys within one UTC day", () => {
  const timestamps = [
    "2026-11-29T00:00:00Z",
    "2026-11-29T04:00:00Z",
    "2026-11-29T08:00:00Z",
    "2026-11-29T12:00:00Z",
    "2026-11-29T16:00:00Z",
    "2026-11-29T20:00:00Z",
  ];
  const keys = timestamps.map((time) => toChartTime(time, "4h"));
  assert.equal(new Set(keys).size, 6);
  assert.ok(keys.every((key) => typeof key === "number"));
});

test("4h chart times are ordered epoch seconds and daily candles remain dates", () => {
  const earlier = toChartTime("2026-11-29T00:00:00Z", "4h");
  const later = toChartTime("2026-11-29T04:00:00Z", "4h");
  assert.ok(later > earlier);
  assert.equal(toChartTime("2026-11-29T00:00:00Z", "1d"), "2026-11-29");
});

test("chart source classifies 4h as an intraday interval", () => {
  assert.match(
    chartSource,
    /INTRADAY_INTERVALS = new Set\(\[[^\]]*"4h"[^\]]*\]\)/
  );
});
