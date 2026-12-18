import { initDashboard } from "./pages/dashboard.js";
import { initConnections } from "./pages/connections.js";
import {
  initPaymentProfiles,
  resetPaymentProfiles,
} from "./pages/payment_profile.js";
import {
  initOnboarding,
  maybeShowOnboardingAfterSignIn,
  resetOnboarding,
} from "./pages/onboarding.js";
import {
  checkHealth,
  getCurrentUser,
  loginAccount,
  logoutAccount,
  registerAccount,
} from "./services/api.js";
import {
  avatarHueForUser,
  avatarUrlForUser,
  displayNameForUser,
  initialsForUser,
  providerLabelForUser,
} from "./services/profile.js";

const AUTH_COPY = {
  login: {
    title: "Sign in",
    submit: "Sign in",
    subtitle: "Sign in to your private paper-trading workspace.",
  },
  register: {
    title: "Create account",
    submit: "Create account",
    subtitle: "Create a private paper-trading account. No real money is used.",
  },
};

let authMode = "login";
let appStarted = false;
let bootStarted = false;

const PREVIEW_PRIVATE_VIEWS = new Set([
  "workspace",
  "paper",
  "history",
  "connections",
  "settings",
]);

function element(id) {
  return document.getElementById(id);
}

function setAuthError(message = "") {
  const node = element("auth-error");
  if (node) node.textContent = message;
}

function setAuthBusy(busy) {
  const submit = element("auth-submit");
  if (!submit) return;
  submit.disabled = Boolean(busy);
  submit.textContent = busy ? "Please wait…" : AUTH_COPY[authMode].submit;
}

function renderProfileAvatar(node, user) {
  if (!node) return;
  node.textContent = "";
  node.style.background = "";
  const avatarUrl = avatarUrlForUser(user);
  if (avatarUrl) {
    const img = document.createElement("img");
    img.src = avatarUrl;
    img.alt = "";
    img.referrerPolicy = "no-referrer";
    node.append(img);
  } else {
    node.textContent = initialsForUser(user);
    node.style.background = `hsl(${avatarHueForUser(user)} 55% 42%)`;
  }
}

function setProfileMenuOpen(open) {
  const menu = element("profile-menu");
  const button = element("profile-button");
  if (!menu || !button) return;
  menu.hidden = !open;
  button.setAttribute("aria-expanded", String(Boolean(open)));
}

function renderProfile(user) {
  const wrap = element("profile-menu-wrap");
  const email = typeof user?.email === "string" ? user.email : "";
  if (wrap) wrap.hidden = !email;
  if (!email) {
    setProfileMenuOpen(false);
    return;
  }
  // Everything shown here comes from this session's authenticated payload;
  // signing in as another user re-renders with that user's own details.
  const name = displayNameForUser(user);
  const chip = element("current-user");
  if (chip) {
    chip.textContent = name;
    chip.title = email;
  }
  renderProfileAvatar(element("profile-avatar"), user);
  renderProfileAvatar(element("profile-menu-avatar"), user);
  const menuName = element("profile-menu-name");
  if (menuName) menuName.textContent = name;
  const menuEmail = element("profile-menu-email");
  if (menuEmail) menuEmail.textContent = email;
  const detailEmail = element("profile-detail-email");
  if (detailEmail) detailEmail.textContent = email;
  const detailId = element("profile-detail-id");
  if (detailId) detailId.textContent = user?.id != null ? String(user.id) : "—";
  const providerLabel = providerLabelForUser(user);
  const providerRow = element("profile-detail-provider-row");
  const providerValue = element("profile-detail-provider");
  if (providerRow) providerRow.hidden = !providerLabel;
  if (providerValue) providerValue.textContent = providerLabel || "";
  setProfileMenuOpen(false);
}

function clearProfile() {
  const wrap = element("profile-menu-wrap");
  if (wrap) wrap.hidden = true;
  setProfileMenuOpen(false);
  for (const id of [
    "current-user",
    "profile-menu-name",
    "profile-menu-email",
    "profile-detail-email",
    "profile-detail-id",
    "profile-detail-provider",
  ]) {
    const node = element(id);
    if (node) node.textContent = "";
  }
  for (const id of ["profile-avatar", "profile-menu-avatar"]) {
    const node = element(id);
    if (node) {
      node.textContent = "?";
      node.style.background = "";
    }
  }
}

// Restore the hidden-password default (used when the gate clears the field
// on sign-out, so a previously revealed password never lingers visible).
function resetPasswordVisibility() {
  const password = element("auth-password");
  if (password) password.type = "password";
  const toggle = element("auth-password-toggle");
  if (toggle) {
    toggle.setAttribute("aria-pressed", "false");
    toggle.setAttribute("aria-label", "Show password");
  }
}

