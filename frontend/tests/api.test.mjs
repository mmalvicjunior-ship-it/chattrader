import assert from "node:assert/strict";
import test from "node:test";

global.window = { CHART_APP_API_BASE_URL: "http://test.local" };
const api = await import("../src/services/api.js");

function marketResponse(overrides = {}) {
  return {
    symbol: "R50",
    interval: "1m",
    range: "1d",
    source: "live",
    provider: "Deriv public market data",
    provider_status: "ok",
    candles: [{
      time: "2026-01-01T00:00:00+00:00",
      open: 100,
      high: 102,
      low: 99,
      close: 101,
      volume: 0,
    }],
    ...overrides,
  };
}

test("bot status requests time out with a clear message", async () => {
  const originalFetch = global.fetch;
  global.fetch = (url, init) =>
    new Promise((_resolve, reject) => {
      init.signal.addEventListener("abort", () => {
        const error = new Error("aborted");
        error.name = "AbortError";
        reject(error);
      });
    });

  try {
    await assert.rejects(
      api.getBotStatus({ timeoutMs: 15 }),
      /did not respond within 15 ms/
    );
  } finally {
    global.fetch = originalFetch;
  }
});

test("market data accepts validated historical candles for the selected provider", async () => {
  const originalFetch = global.fetch;
  const body = marketResponse();
  global.fetch = async (url) => {
    assert.equal(
      url,
      "http://test.local/api/market/data?symbol=R50&interval=1m&range=1d&provider=deriv"
    );
    return { ok: true, status: 200, text: async () => JSON.stringify(body) };
  };

  try {
    assert.deepEqual(
      await api.getMarketData({
        symbol: "R50",
        interval: "1m",
        range: "1d",
        provider: "deriv",
      }),
      body
    );
  } finally {
    global.fetch = originalFetch;
  }
});

test("market data rejects empty, mismatched and malformed historical responses", async () => {
  const originalFetch = global.fetch;
  const responses = [
    marketResponse({ candles: [] }),
    marketResponse({ symbol: "BTCUSD" }),
    marketResponse({ candles: [{ ...marketResponse().candles[0], high: 98 }] }),
  ];

  try {
    for (const body of responses) {
      global.fetch = async () => ({
        ok: true,
        status: 200,
        text: async () => JSON.stringify(body),
      });
      await assert.rejects(
        api.getMarketData({ symbol: "R50", interval: "1m", provider: "deriv" }),
        /Deriv historical data for R50/
      );
    }
  } finally {
    global.fetch = originalFetch;
  }
});

test("demo market data remains labelled and Kraken cannot return another provider", async () => {
  const originalFetch = global.fetch;
  global.fetch = async () => ({
    ok: true,
    status: 200,
    text: async () => JSON.stringify(marketResponse({
      source: "demo",
      provider: "Demo data",
      provider_status: "fallback",
    })),
  });

  try {
    const demo = await api.getMarketData({
      symbol: "R50",
      interval: "1m",
      provider: "deriv",
    });
    assert.equal(demo.source, "demo");
    await assert.rejects(
      api.getMarketData({
        symbol: "R50",
        interval: "1m",
        provider: "kraken",
      }),
      /selected Kraken market/
    );
  } finally {
    global.fetch = originalFetch;
  }
});

test("market data reports an unreachable backend without masking the cause", async () => {
  const originalFetch = global.fetch;
  global.fetch = async () => {
    throw new TypeError("Failed to fetch");
  };

  try {
    await assert.rejects(
      api.getMarketData({ symbol: "R50", interval: "1m", provider: "deriv" }),
      /Cannot reach backend at http:\/\/test\.local: Failed to fetch/
    );
  } finally {
    global.fetch = originalFetch;
  }
});

test("bot status requests can be cancelled by the caller", async () => {
  const originalFetch = global.fetch;
  global.fetch = (url, init) =>
    new Promise((_resolve, reject) => {
      init.signal.addEventListener("abort", () => {
        const error = new Error("aborted");
        error.name = "AbortError";
        reject(error);
      });
    });

  const controller = new AbortController();
  setTimeout(() => controller.abort(), 5);
  try {
    await assert.rejects(
      api.getBotStatus({ signal: controller.signal, timeoutMs: 200 }),
      /request was cancelled/i
    );
  } finally {
    global.fetch = originalFetch;
  }
});

