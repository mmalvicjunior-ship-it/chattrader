import assert from "node:assert/strict";
import test from "node:test";

global.window = { CHART_APP_API_BASE_URL: "http://test.local" };
const api = await import("../src/services/api.js");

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
