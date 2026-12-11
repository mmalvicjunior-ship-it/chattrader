import assert from "node:assert/strict";
import test from "node:test";

let clock = 0;
let nextTimerId = 1;
const timers = new Map();

global.window = {
  setTimeout(callback, delay) {
    const id = nextTimerId++;
    timers.set(id, { callback, at: clock + Number(delay || 0), type: "timeout" });
    return id;
  },
  setInterval(callback, delay) {
    const id = nextTimerId++;
    timers.set(id, { callback, at: clock + Number(delay || 0), type: "interval" });
    return id;
  },
  clearTimeout(id) {
    timers.delete(id);
  },
  clearInterval(id) {
    timers.delete(id);
  },
};

function resetClock() {
  clock = 0;
  timers.clear();
}

function advance(ms) {
  const target = clock + ms;
  while (true) {
    const due = [...timers.entries()]
      .filter(([, timer]) => timer.type === "timeout" && timer.at <= target)
      .sort((left, right) => left[1].at - right[1].at)[0];
    if (!due) break;
    const [id, timer] = due;
    timers.delete(id);
    clock = Math.max(clock, timer.at);
    timer.callback();
  }
  clock = target;
}

function fireIntervals() {
  for (const timer of [...timers.values()]) {
    if (timer.type === "interval") timer.callback();
  }
}

class FakeSocket {
  static instances = [];

  constructor(url) {
    this.url = url;
    this.readyState = 0;
    this.closed = false;
    this.onopen = null;
    this.onmessage = null;
    this.onerror = null;
    this.onclose = null;
    FakeSocket.instances.push(this);
  }

  open() {
    this.readyState = 1;
    this.onopen?.();
  }

  message(payload) {
    this.onmessage?.({ data: JSON.stringify(payload) });
  }

  fail() {
    this.readyState = 3;
    this.onclose?.();
  }

  close() {
    this.closed = true;
    this.fail();
  }
}

const { createLiveTickClient, liveSocketUrl } = await import("../src/services/live.js");

function makeClient(options = {}) {
  const ticks = [];
  const statuses = [];
  const client = createLiveTickClient({
    onTick: (tick) => ticks.push(tick),
    onStatus: (status) => statuses.push(status),
    webSocketFactory: (url) => new FakeSocket(url),
    now: () => clock,
    ...options,
  });
  return { client, ticks, statuses };
}

const target = {
  symbol: "R50",
  providerSymbol: "R_50",
  interval: "1m",
  provider: "Deriv public market data",
  baseUrl: "http://127.0.0.1:8000",
};

test("live socket URL carries symbol and interval and upgrades the protocol", () => {
  assert.equal(
    liveSocketUrl("http://127.0.0.1:8000", { symbol: "R50", interval: "5m" }),
    "ws://127.0.0.1:8000/api/live/ticks?symbol=R50&interval=5m"
  );
  assert.equal(
    liveSocketUrl("https://example.test/api/", { symbol: "BTCUSD", interval: "1h" }),
    "wss://example.test/api/api/live/ticks?symbol=BTCUSD&interval=1h"
  );
});

test("live socket URL adds provider only for explicit non-default providers", () => {
  assert.equal(
    liveSocketUrl("http://127.0.0.1:8000", {
      symbol: "BTCUSD",
      interval: "1m",
      providerId: "deriv",
    }),
    "ws://127.0.0.1:8000/api/live/ticks?symbol=BTCUSD&interval=1m"
  );
  assert.equal(
    liveSocketUrl("http://127.0.0.1:8000", {
      symbol: "BTCUSD",
      interval: "1m",
      providerId: "kraken",
    }),
    "ws://127.0.0.1:8000/api/live/ticks?symbol=BTCUSD&interval=1m&provider=kraken"
  );
});

test("live client validates ticks, suppresses duplicates and reports live state", () => {
  resetClock();
  FakeSocket.instances = [];
  const { client, ticks, statuses } = makeClient();

  client.start(target);
  const socket = FakeSocket.instances[0];
  assert.match(socket.url, /symbol=R50/);
  assert.match(socket.url, /interval=1m/);
  socket.open();
  socket.message({ type: "status", status: "connecting", message: "Connecting" });
  socket.message({ type: "tick", epoch: 100, quote: 10, received_at: "now" });
  socket.message({ type: "tick", epoch: 100, quote: 10, received_at: "now" });
  socket.message({ type: "tick", epoch: 100, quote: 0, received_at: "now" });

  assert.equal(ticks.length, 1);
  assert.equal(ticks[0].quote, 10);
  assert.ok(statuses.some((status) => status.status === "live"));
  assert.equal(client.status, "live");
  assert.equal(client.connected, true);
  client.stop();
});

test("restarting an active identical market does not open a duplicate stream", () => {
  resetClock();
  FakeSocket.instances = [];
  const { client } = makeClient();

  client.start(target);
  const first = FakeSocket.instances[0];
  first.open();
  client.start({ ...target });

  assert.equal(FakeSocket.instances.length, 1);
  assert.equal(first.closed, false);
  client.stop();
});

