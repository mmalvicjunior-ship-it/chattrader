import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const html = await readFile(new URL("../index.html", import.meta.url), "utf8");
const api = await readFile(new URL("../src/services/api.js", import.meta.url), "utf8");
const profileModule = await readFile(
  new URL("../src/pages/payment_profile.js", import.meta.url),
  "utf8"
);
const main = await readFile(new URL("../src/main.js", import.meta.url), "utf8");
const dashboard = await readFile(
  new URL("../src/pages/dashboard.js", import.meta.url),
  "utf8"
);
const css = await readFile(new URL("../src/styles/main.css", import.meta.url), "utf8");

test("Settings exposes separate customer and owner payment profile cards", () => {
  for (const id of [
    "customer-payment-profile-card",
    "customer-profile-email",
    "customer-profile-id",
    "customer-profile-history-count",
    "customer-profile-options",
    "customer-profile-feedback",
    "customer-profile-refresh",
    "owner-payment-profile-card",
    "merchant-profile-access",
    "merchant-ecocash-number",
    "merchant-ecocash-phone",
    "merchant-ecocash-save",
    "merchant-ecocash-remove",
    "merchant-profile-refresh",
    "merchant-ecocash-state",
    "merchant-visa-state",
    "merchant-mastercard-state",
    "merchant-profile-feedback",
  ]) {
    assert.ok(html.includes(`id="${id}"`), `${id} is missing from index.html`);
  }
  for (const text of [
    "Customer payment profile",
    "Payment &amp; Merchant Profile",
    "Owner access only",
    "No EcoCash number saved",
    "Visa",
    "Mastercard",
    "masked",
  ]) {
    assert.ok(html.includes(text), `${text} is missing from settings markup`);
  }
  assert.ok(css.includes(".payment-profile-card"));
  assert.ok(css.includes(".profile-summary"));
  assert.ok(css.includes(".merchant-status-list"));
});

test("owner card is hidden until the backend authorises this exact account", () => {
  assert.match(html, /id="owner-payment-profile-card"[^>]*hidden/);
  assert.match(profileModule, /error\?\.status === 401 \|\| error\?\.status === 403/);
  assert.match(profileModule, /showOwnerCard\(true\)/);
  assert.match(profileModule, /clearOwnerCard\(\)/);
  assert.match(profileModule, /resetPaymentProfiles/);
  assert.match(main, /resetPaymentProfiles\(\)/);
  assert.match(main, /initPaymentProfiles\(\)/);
  assert.match(
    dashboard,
    /target === "settings"[\s\S]{0,240}?refreshPaymentProfiles\(\)/
  );
});

test("profile clients use the server-authorised endpoints", () => {
  for (const token of [
    '"/api/payment-profiles/me"',
    '"/api/payment-profiles/owner"',
    "getCustomerPaymentProfile",
    "getOwnerPaymentProfile",
    "saveOwnerPaymentProfile",
  ]) {
    assert.ok(api.includes(token), `${token} is missing from api.js`);
  }
  assert.match(
    api,
    /export function saveOwnerPaymentProfile[\s\S]*?method: "POST"[\s\S]*?body: payload/
  );
});

test("profile UI never collects a credential or stores data in the browser", () => {
  const settingsStart = html.indexOf('id="view-settings"');
  const settings = html.slice(settingsStart, html.indexOf("</section>", settingsStart));
  assert.ok(!/type="password"|autocomplete="cc-|name="[^"]*(pin|otp|password|cvv|card_number)/i.test(settings));
  assert.ok(!/localStorage|sessionStorage/.test(profileModule + api));
  assert.match(profileModule, /ecocash_phone_number/);
  assert.match(profileModule, /ecocash_number_masked/);
  assert.ok(!/password|pin|otp|card_number|cvv/i.test(profileModule.replace(/No PIN, OTP, password, card detail/g, "")));
});

test("status labels separate configuration, sandbox and live processing", () => {
  for (const token of [
    "configuration_status",
    "sandbox_enabled",
    "Live off",
    "Requires configuration",
    "Sandbox on",
    "Sandbox off",
  ]) {
    assert.ok(profileModule.includes(token), `${token} is missing from payment_profile.js`);
  }
});
