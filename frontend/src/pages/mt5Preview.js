// Pure eligibility rules for confirming a prepared DEMO order preview.
// A preview is confirmable only when an authenticated, CSRF-protected response
// returned a persisted, unexpired DEMO preview bound to a verified DEMO broker
// account, and the operator explicitly types the exact confirmation phrase.
// Algo Trading being OFF is surfaced as a prominent warning rather than hiding
// the preview: the backend re-checks terminal trade permission at send time.

export const MT5_CONFIRM_PHRASE = "CONFIRM DEMO ORDER";
export const MT5_DEMO_MAX_RISK_USD = 10;

export function previewExpiryMs(preview) {
  const raw = preview?.expires_at;
  if (!raw) return NaN;
  const parsed = new Date(raw).getTime();
  return Number.isFinite(parsed) ? parsed : NaN;
}

export function previewSecondsRemaining(preview, nowMs = Date.now()) {
  const expiry = previewExpiryMs(preview);
  if (!Number.isFinite(expiry)) return 0;
  return Math.max(0, Math.ceil((expiry - nowMs) / 1000));
}

export function canConfirmMt5Preview(preview, phrase, emergencyStop = false, nowMs = Date.now()) {
  if (!preview || typeof preview !== "object") return false;
  if (String(preview.status || "") !== "previewed") return false;
  if (String(preview.mode || "").toLowerCase() !== "demo") return false;
  if (preview.broker_confirmed === true) return false;
  if (preview.account && preview.account.is_demo === false) return false;
  if (preview.account_trade_mode_code !== undefined && preview.account_trade_mode_code !== null &&
      Number(preview.account_trade_mode_code) !== 0) {
    return false;
  }
  if (!String(preview.intent_id || "")) return false;
  if (!String(preview.confirmation_token || "") && !String(preview.preview_hash || "")) return false;
  if (Boolean(emergencyStop)) return false;
  // Defense in depth: the server enforces the $10 cap, and the UI refuses to
  // confirm any preview that claims a higher cap or estimated risk.
  if (preview.risk_cap_usd !== undefined &&
      (!Number.isFinite(Number(preview.risk_cap_usd)) || Number(preview.risk_cap_usd) > MT5_DEMO_MAX_RISK_USD)) {
    return false;
  }
  if (preview.risk_amount !== undefined &&
      (!Number.isFinite(Number(preview.risk_amount)) || Number(preview.risk_amount) > MT5_DEMO_MAX_RISK_USD + 1e-6)) {
    return false;
  }
  if (previewSecondsRemaining(preview, nowMs) <= 0) return false;
  return String(phrase ?? "").trim() === MT5_CONFIRM_PHRASE;
}

export function canReconcileMt5Intent(intent) {
  return Boolean(
    intent &&
    typeof intent === "object" &&
    String(intent.status || "") === "uncertain" &&
    String(intent.intent_id || "")
  );
}
