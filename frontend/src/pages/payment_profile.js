// Owner payment/merchant profile and customer payment summary.
//
// No payment credential is collected here: the only editable value is an
// EcoCash phone number, and even that is displayed only as a masked suffix
// returned by the server. Owner fields stay hidden until the backend confirms
// this exact signed-in account is the authorised owner. Nothing is stored in
// browser storage and no balance or paper-trading value is touched.

import {
  getCustomerPaymentProfile,
  getOwnerPaymentDashboard,
  getOwnerPaymentProfile,
  saveOwnerPaymentProfile,
  setOwnerPaymentSettlement,
} from "../services/api.js";

let bound = false;
let inFlight = null;

function element(id) {
  return document.getElementById(id);
}

function setText(id, text) {
  const node = element(id);
  if (node) node.textContent = text;
}

function optionLabel(option) {
  if (!option) return "Not available yet";
  const configuration =
    option.configuration_status === "configured"
      ? "Configured"
      : "Requires configuration";
  const sandbox = option.sandbox_enabled ? "Sandbox on" : "Sandbox off";
  return `${option.display_label || option.availability || "Unavailable"} · ${configuration} · ${sandbox} · Live off`;
}

function optionsById(payload) {
  const options = {};
  for (const option of payload?.payment_options || []) {
    if (option?.id) options[option.id] = option;
  }
  return options;
}

function renderCustomerProfile(payload) {
  const account = payload?.account || {};
  setText("customer-profile-email", account.email || "—");
  setText("customer-profile-id", account.id != null ? String(account.id) : "—");
  setText(
    "customer-profile-history-count",
    payload?.history_count != null ? String(payload.history_count) : "—"
  );
  const labels = (payload?.payment_options || []).map(
    (option) => `${option.label}: ${optionLabel(option)}`
  );
  setText(
    "customer-profile-options",
    labels.length ? labels.join("; ") : "Payment options are not available yet."
  );
  setText(
    "customer-profile-feedback",
    "This is your own profile only. Owner settings and other customers are never included."
  );
}

function renderOwnerProfile(payload) {
  const hasNumber = Boolean(payload?.has_ecocash_number);
  setText(
    "merchant-ecocash-number",
    hasNumber ? payload.ecocash_number_masked || "****" : "No EcoCash number saved"
  );
  const options = optionsById(payload);
  for (const id of [
    "ecocash", "visa", "mastercard", "onemoney", "telecash", "paynow"
  ]) {
    setText(`merchant-${id}-state`, optionLabel(options[id]));
  }
  setText("merchant-profile-access", "Owner access verified");
  setText(
    "merchant-profile-feedback",
    hasNumber
      ? "Saved number is shown masked. Enter a new number to replace it."
      : "No number saved. Enter an EcoCash number if you need one."
  );
  const input = element("merchant-ecocash-phone");
  if (input) input.value = "";
}

function showOwnerCard(visible) {
  const card = element("owner-payment-profile-card");
  if (card) card.hidden = !visible;
  const dashboard = element("owner-payment-dashboard-card");
  if (dashboard) dashboard.hidden = !visible;
}

function clearOwnerCard() {
  showOwnerCard(false);
  setText("merchant-profile-access", "Hidden");
  setText("merchant-ecocash-number", "No EcoCash number saved");
  for (const id of [
    "ecocash", "visa", "mastercard", "onemoney", "telecash", "paynow"
  ]) {
    setText(`merchant-${id}-state`, "Not available yet");
  }
  setText("merchant-profile-feedback", "");
  setText("owner-dashboard-deposited", "—");
  setText("owner-dashboard-settled", "—");
  setText("owner-dashboard-paynow-ready", "Not ready");
  setText("owner-dashboard-feedback", "");
  const container = element("owner-dashboard-transactions");
  if (container) container.replaceChildren();
  const input = element("merchant-ecocash-phone");
  if (input) input.value = "";
}

function formatCents(value, currency = "") {
  const amount = Number(value);
  const text = Number.isFinite(amount) ? (amount / 100).toFixed(2) : "0.00";
  return currency ? `${currency} ${text}` : text;
}

function renderOwnerDashboard(payload) {
  const totals = payload?.totals_by_currency || {};
  const summaries = Object.entries(totals).map(
    ([currency, bucket]) =>
      `${formatCents(bucket.deposited_cents, currency)} (${bucket.deposit_count})`
  );
  const settled = Object.entries(totals).map(
    ([currency, bucket]) => formatCents(bucket.settled_cents, currency)
  );
  setText(
    "owner-dashboard-deposited",
    summaries.length ? summaries.join("; ") : "0.00"
  );
  setText(
    "owner-dashboard-settled",
    settled.length ? settled.join("; ") : "0.00"
  );
  const ready = payload?.paynow_readiness?.live_processing_ready === true;
  setText(
    "owner-dashboard-paynow-ready",
    ready ? "Approved & configured" : "Not ready — live collection stays off"
  );
  const container = element("owner-dashboard-transactions");
  if (!container) return;
  container.replaceChildren();
  const rows = Array.isArray(payload?.transactions) ? payload.transactions : [];
  if (!rows.length) {
    const note = document.createElement("p");
    note.className = "muted fine-print";
    note.textContent = "No provider-verified settlement rows yet.";
    container.append(note);
    return;
  }
  for (const row of rows.slice(0, 50)) {
    const item = document.createElement("div");
    item.className = "ecocash-transaction-row";
    const reference = document.createElement("span");
    reference.className = "ecocash-transaction-reference";
    reference.textContent = String(row.reference || "—");
    const detail = document.createElement("span");
    detail.textContent = [
      row.customer_email || "—",
      row.selected_method || row.kind || "—",
      formatCents(row.amount_cents, row.currency),
      `Provider: ${row.provider_verification_status || "awaiting_provider_verification"}`,
      `Settlement: ${row.settlement_status || "unsettled"}`,
      String(row.created_at || "").slice(0, 10),
    ].join(" · ");
    item.append(reference, detail);
    if (
      row.status === "successful" &&
      row.settlement_status !== "settled" &&
      row.settlement_status !== "rejected"
    ) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "button button-ghost payment-action";
      button.textContent = "Mark settled";
      button.addEventListener("click", () => {
        void markOwnerSettlement(row.reference, "settled");
      });
      const reject = document.createElement("button");
      reject.type = "button";
      reject.className = "button button-ghost payment-action";
      reject.textContent = "Mark rejected";
      reject.addEventListener("click", () => {
        void markOwnerSettlement(row.reference, "rejected");
      });
      item.append(button, reject);
    }
    container.append(item);
  }
}

