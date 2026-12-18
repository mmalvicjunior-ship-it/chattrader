// Owner payment/merchant profile and customer payment summary.
//
// No payment credential is collected here: the only editable value is an
// EcoCash phone number, and even that is displayed only as a masked suffix
// returned by the server. Owner fields stay hidden until the backend confirms
// this exact signed-in account is the authorised owner. Nothing is stored in
// browser storage and no balance or paper-trading value is touched.

import {
  getCustomerPaymentProfile,
  getOwnerPaymentProfile,
  saveOwnerPaymentProfile,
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
  setText("merchant-ecocash-state", optionLabel(options.ecocash));
  setText("merchant-visa-state", optionLabel(options.visa));
  setText("merchant-mastercard-state", optionLabel(options.mastercard));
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
}

function clearOwnerCard() {
  showOwnerCard(false);
  setText("merchant-profile-access", "Hidden");
  setText("merchant-ecocash-number", "No EcoCash number saved");
  setText("merchant-ecocash-state", "Not available yet");
  setText("merchant-visa-state", "Not available yet");
  setText("merchant-mastercard-state", "Not available yet");
  setText("merchant-profile-feedback", "");
  const input = element("merchant-ecocash-phone");
  if (input) input.value = "";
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
  clearOwnerCard();
}