test("API errors surface backend detail text", async () => {
  const originalFetch = global.fetch;
  global.fetch = async () => ({
    ok: false,
    status: 400,
    text: async () => JSON.stringify({ detail: "bad settings" }),
  });

  try {
    await assert.rejects(api.getBotStatus(), /bad settings/);
  } finally {
    global.fetch = originalFetch;
  }
});

test("auth requests include cookies and CSRF on writes without exposing session tokens", async () => {
  const originalFetch = global.fetch;
  const originalDocument = global.document;
  global.document = { cookie: "chattrader_csrf=csrf-test" };
  const calls = [];
  global.fetch = async (url, init) => {
    calls.push({ url, init });
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ user: { id: 1, email: "alice@example.com" } }),
    };
  };

  try {
    await api.getCurrentUser();
    await api.registerAccount({ email: "alice@example.com", password: "passphrase" });
    await api.loginAccount({ email: "alice@example.com", password: "passphrase" });
    await api.logoutAccount();

    assert.deepEqual(
      calls.map(({ url, init }) => [url, init.method || "GET"]),
      [
        ["http://test.local/api/auth/me", "GET"],
        ["http://test.local/api/auth/register", "POST"],
        ["http://test.local/api/auth/login", "POST"],
        ["http://test.local/api/auth/logout", "POST"],
      ]
    );
    for (const { init } of calls) {
      assert.equal(init.credentials, "include");
      assert.equal(init.headers.Authorization, undefined);
      assert.equal(init.headers["X-Session-Token"], undefined);
    }
    assert.equal(calls[0].init.headers["X-CSRF-Token"], undefined);
    assert.equal(calls[1].init.headers["X-CSRF-Token"], "csrf-test");
    assert.equal(calls[2].init.headers["X-CSRF-Token"], "csrf-test");
    assert.equal(calls[3].init.headers["X-CSRF-Token"], "csrf-test");
    assert.equal(JSON.parse(calls[1].init.body).email, "alice@example.com");
  } finally {
    global.fetch = originalFetch;
    if (originalDocument === undefined) delete global.document;
    else global.document = originalDocument;
  }
});

test("cross-origin sessions use the API CSRF token for onboarding writes", async () => {
  const originalFetch = global.fetch;
  const originalDocument = global.document;
  delete global.document;
  const calls = [];
  global.fetch = async (url, init) => {
    calls.push({ url, init });
    if (url.endsWith("/api/auth/logout")) {
      return { ok: true, status: 200, text: async () => JSON.stringify({ status: "signed_out" }) };
    }
    if (url.endsWith("/api/auth/login")) {
      return { ok: true, status: 200, text: async () => JSON.stringify({ user: { id: 1, email: "alice@example.com" }, csrf_token: "login-csrf" }) };
    }
    if (url.endsWith("/api/auth/me")) {
      return { ok: true, status: 200, text: async () => JSON.stringify({ user: { id: 1, email: "alice@example.com" }, csrf_token: "me-csrf" }) };
    }
    return { ok: true, status: 200, text: async () => JSON.stringify({ connected: true }) };
  };

  const lastCallTo = (path) => [...calls].reverse().find(({ url }) => url.endsWith(path));

  try {
    // Clear any remembered token left by earlier tests, then simulate a
    // cross-origin browser whose document.cookie cannot see the API cookie.
    await api.logoutAccount();
    calls.length = 0;

    await api.loginAccount({ email: "alice@example.com", password: "passphrase" });
    await api.connectOnboardingPlatform("deriv");
    let connect = lastCallTo("/api/onboarding/connect");
    assert.equal(connect.init.credentials, "include");
    assert.equal(connect.init.method, "POST");
    assert.equal(connect.init.headers["X-CSRF-Token"], "login-csrf");
    assert.equal(JSON.parse(connect.init.body).provider_id, "deriv");

    await api.logoutAccount();
    await api.getCurrentUser();
    assert.equal(lastCallTo("/api/auth/me").init.headers["X-CSRF-Token"], undefined);
    await api.connectOnboardingPlatform("kraken");
    connect = lastCallTo("/api/onboarding/connect");
    assert.equal(connect.init.headers["X-CSRF-Token"], "me-csrf");
    assert.equal(JSON.parse(connect.init.body).provider_id, "kraken");

    await api.logoutAccount();
    await api.skipOnboarding();
    assert.equal(lastCallTo("/api/onboarding/skip").init.headers["X-CSRF-Token"], undefined);
  } finally {
    global.fetch = originalFetch;
    if (originalDocument === undefined) delete global.document;
    else global.document = originalDocument;
  }
});

