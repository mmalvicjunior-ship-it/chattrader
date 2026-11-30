import assert from "node:assert/strict";
import test from "node:test";

global.document = {
  documentElement: { dataset: {} },
  createElement: () => ({}),
  getElementById: () => null,
};

const {
  liveCandleTime,
  renderAllCharts,
  updateLiveCandle,
} = await import("../src/services/chart.js");

function makeSeries() {
  return {
    updates: [],
    dataSets: [],
    markers: [],
    update(candle) {
      this.updates.push(candle);
    },
    setData(data) {
      this.dataSets.push(data);
    },
    setMarkers(markers) {
      this.markers.push(markers);
    },
    applyOptions() {},
  };
}

function makeState() {
  const series = () => makeSeries();
  const chart = () => ({ timeScale: () => ({ fitContent() {} }) });
  return {
    candleSeries: series(),
    maSeries: [series(), series(), series()],
    rsiLine: series(),
    macdHistogram: series(),
    macdLine: series(),
    macdSignal: series(),
    volumeHistogram: series(),
    volumeAverage: series(),
    atrLine: series(),
    price: chart(),
    rsi: chart(),
    macd: chart(),
    volume: chart(),
    atr: chart(),
    liveCandle: null,
    chartLastTime: null,
    lastHistoricalCandle: null,
    lastLiveTickKey: null,
  };
}

const SAMPLE_EPOCH = Math.floor(Date.parse("2026-11-29T12:34:56Z") / 1000);

test("live candles use provider-aligned bucket timestamps", () => {
  assert.equal(liveCandleTime({ epoch: SAMPLE_EPOCH }, "1m"), Math.floor(SAMPLE_EPOCH / 60) * 60);
  assert.equal(liveCandleTime({ epoch: SAMPLE_EPOCH }, "5m"), Math.floor(SAMPLE_EPOCH / 300) * 300);
  assert.equal(liveCandleTime({ epoch: SAMPLE_EPOCH }, "15m"), Math.floor(SAMPLE_EPOCH / 900) * 900);
  assert.equal(liveCandleTime({ epoch: SAMPLE_EPOCH }, "4h"), Math.floor(SAMPLE_EPOCH / 14400) * 14400);
  assert.equal(liveCandleTime({ epoch: SAMPLE_EPOCH }, "1d"), "2026-11-29");
  assert.equal(liveCandleTime({ epoch: SAMPLE_EPOCH }, "1wk"), null);
  assert.equal(liveCandleTime({ epoch: 0 }, "1m"), null);
});

test("live ticks merge into the current candle without replacing history", () => {
  const state = makeState();
  const time = liveCandleTime({ epoch: SAMPLE_EPOCH }, "1m");
  state.lastHistoricalCandle = { time, open: 100, high: 102, low: 99, close: 101, volume: 500 };
  state.chartLastTime = time;

  assert.equal(updateLiveCandle(state, { epoch: SAMPLE_EPOCH, quote: 103 }, "1m"), true);
  assert.deepEqual(state.candleSeries.updates[0], {
    time,
    open: 100,
    high: 103,
    low: 99,
    close: 103,
    volume: 0,
  });

  assert.equal(updateLiveCandle(state, { epoch: SAMPLE_EPOCH + 1, quote: 98 }, "1m"), true);
  assert.deepEqual(state.candleSeries.updates[1], {
    time,
    open: 100,
    high: 103,
    low: 98,
    close: 98,
    volume: 0,
  });
  assert.equal(state.candleSeries.dataSets.length, 0);
  assert.equal(state.candleSeries.updates.length, 2);

  const nextEpoch = SAMPLE_EPOCH + 120;
  assert.equal(updateLiveCandle(state, { epoch: nextEpoch, quote: 99 }, "1m"), true);
  assert.deepEqual(state.candleSeries.updates[2], {
    time: liveCandleTime({ epoch: nextEpoch }, "1m"),
    open: 99,
    high: 99,
    low: 99,
    close: 99,
    volume: 0,
  });
});

test("duplicate, stale, out-of-order and invalid ticks are rejected", () => {
  const state = makeState();
  const tick = { epoch: SAMPLE_EPOCH, quote: 100 };
  assert.equal(updateLiveCandle(state, tick, "1m"), true);

  assert.equal(updateLiveCandle(state, tick, "1m"), false);
  assert.equal(updateLiveCandle(state, { epoch: SAMPLE_EPOCH - 120, quote: 99 }, "1m"), false);
  assert.equal(updateLiveCandle(state, { epoch: SAMPLE_EPOCH, quote: 0 }, "1m"), false);
  assert.equal(updateLiveCandle(state, { epoch: "not a time", quote: 100 }, "1m"), false);
  assert.equal(updateLiveCandle(state, { epoch: SAMPLE_EPOCH, quote: 100 }, "1wk"), false);
  assert.equal(state.candleSeries.updates.length, 1);
});

test("historical candles stay intact when a live tick updates the chart", () => {
  const state = makeState();
  const base = Math.floor(SAMPLE_EPOCH / 60) * 60;
  const market = {
    candles: [
      { time: new Date((base - 120) * 1000).toISOString(), open: 98, high: 101, low: 97, close: 100, volume: 10 },
      { time: new Date((base - 60) * 1000).toISOString(), open: 100, high: 103, low: 99, close: 102, volume: 12 },
      { time: new Date(base * 1000).toISOString(), open: 102, high: 104, low: 101, close: 103, volume: 14 },
    ],
  };
  const visibility = {
    ma: [false, false, false],
    rsi: false,
    macd: false,
    volume: false,
    atr: false,
    patternMarkers: false,
  };

  renderAllCharts(state, { market, analysis: {}, interval: "1m", visibility });
  assert.equal(state.candleSeries.dataSets.length, 1);
  assert.equal(state.candleSeries.dataSets[0].length, 3);
  assert.deepEqual(state.candleSeries.dataSets[0][2], {
    time: base,
    open: 102,
    high: 104,
    low: 101,
    close: 103,
  });

  assert.equal(updateLiveCandle(state, { epoch: SAMPLE_EPOCH, quote: 105 }, "1m"), true);
  assert.equal(state.candleSeries.dataSets.length, 1);
  assert.equal(state.candleSeries.updates.length, 1);
  assert.equal(state.candleSeries.updates[0].open, 102);
  assert.equal(state.candleSeries.updates[0].high, 105);
  assert.equal(state.candleSeries.updates[0].close, 105);
});