async function loadOwnerDashboard() {
  try {
    renderOwnerDashboard(await getOwnerPaymentDashboard());
  } catch (error) {
    if (error?.status === 401 || error?.status === 403) {
      clearOwnerCard();
      return;
    }
    setText(
      "owner-dashboard-feedback",
      `${error?.message || "Could not load the settlement dashboard."} No data changed.`
    );
  }
}

async function markOwnerSettlement(reference, settlementStatus) {
  setText("owner-dashboard-feedback", "Working…");
  try {
    await setOwnerPaymentSettlement({
      reference,
      settlement_status: settlementStatus,
    });
    setText(
      "owner-dashboard-feedback",
      `${reference} marked ${settlementStatus}. Only the owner can record settlement.`
    );
    await loadOwnerDashboard();
  } catch (error) {
    if (error?.status === 401 || error?.status === 403) return;
    setText(
      "owner-dashboard-feedback",
      `${error?.message || "Settlement was not updated."} No data changed.`
    );
  }
}

async function loadCustomerProfile() {
  try {
    renderCustomerProfile(await getCustomerPaymentProfile());
  } catch (error) {
    if (error?.status === 401) return;
    setText(
      "customer-profile-feedback",
      `${error?.message || "Could not load your payment profile."} No data changed.`
    );
  }
}

async function loadOwnerProfile() {
  try {
    renderOwnerProfile(await getOwnerPaymentProfile());
    showOwnerCard(true);
  } catch (error) {
    if (error?.status === 401 || error?.status === 403) {
      // Non-owners never see the owner card or any of its labels.
      clearOwnerCard();
      return;
    }
    setText(
      "merchant-profile-feedback",
      `${error?.message || "Could not load owner settings."} No data changed.`
    );
  }
}

export function refreshPaymentProfiles() {
  if (inFlight) return inFlight;
  const task = (async () => {
    await loadCustomerProfile();
    await loadOwnerProfile();
    if (!element("owner-payment-dashboard-card")?.hidden) {
      await loadOwnerDashboard();
    }
  })();
  inFlight = task;
  void task.finally(() => {
    if (inFlight === task) inFlight = null;
  });
  return task;
}

async function saveOwnerNumber() {
  const input = element("merchant-ecocash-phone");
  const number = input?.value || "";
  setText("merchant-profile-feedback", "Working…");
  try {
    renderOwnerProfile(
      await saveOwnerPaymentProfile({ ecocash_phone_number: number })
    );
    setText(
      "merchant-profile-feedback",
      "EcoCash number saved. Only its masked suffix is shown here."
    );
  } catch (error) {
    if (error?.status === 401) return;
    setText(
      "merchant-profile-feedback",
      `${error?.message || "The number was not saved."} No payment setting changed.`
    );
  }
}

async function removeOwnerNumber() {
  setText("merchant-profile-feedback", "Working…");
  try {
    renderOwnerProfile(
      await saveOwnerPaymentProfile({ ecocash_phone_number: null })
    );
    setText("merchant-profile-feedback", "EcoCash number removed.");
  } catch (error) {
    if (error?.status === 401) return;
    setText(
      "merchant-profile-feedback",
      `${error?.message || "The number was not removed."} No payment setting changed.`
    );
  }
}

export function resetPaymentProfiles() {
  inFlight = null;
  setText("customer-profile-email", "—");
  setText("customer-profile-id", "—");
  setText("customer-profile-history-count", "—");
  setText("customer-profile-options", "Not available yet");
  setText("customer-profile-feedback", "");
  clearOwnerCard();
}

export function initPaymentProfiles() {
  if (bound) return;
  bound = true;
  element("customer-profile-refresh")?.addEventListener("click", () => {
    void loadCustomerProfile();
  });
  element("merchant-profile-refresh")?.addEventListener("click", () => {
    void refreshPaymentProfiles();
  });
  element("merchant-ecocash-save")?.addEventListener("click", () => {
    void saveOwnerNumber();
  });
  element("merchant-ecocash-remove")?.addEventListener("click", () => {
    void removeOwnerNumber();
  });
  element("owner-dashboard-refresh")?.addEventListener("click", () => {
    void loadOwnerDashboard();
  });
  clearOwnerCard();
}