test("startBot surfaces provider validation detail for the bot feedback area", async () => {
  const originalFetch = global.fetch;
  global.fetch = async (url, init) => {
    assert.equal(url, "http://test.local/api/bot/start");
    assert.equal(init.method, "POST");
    return {
      ok: false,
      status: 400,
      text: async () =>
        JSON.stringify({
          detail:
            "Kraken (kraken) does not support symbol AAPL. Choose a symbol from this provider's curated market list.",
        }),
    };
  };

  try {
    await assert.rejects(
      api.startBot({ symbol: "AAPL", provider: "kraken" }),
      /Kraken.*AAPL.*curated market list/
    );
  } finally {
    global.fetch = originalFetch;
  }
});

test("API errors make object and array details readable", async () => {
  const originalFetch = global.fetch;
  global.fetch = async () => ({
    ok: false,
    status: 422,
    text: async () =>
      JSON.stringify({
        detail: [
          { loc: ["body", "symbol"], msg: "invalid symbol" },
          "try another ticker",
        ],
      }),
  });

  try {
    await assert.rejects(
      api.getBotStatus(),
      /loc: body; symbol; msg: invalid symbol; try another ticker/
    );
  } finally {
    global.fetch = originalFetch;
  }
});

test("API client preserves caller headers while keeping JSON body headers", async () => {
  const originalFetch = global.fetch;
  let capturedInit = null;
  global.fetch = async (_url, init) => {
    capturedInit = init;
    return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) };
  };

  try {
    await api.getBotStatus({
      headers: { Accept: "application/json", "X-Test-Client": "chat-ui" },
    });
    assert.equal(capturedInit.headers["X-Test-Client"], "chat-ui");
    assert.equal(capturedInit.headers.Accept, "application/json");

    await api.sendChatMessage(
      { message: "hello" },
      { headers: { "X-Test-Client": "chat-ui" } }
    );
    assert.equal(capturedInit.headers["Content-Type"], "application/json");
    assert.equal(capturedInit.headers["X-Test-Client"], "chat-ui");
  } finally {
    global.fetch = originalFetch;
  }
});

test("paper trade requests forward their idempotency key", async () => {
  const originalFetch = global.fetch;
  let capturedBody = null;
  global.fetch = async (_url, init) => {
    capturedBody = JSON.parse(init.body);
    return { ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) };
  };

  try {
    await api.placePaperTrade({
      symbol: "R50",
      side: "buy",
      quantity: 1,
      price: 100,
      idempotency_key: "retry-safe-key",
    });
  } finally {
    global.fetch = originalFetch;
  }

  assert.equal(capturedBody.idempotency_key, "retry-safe-key");
});

test("multi-market chat questions use the longer market-data timeout", async () => {
  const originalFetch = global.fetch;
  const originalSetTimeout = global.setTimeout;
  const delays = [];
  global.fetch = async () => ({ ok: true, status: 200, text: async () => JSON.stringify({ ok: true }) });
  global.setTimeout = (_fn, ms) => {
    delays.push(ms);
    return 1;
  };

  try {
    await api.sendChatMessage({ message: "hello", markets: [{ provider_id: "deriv", symbol: "R50" }] });
    await api.sendChatMessage({ message: "hello" });
  } finally {
    global.fetch = originalFetch;
    global.setTimeout = originalSetTimeout;
  }

  assert.ok(delays.includes(60000));
  assert.ok(delays.includes(api.API_TIMEOUT_MS));
});