test("live client preserves distinct same-time trades and rejects replayed or older ticks", () => {
  resetClock();
  FakeSocket.instances = [];
  const { client, ticks } = makeClient();

  client.start(target);
  const socket = FakeSocket.instances[0];
  socket.open();
  socket.message({ type: "tick", epoch: 100, quote: 10, trade_id: "trade-a", volume: 0.2 });
  socket.message({ type: "tick", epoch: 100, quote: 10, trade_id: "trade-b", volume: 0.3 });
  socket.message({ type: "tick", epoch: 101, quote: 11, trade_id: "trade-a", volume: 0.2 });
  socket.message({ type: "tick", epoch: 99, quote: 9, trade_id: "trade-c", volume: 0.5 });

  assert.deepEqual(ticks.map((tick) => tick.trade_id), ["trade-a", "trade-b"]);
  client.stop();
});

test("live client marks stale data when no valid tick arrives", () => {
  resetClock();
  FakeSocket.instances = [];
  clock = 1000;
  const { client, statuses } = makeClient();

  client.start(target);
  const socket = FakeSocket.instances[0];
  socket.open();
  socket.message({ type: "tick", epoch: 100, quote: 10, received_at: "now" });
  assert.equal(client.status, "live");

  clock = 31001;
  fireIntervals();
  assert.ok(statuses.some((status) => status.status === "stale"));
  assert.equal(client.status, "stale");
  client.stop();
});

test("live client reconnects on close, switches targets and cleans up on stop", () => {
  resetClock();
  FakeSocket.instances = [];
  const { client, statuses } = makeClient();

  client.start(target);
  const first = FakeSocket.instances[0];
  first.open();
  first.fail();
  assert.ok(statuses.some((status) => status.status === "reconnecting"));

  advance(1000);
  assert.equal(FakeSocket.instances.length, 2);
  const second = FakeSocket.instances[1];
  second.open();

  client.start({ ...target, symbol: "BTCUSD", providerSymbol: "cryBTCUSD", interval: "5m" });
  assert.equal(second.closed, true);
  const third = FakeSocket.instances[2];
  assert.match(third.url, /symbol=BTCUSD/);
  assert.match(third.url, /interval=5m/);

  client.stop();
  assert.equal(third.closed, true);
  const countAfterStop = FakeSocket.instances.length;
  advance(20000);
  assert.equal(FakeSocket.instances.length, countAfterStop);
  assert.equal(statuses.at(-1).status, "disconnected");
});

test("live client keeps retrying after repeated temporary disconnects", () => {
  resetClock();
  FakeSocket.instances = [];
  const { client, statuses } = makeClient();

  client.start(target);
  for (let attempt = 0; attempt < 7; attempt += 1) {
    FakeSocket.instances.at(-1).fail();
    advance(8000);
  }

  assert.equal(FakeSocket.instances.length, 8);
  assert.ok(statuses.some((status) => status.status === "reconnecting"));
  assert.ok(!statuses.some((status) => status.status === "unavailable"));

  const recoveredSocket = FakeSocket.instances.at(-1);
  recoveredSocket.open();
  recoveredSocket.message({ type: "status", status: "live" });
  assert.equal(client.status, "live");
  client.stop();
});

test("live client carries Kraken provider attribution on statuses and ticks", () => {
  resetClock();
  FakeSocket.instances = [];
  const { client, ticks, statuses } = makeClient();
  const krakenTarget = {
    symbol: "BTCUSD",
    providerSymbol: "BTC/USD",
    interval: "1m",
    provider: "Kraken public market data",
    providerId: "kraken",
    baseUrl: "http://127.0.0.1:8000",
  };

  client.start(krakenTarget);
  const socket = FakeSocket.instances[0];
  assert.match(socket.url, /provider=kraken/);
  socket.open();
  socket.message({
    type: "status",
    status: "live",
    provider: "Kraken public market data",
    symbol: "BTCUSD",
    provider_symbol: "BTC/USD",
    interval: "1m",
  });
  socket.message({
    type: "tick",
    epoch: 100,
    quote: 10,
    provider: "Kraken public market data",
    trade_id: 7,
    received_at: "now",
  });

  assert.equal(ticks.length, 1);
  assert.equal(ticks[0].provider, "Kraken public market data");
  assert.equal(ticks[0].trade_id, 7);
  assert.ok(statuses.some((status) => status.provider === "Kraken public market data"));
  client.stop();
});

test("provider-only target changes create a fresh socket", () => {
  resetClock();
  FakeSocket.instances = [];
  const { client } = makeClient();
  const base = {
    symbol: "BTCUSD",
    providerSymbol: "BTC/USD",
    interval: "1m",
    baseUrl: "http://127.0.0.1:8000",
  };

  client.start({ ...base, provider: "Deriv public market data", providerId: "deriv" });
  const first = FakeSocket.instances[0];
  first.open();
  assert.ok(!first.url.includes("provider="));

  client.start({ ...base, provider: "Kraken public market data", providerId: "kraken" });
  assert.equal(first.closed, true);
  const second = FakeSocket.instances[1];
  assert.match(second.url, /provider=kraken/);
  second.open();

  client.stop();
  assert.equal(second.closed, true);
});

test("connect timeout closes a socket that never opens", () => {
  resetClock();
  FakeSocket.instances = [];
  const { client, statuses } = makeClient();

  client.start(target);
  const socket = FakeSocket.instances[0];
  advance(8000);
  assert.equal(socket.closed, true);
  assert.ok(statuses.some((status) => status.status === "reconnecting"));
  client.stop();
});
