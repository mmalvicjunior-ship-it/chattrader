import { initDashboard } from "./pages/dashboard.js";
import { initConnections } from "./pages/connections.js";
import {
  getCurrentUser,
  loginAccount,
  logoutAccount,
  registerAccount,
} from "./services/api.js";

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

function showAuthGate(message = "") {
  document.body.classList.remove("auth-pending", "auth-ready");
  document.body.classList.add("auth-signed-out");
  const gate = element("auth-gate");
  if (gate) gate.hidden = false;
  setAuthError(message);
  element("auth-email")?.focus();
}

function showApp(user) {
  document.body.classList.remove("auth-pending", "auth-signed-out");
  document.body.classList.add("auth-ready");
  const gate = element("auth-gate");
  if (gate) gate.hidden = true;

  const chip = element("current-user");
  if (chip) {
    chip.textContent = user?.email || "";
    chip.hidden = !user?.email;
  }
  const signOut = element("sign-out");
  if (signOut) signOut.hidden = false;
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
  } catch (error) {
    // Keep the signed-in shell usable even if one panel fails to initialise.
    console.error("Chattrader failed to initialise:", error);
  }
}

function bindAuthUi() {
  element("auth-tab-login")?.addEventListener("click", () => setAuthMode("login"));
  element("auth-tab-register")?.addEventListener("click", () =>
    setAuthMode("register")
  );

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
      // The local session may already be gone; reloading still clears the UI.
    }
    window.location.reload();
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

async function boot() {
  if (window.CHATTRADER_PREVIEW) {
    // Public demo mode: no auth gate, no private views, no private backend.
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
    return;
  }

  bindAuthUi();
  setAuthMode("login");

  try {
    const session = await getCurrentUser();
    showApp(session?.user);
    await startApp();
  } catch (error) {
    if (error?.status === 401) {
      showAuthGate();
    } else {
      showAuthGate(error?.message || "Cannot reach the backend.");
    }
  }
}

window.addEventListener("chattrader:unauthorized", () => {
  if (!document.body.classList.contains("auth-signed-out")) {
    window.location.reload();
  }
});

document.addEventListener("DOMContentLoaded", boot);
