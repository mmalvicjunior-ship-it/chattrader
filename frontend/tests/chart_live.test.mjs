import assert from "node:assert/strict";
import test from "node:test";

global.document = {
  documentElement: { dataset: {} },
  createElement: () => ({}),
  getElementById: () => null,
};

const {
  applyChartLegend,
  fitCharts,
  liveCandleTime,
  renderAllCharts,
  resetLiveCandleState,
  subscribeChartLegend,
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
  const chart = () => {
    const instance = {
      resizes: 0,
      fits: 0,
      resize() {
        instance.resizes += 1;
      },
      timeScale() {
        return {
          fitContent() {
            instance.fits += 1;
          },
        };
      },
    };
    return instance;
  };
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
    newestLiveTickEpoch: null,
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

test("historical candles render while analysis is unavailable", () => {
  const state = makeState();
  const market = {
    symbol: "R50",
    candles: [{
      time: "2026-11-29T12:34:00Z",
      open: 100,
      high: 102,
      low: 99,
      close: 101,
      volume: 0,
    }],
  };

  renderAllCharts(state, {
    market,
    interval: "1m",
    visibility: {
      ma: [false, false, false],
      rsi: false,
      macd: false,
      volume: false,
      atr: false,
      patternMarkers: false,
    },
  });

  assert.equal(state.candleSeries.dataSets[0].length, 1);
  assert.equal(state.candleSeries.dataSets[0][0].close, 101);
  assert.equal(state.lastHistoricalCandle.close, 101);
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
    volume: 500,
  });

  assert.equal(updateLiveCandle(state, { epoch: SAMPLE_EPOCH + 1, quote: 98 }, "1m"), true);
  assert.deepEqual(state.candleSeries.updates[1], {
    time,
    open: 100,
    high: 103,
    low: 98,
    close: 98,
    volume: 500,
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
  assert.deepEqual(
    state.volumeHistogram.updates.map((point) => point.value),
    [500, 500, 0]
  );
});

test("distinct Kraken trades accumulate volume in the current candle", () => {
  const state = makeState();
  const time = liveCandleTime({ epoch: SAMPLE_EPOCH }, "1m");
  state.lastHistoricalCandle = { time, open: 100, high: 101, low: 99, close: 100, volume: 3 };
  state.chartLastTime = time;

  assert.equal(
    updateLiveCandle(state, { epoch: SAMPLE_EPOCH, quote: 102, trade_id: 7, volume: 0.5 }, "1m"),
    true
  );
  assert.equal(state.candleSeries.updates[0].volume, 3.5);

  assert.equal(
    updateLiveCandle(state, { epoch: SAMPLE_EPOCH, quote: 102, trade_id: 8, volume: 0.75 }, "1m"),
    true
  );
  assert.equal(state.candleSeries.updates[1].volume, 4.25);

  assert.equal(
    updateLiveCandle(state, { epoch: SAMPLE_EPOCH, quote: 102, trade_id: 7, volume: 0.5 }, "1m"),
    false
  );
  assert.equal(state.candleSeries.updates.length, 2);
  assert.deepEqual(
    state.volumeHistogram.updates.map((point) => point.value),
    [3.5, 4.25]
  );
});

test("older ticks within the same candle cannot overwrite newer OHLC or volume", () => {
  const state = makeState();
  const firstEpoch = SAMPLE_EPOCH + 10;

  assert.equal(
    updateLiveCandle(
      state,
      { epoch: firstEpoch, quote: 105, trade_id: "newer", volume: 2 },
      "1m"
    ),
    true
  );
  assert.equal(
    updateLiveCandle(
      state,
      { epoch: firstEpoch - 3, quote: 98, trade_id: "older", volume: 7 },
      "1m"
    ),
    false
  );

  assert.deepEqual(state.liveCandle, {
    time: liveCandleTime({ epoch: firstEpoch }, "1m"),
    open: 105,
    high: 105,
    low: 105,
    close: 105,
    volume: 2,
  });
  assert.equal(state.candleSeries.updates.length, 1);
});

test("a trade ID is counted only once even if replayed with another timestamp", () => {
  const state = makeState();
  const original = { epoch: SAMPLE_EPOCH, quote: 100, trade_id: "kraken-1", volume: 0.4 };

  assert.equal(updateLiveCandle(state, original, "1m"), true);
  assert.equal(
    updateLiveCandle(
      state,
      { ...original, epoch: SAMPLE_EPOCH + 1, quote: 101, volume: 0.4 },
      "1m"
    ),
    false
  );
  assert.equal(state.liveCandle.close, 100);
  assert.equal(state.liveCandle.volume, 0.4);
});

test("live candle aggregation is retained while chart rendering is coalesced per frame", () => {
  const state = makeState();
  const frames = [];
  state.requestAnimationFrame = (callback) => {
    frames.push(callback);
    return frames.length;
  };

  assert.equal(
    updateLiveCandle(
      state,
      { epoch: SAMPLE_EPOCH, quote: 100, trade_id: "1", volume: 0.5 },
      "1m"
    ),
    true
  );
  assert.equal(
    updateLiveCandle(
      state,
      { epoch: SAMPLE_EPOCH + 1, quote: 104, trade_id: "2", volume: 0.75 },
      "1m"
    ),
    true
  );
  assert.equal(
    updateLiveCandle(
      state,
      { epoch: SAMPLE_EPOCH + 2, quote: 98, trade_id: "3", volume: 1.25 },
      "1m"
    ),
    true
  );

  assert.equal(frames.length, 1);
  assert.equal(state.candleSeries.updates.length, 0);
  assert.deepEqual(state.liveCandle, {
    time: liveCandleTime({ epoch: SAMPLE_EPOCH }, "1m"),
    open: 100,
    high: 104,
    low: 98,
    close: 98,
    volume: 2.5,
  });

  frames[0]();
  assert.equal(state.candleSeries.updates.length, 1);
  assert.deepEqual(state.candleSeries.updates[0], state.liveCandle);
  assert.deepEqual(state.volumeHistogram.updates, [
    { time: state.liveCandle.time, value: 2.5 },
  ]);
});

test("live volume survives a chart redraw and updates the histogram", () => {
  const state = makeState();
  const base = Math.floor(SAMPLE_EPOCH / 60) * 60;
  const market = {
    candles: [
      { time: new Date(base * 1000).toISOString(), open: 100, high: 104, low: 99, close: 103, volume: 10 },
    ],
  };
  const visibility = {
    ma: [false, false, false],
    rsi: false,
    macd: false,
    volume: true,
    atr: false,
    patternMarkers: false,
  };

  renderAllCharts(state, { market, analysis: {}, interval: "1m", visibility });
  assert.deepEqual(state.volumeHistogram.dataSets[0], [{ time: base, value: 10 }]);

  assert.equal(
    updateLiveCandle(state, { epoch: SAMPLE_EPOCH, quote: 106, trade_id: 9, volume: 2 }, "1m"),
    true
  );
  assert.equal(state.candleSeries.updates[0].volume, 12);
  assert.equal(state.volumeHistogram.updates.at(-1).value, 12);

  renderAllCharts(state, { market, analysis: {}, interval: "1m", visibility });
  assert.equal(state.volumeHistogram.dataSets[1][0].value, 12);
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

test("legend lookup map follows historical renders and live ticks", () => {
  const state = makeState();
  const base = Math.floor(SAMPLE_EPOCH / 60) * 60;
  const market = {
    symbol: "AAPL",
    candles: [
      { time: new Date((base - 60) * 1000).toISOString(), open: 99, high: 102, low: 98, close: 101, volume: 4 },
      { time: new Date(base * 1000).toISOString(), open: 101, high: 104, low: 100, close: 103, volume: 6 },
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
  assert.equal(state.candleMap.size, 2);
  assert.equal(state.legendMeta.symbol, "AAPL");

  assert.equal(updateLiveCandle(state, { epoch: SAMPLE_EPOCH, quote: 107 }, "1m"), true);
  assert.equal(state.candleMap.size, 2);
  assert.equal(state.candleMap.get(String(base)).close, 107);

  resetLiveCandleState(state);
  assert.equal(state.candleMap.size, 0);
});

test("fitCharts resizes every chart but fits only visible panels", () => {
  const state = makeState();
  fitCharts(state, { rsi: true, macd: false, volume: false, atr: false });

  for (const key of ["price", "rsi", "macd", "volume", "atr"]) {
    assert.equal(state[key].resizes, 1, `${key} should resize after reparenting`);
  }
  assert.equal(state.price.fits, 1);
  assert.equal(state.rsi.fits, 1);
  assert.equal(state.macd.fits, 0);
  assert.equal(state.volume.fits, 0);
  assert.equal(state.atr.fits, 0);
});

test("re-subscribing the chart legend replaces rather than duplicates its handler", () => {
  const state = makeState();
  const handlers = new Set();
  state.price = {
    subscribeCrosshairMove(handler) {
      handlers.add(handler);
    },
    unsubscribeCrosshairMove(handler) {
      handlers.delete(handler);
    },
  };
  const element = { textContent: "" };

  subscribeChartLegend(state, element);
  assert.equal(handlers.size, 1);
  subscribeChartLegend(state, element);
  assert.equal(handlers.size, 1);
});

test("chart legend uses plain text with ordered OHLC values", () => {
  const element = { textContent: "" };
  applyChartLegend(
    element,
    { open: 100, high: 104.5, low: 98, close: 103.25 },
    { symbol: "AAPL", interval: "1m" }
  );
  assert.equal(
    element.textContent,
    "AAPL · 1m  O 100.00  H 104.50  L 98.00  C 103.25"
  );
  applyChartLegend(element, null, { symbol: "AAPL", interval: "1m" });
  assert.equal(element.textContent, "AAPL · 1m · waiting for candles");
});
