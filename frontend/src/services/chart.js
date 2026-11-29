// Chart rendering with the free TradingView Lightweight Charts library (v4.2.3,
// vendored in frontend/vendor). All indicator maths stays in the Python backend.
// Chart instances are created once; toggles only clear or populate their series.

const INTRADAY_INTERVALS = new Set(["1m", "5m", "15m", "30m", "1h", "4h"]);
const MAX_PATTERN_MARKERS = 12;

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
        text: "#182031",
        grid: "#e7ecf4",
        border: "#d6deeb",
        accent: "#2165c4",
        volumeFill: "rgba(33, 101, 196, 0.35)",
        up: "#1c8c53",
        down: "#c53c3c",
        ma1: "#b26a00",
        ma2: "#2165c4",
        ma3: "#7a4fb3",
        rsi: "#b26a00",
        rsiHigh: "#c04b2c",
        rsiLow: "#2165c4",
        macdHistogram: "#2165c4",
        macd: "#b26a00",
        macdSignal: "#7a4fb3",
      }
    : {
        background: "#182031",
        text: "#e8edf7",
        grid: "#2b3952",
        border: "#2b3952",
        accent: "#4f9cf9",
        volumeFill: "rgba(79, 156, 249, 0.45)",
        up: "#3fbf7f",
        down: "#f27171",
        ma1: "#f7b955",
        ma2: "#4f9cf9",
        ma3: "#b47cf7",
        rsi: "#f7b955",
        rsiHigh: "#c9773c",
        rsiLow: "#4f9cf9",
        macdHistogram: "#4f9cf9",
        macd: "#f7b955",
        macdSignal: "#b47cf7",
      };
}

function chartOptions(theme) {
  return {
    autoSize: true,
    layout: {
      background: { type: LightweightCharts.ColorType.Solid, color: theme.background },
      textColor: theme.text,
      fontFamily: "Segoe UI, system-ui, sans-serif",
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
  };
}

export function clearAllCharts(state) {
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

export function renderAllCharts(state, { market, analysis, interval, visibility }) {
  const maKeys = Object.keys(analysis.moving_averages || {});
  const candles = cleanCandles(market.candles || [], interval);

  state.candleSeries.setData(candles);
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

  const volumePoints = cleanPoints(
    (market.candles || []).map((candle) => ({ time: candle.time, value: candle.volume })),
    interval
  );
  state.volumeHistogram.setData(visibility.volume ? volumePoints : []);
  state.volumeAverage.setData(
    visibility.volume ? cleanPoints(analysis.volume_ma || [], interval) : []
  );
  if (visibility.volume) state.volume.timeScale().fitContent();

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
