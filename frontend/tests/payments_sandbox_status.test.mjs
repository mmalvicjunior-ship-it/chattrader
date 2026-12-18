import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const api = await readFile(new URL("../src/services/api.js", import.meta.url), "utf8");
const connections = await readFile(
  new URL("../src/pages/connections.js", import.meta.url),
  "utf8"
);
const html = await readFile(new URL("../index.html", import.meta.url), "utf8");

test("payment clients expose initiate and authenticated status-check routes", () => {
  for (const token of ["initiatePaymentTransaction", "checkPaymentTransactionStatus"]) {
    assert.ok(api.includes(token), `${token} is missing from api.js`);
    assert.ok(connections.includes(token), `${token} is missing from connections.js`);
  }
  for (const token of ["/initiate", "/check-status"]) {
    assert.ok(api.includes(token), `${token} is missing from api.js`);
  }
  assert.match(
    api,
    /export function initiatePaymentTransaction[\s\S]*?method: "POST"/
  );
  assert.match(
    api,
    /export function checkPaymentTransactionStatus[\s\S]*?method: "POST"/
  );
});

test("checkout reports sandbox initiation and hosted-checkout status honestly", () => {
  for (const token of [
    "PAYMENT_INITIATION_LABELS",
    "Provider not contacted",
    "Open sandbox hosted checkout",
    "no provider was contacted and no real payment was taken",
    "Continue only in the provider's hosted page",
    "checkout_url",
  ]) {
    assert.ok(connections.includes(token), `${token} is missing from connections.js`);
  }
  assert.match(connections, /\^https:\\\/\\\//, "hosted checkout URL must be https only");
});

test("history renders pending, success, failure, decline, cancel and provider states", () => {
  for (const token of [
    'pending: "Pending"',
    'successful: "Successful"',
    'failed: "Failed"',
    'cancelled: "Cancelled"',
    "Failed / declined",
    "not_initiated: \"Not started\"",
    'initiated: "Checkout started"',
    'checked: "Status checked"',
    'failed: "Provider unavailable"',
    "Provider: ${providerStatus}",
    'paymentActionButton("Check status"',
    "status refreshed from the sandbox provider",
  ]) {
    assert.ok(connections.includes(token), `${token} is missing from status rendering`);
  }
});

test("sandbox status flow adds no credentials, forms, navigation or browser storage", () => {
  const panelStart = html.indexOf('class="panel payments-panel"');
  const panelEnd = html.indexOf('<article class="panel platform-controls"', panelStart);
  assert.ok(panelStart > 0 && panelEnd > panelStart, "payments panel markup not found");
  const panel = html.slice(panelStart, panelEnd);
  assert.ok(!/<form/i.test(panel), "payments panel must not use a form");
  assert.ok(
    !/type="password"|autocomplete="cc-|name="[^"]*(card_number|cvv|pin|otp|password)|id="[^"]*(card-number|cvv|pin|otp|password)/i.test(panel),
    "payments panel must never collect credentials"
  );
  assert.ok(
    !/localStorage|sessionStorage/.test(connections + api),
    "payment flow must not touch browser storage"
  );
  assert.ok(
    !/payment-method[^>]*>\s*<[^>]*card_number/i.test(panel),
    "no card field may be added to the method options"
  );
});
