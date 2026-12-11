import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import {
  avatarHueForUser,
  avatarUrlForUser,
  displayNameForUser,
  initialsForUser,
  providerLabelForUser,
} from "../src/services/profile.js";

const html = await readFile(new URL("../index.html", import.meta.url), "utf8");
const main = await readFile(new URL("../src/main.js", import.meta.url), "utf8");

test("display name is derived from the signed-in account email", () => {
  assert.equal(
    displayNameForUser({ email: "alex.morgan+news@example.invalid" }),
    "Alex Morgan",
  );
  assert.equal(displayNameForUser({ email: "sam_lewis@example.com" }), "Sam Lewis");
  assert.equal(displayNameForUser({ email: "priya@example.com" }), "Priya");
  assert.equal(displayNameForUser({}), "Account");
  assert.equal(displayNameForUser(null), "Account");
});

test("explicit account profile fields win over email derivation", () => {
  const user = {
    email: "alex@example.com",
    display_name: "Alexandra Morgan",
    avatar_url: "https://cdn.example.com/avatars/alex.png",
    provider: "google",
  };
  assert.equal(displayNameForUser(user), "Alexandra Morgan");
  assert.equal(
    avatarUrlForUser(user),
    "https://cdn.example.com/avatars/alex.png",
  );
  assert.equal(providerLabelForUser(user), "Google account");
});

test("initials come from the display name", () => {
  assert.equal(initialsForUser({ email: "alex.morgan@example.com" }), "AM");
  assert.equal(initialsForUser({ email: "priya@example.com" }), "PR");
  assert.equal(initialsForUser({ display_name: "Sam Lewis", email: "x@y.z" }), "SL");
  assert.equal(initialsForUser({}), "AC");
});

test("only HTTPS avatar URLs are accepted", () => {
  assert.equal(avatarUrlForUser({ picture: "http://example.com/a.png" }), null);
  assert.equal(avatarUrlForUser({ picture: "not a url" }), null);
  assert.equal(
    avatarUrlForUser({ picture: "https://user:pass@example.com/a.png" }),
    null,
  );
  assert.equal(
    avatarUrlForUser({ email: "alex.morgan@example.com" }),
    null,
  );
});

test("provider is labelled only when the account payload carries one", () => {
  assert.equal(providerLabelForUser({ email: "alex@example.com" }), null);
  assert.equal(providerLabelForUser({ provider: "google" }), "Google account");
  assert.equal(providerLabelForUser(null), null);
});

test("avatar hue is deterministic per account", () => {
  const a = avatarHueForUser({ email: "alex.morgan@example.com" });
  const b = avatarHueForUser({ email: "alex.morgan@example.com" });
  assert.equal(a, b);
  assert.ok(a >= 0 && a < 360);
});

test("header exposes a profile menu with the sign-out action inside", () => {
  for (const id of [
    "profile-menu-wrap",
    "profile-button",
    "profile-avatar",
    "profile-menu",
    "profile-menu-avatar",
    "profile-menu-name",
    "profile-menu-email",
    "profile-detail-email",
    "profile-detail-id",
    "profile-detail-provider-row",
    "sign-out",
  ]) {
    assert.match(html, new RegExp(`id="${id}"`), `missing #${id}`);
  }
  assert.match(html, /aria-haspopup="menu"/);
  assert.match(main, /renderProfile\(user\)/);
  assert.match(main, /displayNameForUser\(user\)/);
  assert.match(main, /clearProfile\(\)/);
});

test("no Google sign-in is advertised", () => {
  // Google OAuth is not configured in this deployment; the UI must not
  // claim otherwise. A provider row may only appear from a real payload.
  assert.ok(!/Sign in with Google/i.test(html));
  assert.ok(!/Continue with Google/i.test(html));
  assert.ok(!/Connect Google/i.test(html));
});