function showAuthGate(message = "") {
  document.body.classList.remove("auth-pending", "auth-ready");
  document.body.classList.add("auth-signed-out");
  const gate = element("auth-gate");
  if (gate) gate.hidden = false;
  // The previous user's onboarding overlay must never linger into the
  // next sign-in; their saved choice reloads from the backend instead.
  resetOnboarding();
  // Always return to sign-in mode: after an in-place sign-out or session
  // expiry there is no reload to reset the tab that happened to be active.
  setAuthMode("login");
  // Clear the previous identity from the shell without reloading the page.
  clearProfile();
  // Owner/customer profile data is server-authorised and session-scoped; it
  // must never linger for the next account that signs in at this tab.
  resetPaymentProfiles();
  const password = element("auth-password");
  if (password) password.value = "";
  resetPasswordVisibility();
  setAuthError(message);
  element("auth-email")?.focus();
}

function showApp(user) {
  document.body.classList.remove("auth-pending", "auth-signed-out");
  document.body.classList.add("auth-ready");
  const gate = element("auth-gate");
  if (gate) gate.hidden = true;

  renderProfile(user);
}

function setAuthMode(mode) {
  authMode = mode === "register" ? "register" : "login";
  const copy = AUTH_COPY[authMode];
  element("auth-tab-login")?.classList.toggle("is-active", authMode === "login");
  element("auth-tab-register")?.classList.toggle("is-active", authMode === "register");
  const title = element("auth-title");
  if (title) title.textContent = copy.title;
  const subtitle = element("auth-subtitle");
  if (subtitle) subtitle.textContent = copy.subtitle;
  const submit = element("auth-submit");
  if (submit) submit.textContent = copy.submit;
  const password = element("auth-password");
  if (password) {
    password.autocomplete =
      authMode === "register" ? "new-password" : "current-password";
  }
  const hint = element("auth-password-hint");
  if (hint) hint.hidden = authMode !== "register";
  setAuthError("");
}

async function startApp() {
  if (appStarted) return;
  appStarted = true;
  try {
    await initDashboard();
    initConnections();
    initPaymentProfiles();
  } catch (error) {
    // Keep the signed-in shell usable even if one panel fails to initialise.
    console.error("Chattrader failed to initialise:", error);
  }
}

