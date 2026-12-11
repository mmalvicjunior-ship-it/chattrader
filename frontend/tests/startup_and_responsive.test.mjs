import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const dashboard = await readFile(new URL("../src/pages/dashboard.js", import.meta.url), "utf8");
const css = await readFile(new URL("../src/styles/main.css", import.meta.url), "utf8");

test("stale provider schema fails loudly before any select is relabelled", async () => {
  const { compatibleSymbolFromRegistry, defaultsFromRegistry, resolveSymbolFromRegistry } =
    await import("../src/pages/dashboard.js");

  // Old-server payload: implemented/supported_symbols/default_symbol absent.
  const stale = [
    {
      id: "deriv",
      name: "Deriv public market data",
      readiness: "supported",
      instruments: ["R50"],
      capabilities: { live_ticks: true },
    },
  ];
  assert.equal(defaultsFromRegistry(stale), null);
  assert.equal(resolveSymbolFromRegistry(stale, "deriv", "R50").ok, false);
  assert.equal(compatibleSymbolFromRegistry(stale, "deriv", "R50"), "");

  assert.match(dashboard, /function applyRegistryDefaults\(\)/);
  assert.match(dashboard, /missing implemented-provider details/);
  assert.match(dashboard, /restart the backend and reload/);
  const guardStart = dashboard.indexOf("function applyRegistryDefaults()");
  const guardEnd = dashboard.indexOf("for (const selectId of PROVIDER_SELECT_IDS)", guardStart);
  assert.ok(guardStart >= 0 && guardEnd > guardStart, "provider guard was not found");
  const guard = dashboard.slice(guardStart, guardEnd);
  assert.match(guard, /descriptor\.implemented === true/);
  assert.match(guard, /throw new Error/);
});

test("checkbox controls keep their labels compact", () => {
  assert.match(
    css,
    /input\[type="checkbox"\],\s*input\[type="radio"\]\s*\{\s*width: auto;\s*min-width: 0;/
  );
  assert.match(css, /accent-color: var\(--accent\)/);
});

test("tablet navigation wraps instead of hiding destinations", () => {
  const media = css.slice(css.indexOf("@media (max-width: 1180px)"));
  const nav = media.slice(media.indexOf(".sidebar-nav {"), media.indexOf(".nav-item {"));
  assert.match(nav, /flex-wrap: wrap/);
  assert.match(nav, /overflow: visible/);
  assert.doesNotMatch(nav, /overflow-x: auto/);
});

test("mobile navigation uses a two-row grid with every destination visible", () => {
  const media = css.slice(css.indexOf("@media (max-width: 700px)"));
  const nav = media.slice(media.indexOf(".sidebar-nav {"), media.indexOf(".nav-item {"));
  assert.match(nav, /display: grid/);
  assert.match(nav, /grid-template-columns: repeat\(5, minmax\(0, 1fr\)\)/);
  assert.match(nav, /overflow: visible/);

  const main = media.slice(media.indexOf(".app-main {"), media.indexOf(".app-main {") + 160);
  // 200px clears the fixed bottom bar including the Try Demo shortcut row.
  assert.match(main, /padding-bottom: 200px/);
});

test("floating workspace shortcut is hidden on Paper and Workspace views", () => {
  assert.match(
    css,
    /body\[data-active-view="workspace"\] \.floating-trade-button,\s*body\[data-active-view="paper"\] \.floating-trade-button\s*\{\s*display: none;/
  );
  assert.match(dashboard, /document\.body\.dataset\.activeView = target/);

  const media = css.slice(css.indexOf("@media (max-width: 700px)"));
  assert.match(media, /bottom: calc\(200px \+ env\(safe-area-inset-bottom\)\)/);
  assert.doesNotMatch(media, /bottom: calc\(112px \+ env\(safe-area-inset-bottom\)\)/);
});
