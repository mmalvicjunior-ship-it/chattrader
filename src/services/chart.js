// Chart rendering with the free TradingView Lightweight Charts library (v4.2.3,
// vendored in frontend/vendor). All indicator maths stays in the Python backend.
// Chart instances are created once; toggles only clear or populate their series.

const INTRADAY_INTERVALS = new Set(["1m", "5m", "15m", "30m", "1h", "4h"]);
const INTERVAL_SECONDS = { "1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400 };
const MAX_PATTERN_MARKERS = 12;
const MAX_LIVE_TICK_KEYS = 2000;

const PATTERN_SHAPES = {
  bullish: "arrowUp",
  bearish: "arrowDown",
  neutral: "circle",
};
const PATTERN_POSITIONS = {
  bullish: "belowBar",
  bearish: "aboveBar",
  neutral: "inBar",
};
const PATTERN_COLORS = {
  bullish: "#3fbf7f",
  bearish: "#f27171",
  neutral: "#e8b84b",
};

function chartTheme() {
  const light = document.documentElement.dataset.theme === "light";
  return light
    ? {
        background: "#ffffff",
        text: "#16213b",
        grid: "#e8ecf4",
        border: "#dbe2ed",
        accent: "#4f46e5",
        volumeFill: "rgba(79, 70, 229, 0.24)",
        up: "#16825d",
        down: "#c94452",
        ma1: "#b26a00",
        ma2: "#4f46e5",
        ma3: "#7c3aed",
        rsi: "#b26a00",
        rsiHigh: "#c2410c",
        rsiLow: "#4f46e5",
        macdHistogram: "#4f46e5",
        macd: "#b26a00",
        macdSignal: "#7c3aed",
      }
    : {
        background: "#151f36",
        text: "#edf2ff",
        grid: "#2a3856",
        border: "#2a3856",
        accent: "#8b8cf7",
        volumeFill: "rgba(139, 140, 247, 0.32)",
        up: "#34d399",
        down: "#fb7185",
        ma1: "#f0b35a",
        ma2: "#8b8cf7",
        ma3: "#c084fc",
        rsi: "#f0b35a",
        rsiHigh: "#fb7185",
        rsiLow: "#8b8cf7",
        macdHistogram: "#8b8cf7",
        macd: "#f0b35a",
        macdSignal: "#c084fc",
      };
}

function chartOptions(theme) {
  return {
    autoSize: true,
    layout: {
      background: { type: LightweightCharts.ColorType.Solid, color: theme.background },
      textColor: theme.text,
      fontFamily: "Inter, Segoe UI, system-ui, sans-serif",
      fontSize: 12,
    },
    grid: {
      vertLines: { color: theme.grid },
      horzLines: { color: theme.grid },
    },
    rightPriceScale: { borderColor: theme.border },
    timeScale: { borderColor: theme.border, timeVisible: true, secondsVisible: false },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
  };
}

export function toChartTime(isoTime, interval) {
  if (!INTRADAY_INTERVALS.has(interval)) return isoTime.slice(0, 10);
  const withTimezone = /[zZ]|[+-]\d{2}:?\d{2}$/.test(isoTime) ? isoTime : `${isoTime}Z`;
  return Math.floor(Date.parse(withTimezone) / 1000);
}

function tickEpoch(tick) {
  const raw = tick?.epoch ?? tick?.time;
  if (typeof raw === "number") return Number.isFinite(raw) ? raw : null;
  if (typeof raw !== "string" || !raw) return null;
  const withTimezone = /[zZ]|[+-]\d{2}:?\d{2}$/.test(raw) ? raw : `${raw}Z`;
  const parsed = Date.parse(withTimezone);
  return Number.isFinite(parsed) ? parsed / 1000 : null;
}

export function liveCandleTime(tick, interval) {
  const epoch = tickEpoch(tick);
  const seconds = INTERVAL_SECONDS[interval];
  if (epoch === null || epoch <= 0 || !seconds) return null;
  const bucketEpoch = Math.floor(epoch / seconds) * seconds;
  return interval === "1d"
    ? new Date(bucketEpoch * 1000).toISOString().slice(0, 10)
    : bucketEpoch;
}

function legendValue(value, digits = 2) {
  return Number.isFinite(Number(value)) ? Number(value).toFixed(digits) : "—";
}

export function applyChartLegend(element, candle, meta = {}) {
  if (!element) return;
  const prefix = [meta.symbol, meta.interval].filter(Boolean).join(" · ");
  if (!candle) {
    element.textContent = prefix ? `${prefix} · waiting for candles` : "Waiting for candles";
    return;
  }
  const parts = [
    prefix,
    `O ${legendValue(candle.open)}`,
    `H ${legendValue(candle.high)}`,
    `L ${legendValue(candle.low)}`,
    `C ${legendValue(candle.close)}`,
  ].filter(Boolean);
  element.textContent = parts.join("  ");
}

export function subscribeChartLegend(state, element) {
  if (!element || !state?.price || typeof state.price.subscribeCrosshairMove !== "function") {
    return;
  }
  // Calling this during a re-render must not accumulate crosshair handlers.
  if (typeof state.legendUnsubscribe === "function") state.legendUnsubscribe();
  const handler = (param) => {
    const hovered = param?.seriesData?.get?.(state.candleSeries) || null;
    const key = hovered ? param.time : undefined;
    const candle = hovered || (key === undefined ? null : state.candleMap?.get(String(key))) || null;
    applyChartLegend(element, candle, state.legendMeta);
  };
  state.price.subscribeCrosshairMove(handler);
  state.legendUnsubscribe = () => {
    if (typeof state.price.unsubscribeCrosshairMove === "function") {
      state.price.unsubscribeCrosshairMove(handler);
    }
  };
  applyChartLegend(
    element,
    state.liveCandle || state.lastHistoricalCandle || null,
    state.legendMeta
  );
}

// Reparenting the shared chart can invalidate its measured size. Fit only after
// the destination view is visible; hidden panels are resized but not fitted.
export function fitCharts(state, visibility = {}) {
  if (!state) return;
  const charts = [
    [state.price, true],
    [state.rsi, visibility.rsi !== false],
    [state.macd, visibility.macd !== false],
    [state.volume, visibility.volume !== false],
    [state.atr, visibility.atr !== false],
  ];
  charts.forEach(([chart, enabled]) => {
    if (!chart) return;
    if (typeof chart.resize === "function") chart.resize();
    const scale = typeof chart.timeScale === "function" ? chart.timeScale() : chart.timeScale;
    if (enabled && typeof scale?.fitContent === "function") {
      scale.fitContent();
    }
  });
}

export function resetLiveCandleState(state) {
  if (!state) return;
  state.liveRenderGeneration = (state.liveRenderGeneration || 0) + 1;
  if (state.liveRenderFrame !== null && state.liveRenderFrame !== undefined) {
    const cancelFrame = state.cancelAnimationFrame || globalThis.cancelAnimationFrame;
    if (typeof cancelFrame === "function") cancelFrame(state.liveRenderFrame);
  }
  state.liveRenderFrame = null;
  state.pendingLiveCandle = null;
  state.newestLiveTickEpoch = null;
  state.liveCandle = null;
  state.chartLastTime = null;
  state.lastHistoricalCandle = null;
  state.lastLiveTickKey = null;
  state.liveTickKeys = new Set();
  state.liveTickKeyOrder = [];
  state.candleMap = new Map();
}

function flushLiveCandleRender(state, candle) {
  state.candleSeries.update(candle);
  if (state.volumeHistogram?.update && state.volumeVisible !== false) {
    state.volumeHistogram.update({ time: candle.time, value: candle.volume });
  }
  applyChartLegend(state.legendElement, candle, state.legendMeta);
}

function scheduleLiveCandleRender(state, candle) {
  state.pendingLiveCandle = candle;
  if (state.liveRenderFrame !== null && state.liveRenderFrame !== undefined) return;

  const requestFrame = state.requestAnimationFrame || globalThis.requestAnimationFrame;
  if (typeof requestFrame !== "function") {
    state.pendingLiveCandle = null;
    flushLiveCandleRender(state, candle);
    return;
  }

  const generation = state.liveRenderGeneration || 0;
  state.liveRenderFrame = requestFrame(() => {
    state.liveRenderFrame = null;
    if ((state.liveRenderGeneration || 0) !== generation) return;
    const pending = state.pendingLiveCandle;
    state.pendingLiveCandle = null;
    if (pending) flushLiveCandleRender(state, pending);
  });
}

export function updateLiveCandle(state, tick, interval) {
  const epoch = tickEpoch(tick);
  const quote = Number(tick?.quote);
  const time = liveCandleTime(tick, interval);
  if (!state?.candleSeries?.update || epoch === null || epoch <= 0 ||
      !Number.isFinite(quote) || quote <= 0 || time === null) {
    return false;
  }

  if (state.newestLiveTickEpoch !== null && state.newestLiveTickEpoch !== undefined &&
      epoch < state.newestLiveTickEpoch) {
    return false;
  }

  const tradeId = tick?.trade_id;
  const tickKey = tradeId !== null && tradeId !== undefined
    ? `trade:${String(tradeId)}`
    : `${epoch}:${quote}`;
  if (!state.liveTickKeys) state.liveTickKeys = new Set();
  if (!state.liveTickKeyOrder) state.liveTickKeyOrder = [];
  if (state.liveTickKeys.has(tickKey)) return false;
  if (state.chartLastTime !== null && time < state.chartLastTime) return false;

  let previous = state.liveCandle || null;
  if (!previous && state.lastHistoricalCandle?.time === time) {
    previous = state.lastHistoricalCandle;
  }
  if (previous && time < previous.time) return false;

  const sameBucket = Boolean(previous && previous.time === time);
  const rawVolume = Number(tick?.volume);
  const tradeVolume = Number.isFinite(rawVolume) && rawVolume >= 0 ? rawVolume : 0;
  const previousVolume = sameBucket ? Number(previous.volume) : 0;
  const baseVolume = Number.isFinite(previousVolume) && previousVolume >= 0 ? previousVolume : 0;
  const candle = {
    time,
    open: sameBucket ? Number(previous.open) : quote,
    high: sameBucket ? Math.max(Number(previous.high), quote) : quote,
    low: sameBucket ? Math.min(Number(previous.low), quote) : quote,
    close: quote,
    volume: baseVolume + tradeVolume,
  };
  if (![candle.open, candle.high, candle.low, candle.close].every(Number.isFinite)) {
    return false;
  }

  state.liveCandle = candle;
  state.chartLastTime = time;
  state.newestLiveTickEpoch = epoch;
  if (state.liveTickKeyOrder.length >= MAX_LIVE_TICK_KEYS) {
    const oldest = state.liveTickKeyOrder.shift();
    if (oldest !== undefined) state.liveTickKeys.delete(oldest);
  }
  state.liveTickKeys.add(tickKey);
  state.liveTickKeyOrder.push(tickKey);
  state.lastLiveTickKey = tickKey;
  if (!state.candleMap) state.candleMap = new Map();
  state.candleMap.set(String(time), candle);
  scheduleLiveCandleRender(state, candle);
  return true;
}

function cleanPoints(points, interval, valueKey = "value") {
  const seen = new Set();
  return points
    .filter((point) => {
      const value = point?.[valueKey];
      return value !== null && value !== undefined && Number.isFinite(Number(value));
    })
    .map((point) => ({ time: toChartTime(point.time, interval), value: Number(point[valueKey]) }))
    .filter((point) => {
      const key = String(point.time);
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    })
    .sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
}

function cleanCandles(candles, interval) {
  const seen = new Set();
  return candles
    .map((candle) => ({
      time: toChartTime(candle.time, interval),
      open: candle.open,
      high: candle.high,
      low: candle.low,
      close: candle.close,
    }))
    .filter((candle) => {
      const key = String(candle.time);
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    })
    .sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
}

function patternMarkers(analysis, interval, candles) {
  const patterns = Array.isArray(analysis?.patterns?.patterns) ? analysis.patterns.patterns : [];
  if (patterns.length === 0) return [];

  const candleTimes = new Set(candles.map((candle) => String(candle.time)));
  const seen = new Set();
  const markers = [];

  patterns.slice(0, MAX_PATTERN_MARKERS).forEach((pattern) => {
    const direction = PATTERN_SHAPES[pattern?.direction] ? pattern.direction : "neutral";
    const time = toChartTime(String(pattern.time || ""), interval);
    const key = `${String(time)}|${pattern?.name || ""}`;
    if (!candleTimes.has(String(time)) || seen.has(key)) return;
    seen.add(key);
    markers.push({
      time,
      position: PATTERN_POSITIONS[direction],
      shape: PATTERN_SHAPES[direction],
      color: PATTERN_COLORS[direction],
      text: String(pattern.name || "").slice(0, 18),
      size: 1,
    });
  });

  return markers.sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
}

export function createCharts({
  priceElement,
  rsiElement,
  macdElement,
  volumeElement,
  atrElement,
  legendElement = null,
}) {
  if (typeof LightweightCharts === "undefined") {
    throw new Error("Chart library failed to load. Check frontend/vendor/lightweight-charts.standalone.production.js");
  }
  const theme = chartTheme();

  const price = LightweightCharts.createChart(priceElement, chartOptions(theme));
  const candleSeries = price.addCandlestickSeries({
    upColor: theme.up,
    downColor: theme.down,
    borderVisible: false,
    wickUpColor: theme.up,
    wickDownColor: theme.down,
  });
  const maSeries = [
    price.addLineSeries({ color: theme.ma1, lineWidth: 2, title: "MA 1" }),
    price.addLineSeries({ color: theme.ma2, lineWidth: 2, title: "MA 2" }),
    price.addLineSeries({ color: theme.ma3, lineWidth: 2, title: "MA 3" }),
  ];

  const rsi = LightweightCharts.createChart(rsiElement, chartOptions(theme));
  const rsiLine = rsi.addLineSeries({ color: theme.rsi, lineWidth: 2, title: "RSI" });
  const dashed = LightweightCharts.LineStyle.Dashed;
  const rsiLines = [
    rsiLine.createPriceLine({
      price: 70,
      color: theme.rsiHigh,
      lineWidth: 1,
      lineStyle: dashed,
      axisLabelVisible: true,
      title: "70",
    }),
    rsiLine.createPriceLine({
      price: 30,
      color: theme.rsiLow,
      lineWidth: 1,
      lineStyle: dashed,
      axisLabelVisible: true,
      title: "30",
    }),
  ];

  const macd = LightweightCharts.createChart(macdElement, chartOptions(theme));
  const macdHistogram = macd.addHistogramSeries({
    color: theme.macdHistogram,
    priceFormat: { type: "precision", precision: 4, minMove: 0.0001 },
  });
  const macdLine = macd.addLineSeries({ color: theme.macd, lineWidth: 2, title: "MACD" });
  const macdSignal = macd.addLineSeries({
    color: theme.macdSignal,
    lineWidth: 2,
    title: "Signal",
  });

  const volume = LightweightCharts.createChart(volumeElement, chartOptions(theme));
  const volumeHistogram = volume.addHistogramSeries({
    color: theme.volumeFill,
    priceFormat: { type: "price", precision: 0, minMove: 1 },
  });
  const volumeAverage = volume.addLineSeries({
    color: theme.accent,
    lineWidth: 2,
    title: "Volume MA",
  });

  const atr = LightweightCharts.createChart(atrElement, chartOptions(theme));
  const atrLine = atr.addLineSeries({ color: theme.accent, lineWidth: 2, title: "ATR" });

  return {
    price,
    rsi,
    macd,
    volume,
    atr,
    candleSeries,
    maSeries,
    rsiLine,
    rsiLines,
    macdHistogram,
    macdLine,
    macdSignal,
    volumeHistogram,
    volumeAverage,
    atrLine,
    legendElement,
  };
}

export function clearAllCharts(state) {
  resetLiveCandleState(state);
  state.legendMeta = {};
  applyChartLegend(state.legendElement, null, state.legendMeta);
  state.candleSeries.setData([]);
  state.candleSeries.setMarkers([]);
  state.maSeries.forEach((series) => {
    series.applyOptions({ title: "" });
    series.setData([]);
  });
  state.rsiLine.setData([]);
  state.macdHistogram.setData([]);
  state.macdLine.setData([]);
  state.macdSignal.setData([]);
  state.volumeHistogram.setData([]);
  state.volumeAverage.setData([]);
  state.atrLine.setData([]);
}

export function renderAllCharts(state, { market, analysis = {}, interval, visibility }) {
  const maKeys = Object.keys(analysis.moving_averages || {});
  const candles = cleanCandles(market.candles || [], interval);
  const volumePoints = cleanPoints(
    (market.candles || []).map((candle) => ({ time: candle.time, value: candle.volume })),
    interval
  );
  const historicalVolumeByTime = new Map(
    volumePoints.map((point) => [String(point.time), point.value])
  );

  const lastCandle = candles.length ? candles[candles.length - 1] : null;
  state.lastHistoricalCandle = lastCandle
    ? { ...lastCandle, volume: historicalVolumeByTime.get(String(lastCandle.time)) ?? 0 }
    : null;
  state.chartLastTime = state.lastHistoricalCandle?.time ?? null;
  state.candleMap = new Map(candles.map((candle) => [String(candle.time), candle]));
  state.legendMeta = { symbol: market.symbol, interval };
  if (state.liveCandle && state.chartLastTime !== null && state.liveCandle.time < state.chartLastTime) {
    state.liveCandle = null;
  }
  state.candleSeries.setData(candles);
  if (state.liveCandle) {
    state.candleSeries.update(state.liveCandle);
    state.candleMap.set(String(state.liveCandle.time), state.liveCandle);
  }
  applyChartLegend(
    state.legendElement,
    state.liveCandle || state.lastHistoricalCandle || null,
    state.legendMeta
  );
  state.candleSeries.setMarkers(
    visibility.patternMarkers ? patternMarkers(analysis, interval, candles) : []
  );
  state.maSeries.forEach((series, index) => {
    const key = maKeys[index];
    series.applyOptions({ title: key || "" });
    series.setData(
      visibility.ma[index] && key
        ? cleanPoints(analysis.moving_averages[key], interval)
        : []
    );
  });
  state.price.timeScale().fitContent();

  state.rsiLine.setData(
    visibility.rsi ? cleanPoints(analysis.rsi || [], interval) : []
  );
  if (visibility.rsi) state.rsi.timeScale().fitContent();

  const macdData = analysis.macd || {};
  state.macdHistogram.setData(
    visibility.macd ? cleanPoints(macdData.histogram || [], interval) : []
  );
  state.macdLine.setData(visibility.macd ? cleanPoints(macdData.macd || [], interval) : []);
  state.macdSignal.setData(visibility.macd ? cleanPoints(macdData.signal || [], interval) : []);
  if (visibility.macd) state.macd.timeScale().fitContent();

  const displayVolumePoints = volumePoints.slice();
  if (state.liveCandle && Number.isFinite(Number(state.liveCandle.volume))) {
    const livePoint = { time: state.liveCandle.time, value: Number(state.liveCandle.volume) };
    const existingIndex = displayVolumePoints.findIndex(
      (point) => point.time === livePoint.time
    );
    if (existingIndex >= 0) displayVolumePoints[existingIndex] = livePoint;
    else displayVolumePoints.push(livePoint);
    displayVolumePoints.sort((a, b) => (a.time < b.time ? -1 : a.time > b.time ? 1 : 0));
  }
  state.volumeVisible = visibility.volume !== false;
  state.volumeHistogram.setData(state.volumeVisible ? displayVolumePoints : []);
  state.volumeAverage.setData(
    state.volumeVisible ? cleanPoints(analysis.volume_ma || [], interval) : []
  );
  if (state.volumeVisible) state.volume.timeScale().fitContent();

  state.atrLine.setData(visibility.atr ? cleanPoints(analysis.atr || [], interval) : []);
  if (visibility.atr) state.atr.timeScale().fitContent();
}

export function applyChartsTheme(state) {
  const theme = chartTheme();
  [state.price, state.rsi, state.macd, state.volume, state.atr].forEach((chart) => {
    chart.applyOptions({
      layout: {
        background: { type: LightweightCharts.ColorType.Solid, color: theme.background },
        textColor: theme.text,
      },
      grid: { vertLines: { color: theme.grid }, horzLines: { color: theme.grid } },
      rightPriceScale: { borderColor: theme.border },
      timeScale: { borderColor: theme.border },
    });
  });
  state.candleSeries.applyOptions({ upColor: theme.up, downColor: theme.down, wickUpColor: theme.up, wickDownColor: theme.down });
  state.maSeries[0].applyOptions({ color: theme.ma1 });
  state.maSeries[1].applyOptions({ color: theme.ma2 });
  state.maSeries[2].applyOptions({ color: theme.ma3 });
  state.rsiLine.applyOptions({ color: theme.rsi });
  state.rsiLines[0].applyOptions({ color: theme.rsiHigh });
  state.rsiLines[1].applyOptions({ color: theme.rsiLow });
  state.macdHistogram.applyOptions({ color: theme.macdHistogram });
  state.macdLine.applyOptions({ color: theme.macd });
  state.macdSignal.applyOptions({ color: theme.macdSignal });
  state.volumeHistogram.applyOptions({ color: theme.volumeFill });
  state.volumeAverage.applyOptions({ color: theme.accent });
  state.atrLine.applyOptions({ color: theme.accent });
}

export function resizeCharts(state) {
  [state.price, state.rsi, state.macd, state.volume, state.atr].forEach((chart) => chart.resize());
}