test("demo simulation endpoints allow cold starts but honour an explicit timeout", async () => {
  const originalFetch = global.fetch;
  const originalSetTimeout = global.setTimeout;
  const delays = [];
  global.fetch = async () => ({ ok: true, status: 200, text: async () => JSON.stringify({ status: "Stopped" }) });
  global.setTimeout = (_fn, ms) => {
    delays.push(ms);
    return 1;
  };

  try {
    await api.getDemoStatus();
    await api.startDemo();
    await api.pauseDemo();
    await api.resumeDemo();
    await api.resetDemo();
    await api.getDemoStatus({ timeoutMs: 1234 });
  } finally {
    global.fetch = originalFetch;
    global.setTimeout = originalSetTimeout;
  }

  assert.equal(delays.length, 6);
  assert.deepEqual(
    delays.slice(0, 5),
    Array(5).fill(api.DEMO_SIMULATION_TIMEOUT_MS)
  );
  assert.equal(delays[5], 1234);
  assert.ok(api.DEMO_SIMULATION_TIMEOUT_MS > api.API_TIMEOUT_MS);
});

test("Deriv integration helpers call the read-only status and test endpoints", async () => {
  const originalFetch = global.fetch;
  const calls = [];
  global.fetch = async (url, init) => {
    calls.push({ url, method: init.method || "GET" });
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ provider: "Deriv public market data", status: "not_tested" }),
    };
  };

  try {
    const status = await api.getDerivIntegrationStatus();
    const tested = await api.testDerivIntegration();
    assert.equal(status.status, "not_tested");
    assert.equal(tested.provider, "Deriv public market data");
    assert.deepEqual(calls, [
      { url: "http://test.local/api/integrations/deriv", method: "GET" },
      { url: "http://test.local/api/integrations/deriv/test", method: "POST" },
    ]);
  } finally {
    global.fetch = originalFetch;
  }
});

test("provider directory helpers call the generic read-only endpoints", async () => {
  const originalFetch = global.fetch;
  const calls = [];
  global.fetch = async (url, init) => {
    calls.push({ url, method: init.method || "GET" });
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ providers: [], statuses: [], status: "not_tested" }),
    };
  };

  try {
    const directory = await api.getProviderDirectory();
    const status = await api.getProviderStatus("metatrader-5");
    const tested = await api.testProvider("metatrader-5");
    assert.deepEqual(directory.providers, []);
    assert.equal(status.status, "not_tested");
    assert.equal(tested.status, "not_tested");
    assert.deepEqual(calls, [
      { url: "http://test.local/api/providers", method: "GET" },
      { url: "http://test.local/api/providers/metatrader-5", method: "GET" },
      { url: "http://test.local/api/providers/metatrader-5/test", method: "POST" },
    ]);
  } finally {
    global.fetch = originalFetch;
  }
});

test("demo simulation helpers stay isolated on their own lifecycle endpoints", async () => {
  const originalFetch = global.fetch;
  const calls = [];
  global.fetch = async (url, init) => {
    calls.push({ url, method: init.method || "GET" });
    return {
      ok: true,
      status: 200,
      text: async () =>
        JSON.stringify({
          status: "Stopped",
          simulation_label: "SIMULATED — NOT REAL MARKET DATA OR REAL PROFITS",
          cash: 10000,
        }),
    };
  };

  try {
    const status = await api.getDemoStatus();
    await api.startDemo();
    await api.pauseDemo();
    await api.resumeDemo();
    await api.resetDemo();
    assert.equal(status.status, "Stopped");
    assert.match(status.simulation_label, /NOT REAL MARKET DATA/);
    assert.deepEqual(calls, [
      { url: "http://test.local/api/demo/status", method: "GET" },
      { url: "http://test.local/api/demo/start", method: "POST" },
      { url: "http://test.local/api/demo/pause", method: "POST" },
      { url: "http://test.local/api/demo/resume", method: "POST" },
      { url: "http://test.local/api/demo/reset", method: "POST" },
    ]);
  } finally {
    global.fetch = originalFetch;
  }
});
