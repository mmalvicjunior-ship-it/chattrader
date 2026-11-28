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