function bindAuthUi() {
  // Landing-page demo entry: opens the existing read-only preview experience
  // in place (no duplicate demo system, no account needed).
  element("try-demo")?.addEventListener("click", async () => {
    await enterPreviewMode();
  });
  // Signed-in shortcut: the button itself is a Paper-view nav target (bound
  // by the dashboard); here we additionally scroll the existing Demo
  // Simulation panel into view once the view has switched.
  element("try-demo-nav")?.addEventListener("click", () => {
    window.setTimeout(() => {
      element("demo-heading")?.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 60);
  });
  const profileButton = element("profile-button");
  const profileWrap = element("profile-menu-wrap");
  profileButton?.addEventListener("click", () => {
    const menu = element("profile-menu");
    if (menu) setProfileMenuOpen(menu.hidden);
  });
  document.addEventListener("click", (event) => {
    if (profileWrap && !profileWrap.contains(event.target)) {
      setProfileMenuOpen(false);
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      setProfileMenuOpen(false);
      profileButton?.focus?.();
    }
  });

  element("auth-tab-login")?.addEventListener("click", () => setAuthMode("login"));
  element("auth-tab-register")?.addEventListener("click", () =>
    setAuthMode("register")
  );

  // Show/hide password: only the input's type flips between "password" and
  // "text" — the entered value is never read, cleared, or altered here, and
  // the button is type="button" so it can never submit the form. Works for
  // both modes because Sign in and Create account share this one field.
  const passwordToggle = element("auth-password-toggle");
  const passwordInput = element("auth-password");
  passwordToggle?.addEventListener("click", () => {
    if (!passwordInput) return;
    const showing = passwordInput.type === "text";
    passwordInput.type = showing ? "password" : "text";
    passwordToggle.setAttribute("aria-pressed", String(!showing));
    passwordToggle.setAttribute(
      "aria-label",
      showing ? "Show password" : "Hide password"
    );
  });

  element("auth-form")?.addEventListener("submit", async (event) => {
    event.preventDefault();
    const email = element("auth-email")?.value?.trim() || "";
    const password = element("auth-password")?.value || "";
    if (!email || !password) {
      setAuthError("Enter your email and password.");
      return;
    }

    setAuthError("");
    setAuthBusy(true);
    try {
      const result =
        authMode === "register"
          ? await registerAccount({ email, password })
          : await loginAccount({ email, password });
      showApp(result?.user);
      await startApp();
      await maybeShowOnboardingAfterSignIn();
    } catch (error) {
      setAuthError(error?.message || "Sign-in failed. Please try again.");
    } finally {
      setAuthBusy(false);
    }
  });

  element("sign-out")?.addEventListener("click", async () => {
    try {
      await logoutAccount();
    } catch {
      // The local session may already be gone; showing the gate still
      // clears the signed-in UI in place, with no full-page reload.
    }
    showAuthGate();
  });
}

function showPreviewBanner() {
  const banner = element("preview-banner");
  if (banner) banner.hidden = false;
}

function hidePrivateViewsForPreview() {
  if (typeof document === "undefined") return;
  PREVIEW_PRIVATE_VIEWS.forEach((view) => {
    const section = document.querySelector(`[data-view="${view}"]`);
    if (section) section.hidden = true;
  });
  document.querySelectorAll("[data-view-target]").forEach((button) => {
    if (PREVIEW_PRIVATE_VIEWS.has(button.dataset.viewTarget)) {
      button.hidden = true;
    }
  });
  document.querySelectorAll(".floating-trade-button").forEach((button) => {
    button.hidden = true;
  });
  [
    "overview-bot-start",
    "overview-bot-stop",
    "bot-start",
    "bot-stop",
  ].forEach((id) => {
    const button = document.getElementById(id);
    if (button) button.hidden = true;
  });
}

function blockPrivateViewNavigation(event) {
  const target = event.target?.closest?.("[data-view-target]");
  if (target && PREVIEW_PRIVATE_VIEWS.has(target.dataset.viewTarget)) {
    event.preventDefault();
    event.stopPropagation();
  }
}

async function enterPreviewMode() {
  // Public demo mode: no auth gate, no private views, no private backend.
  window.CHATTRADER_PREVIEW = true;
  hidePrivateViewsForPreview();
  showPreviewBanner();
  document.body.classList.remove("auth-pending", "auth-signed-out");
  document.body.classList.add("auth-ready");
  const gate = element("auth-gate");
  if (gate) gate.hidden = true;
  document.addEventListener("click", blockPrivateViewNavigation, true);
  if (PREVIEW_PRIVATE_VIEWS.has(window.location.hash?.replace(/^#/, "") || "")) {
    window.location.hash = "overview";
  }
  await startApp();
}

async function backendAnswersAtThisOrigin() {
  // An unconfigured API base is ambiguous: it may be a static-only preview
  // host (no backend) or a real same-origin deployment. Only treat the page
  // as a preview when no backend actually answers here; a reachable backend
  // always gets the real authentication flow.
  try {
    await checkHealth({ timeoutMs: 5000 });
    return true;
  } catch {
    return false;
  }
}

async function boot() {
  if (bootStarted) return;
  bootStarted = true;

  if (window.CHATTRADER_PREVIEW) {
    await enterPreviewMode();
    return;
  }
  if (window.CHATTRADER_PREVIEW_CANDIDATE) {
    const reachable = await backendAnswersAtThisOrigin();
    if (!reachable) {
      await enterPreviewMode();
      return;
    }
    // A backend answers at this origin: fall through to the real auth flow.
  }

  bindAuthUi();
  initOnboarding();
  setAuthMode("login");

  try {
    const session = await getCurrentUser();
    showApp(session?.user);
    await startApp();
    await maybeShowOnboardingAfterSignIn();
  } catch (error) {
    if (error?.status === 401) {
      showAuthGate();
    } else {
      showAuthGate(error?.message || "Cannot reach the backend.");
    }
  }
}

let sessionConfirmation = null;

// Confirm the session against the backend before declaring it expired.
// Returns the current user when the session is still valid, ``null`` when
// the backend confirms expiry (401), and ``undefined`` for transient
// failures (offline, timeout, 5xx) that prove nothing about the session.
// A single 401 from some background poll is not proof on its own: the
// request may have been sent before sign-in took effect, raced an account
// switch, or hit a cold backend instance. Concurrent confirmations share
// one in-flight check.
function confirmCurrentSession() {
  if (!sessionConfirmation) {
    sessionConfirmation = (async () => {
      try {
        const session = await getCurrentUser();
        return session?.user || null;
      } catch (error) {
        return error?.status === 401 ? null : undefined;
      } finally {
        sessionConfirmation = null;
      }
    })();
  }
  return sessionConfirmation;
}

window.addEventListener("chattrader:unauthorized", () => {
  // A 401 (for example an expired session noticed by background polling)
  // must never reload the document: that would discard in-flight state and,
  // while unauthenticated, loop forever because every protected poll would
  // 401 again after each reload. Show the sign-in gate in place instead —
  // but only after the backend confirms the session is really gone, so a
  // stale/transient 401 cannot log out a user whose session is valid
  // (notably right after registering or signing in). The guard makes
  // repeat 401s while signed out a no-op, and preview mode has no session
  // to expire.
  if (window.CHATTRADER_PREVIEW) return;
  if (document.body.classList.contains("auth-signed-out")) return;
  void (async () => {
    const user = await confirmCurrentSession();
    if (window.CHATTRADER_PREVIEW) return;
    if (document.body.classList.contains("auth-signed-out")) return;
    if (user) {
      renderProfile(user);
      return;
    }
    if (user === null) {
      showAuthGate("Your session has expired. Please sign in again.");
    }
    // ``undefined``: transient failure — keep the signed-in shell; the
    // next poll or a real expiry confirmation will sort it out.
  })();
});

document.addEventListener("DOMContentLoaded", boot);
