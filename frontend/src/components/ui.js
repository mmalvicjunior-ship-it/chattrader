// Small DOM helpers shared by the dashboard. All text is inserted via textContent.

export function setText(id, text) {
  const element = document.getElementById(id);
  if (element) element.textContent = text;
}

export function setBadge(id, text, kind) {
  const element = document.getElementById(id);
  if (!element) return;
  element.textContent = text;
  element.className = `status-badge status-${kind}`;
}

const SOURCE_KINDS = new Set(["live", "demo", "unavailable"]);

// Source labels use a dedicated class so demo/unavailable states are visually
// distinct without relying on innerHTML or unsanitized class names.
export function setSourceBadge(id, text, kind) {
  const element = document.getElementById(id);
  if (!element) return;
  const safeKind = SOURCE_KINDS.has(kind) ? kind : "unavailable";
  element.textContent = text;
  element.className = `status-badge source-badge source-${safeKind}`;
}

// Chat messages are built only from text nodes; no model or user string is
// ever interpreted as HTML.
const MAX_CHAT_MESSAGES = 40;

function fillChatMessage(article, message = {}) {
  article.replaceChildren();

  const isUser = message.role === "user";
  const isPending = Boolean(message.pending);
  article.className = isPending
    ? "chat-message chat-assistant chat-pending"
    : `chat-message chat-${isUser ? "user" : "assistant"}`;

  const author = document.createElement("strong");
  author.className = "chat-author";
  author.textContent = isUser ? "You" : "Assistant";

  const body = document.createElement("p");
  body.className = "chat-text";
  body.textContent = isPending
    ? "Working through this chart question…"
    : String(message.content || "");

  article.append(author, body);
  if (isPending) return;

  const meta = Array.isArray(message.meta) ? message.meta.filter(Boolean) : [];
  if (meta.length > 0) {
    const metaLine = document.createElement("p");
    metaLine.className = "chat-meta";
    metaLine.textContent = meta.join(" · ");
    article.append(metaLine);
  }

  const evidence = Array.isArray(message.evidence) ? message.evidence.slice(0, 6) : [];
  if (evidence.length > 0) {
    const list = document.createElement("ul");
    list.className = "chat-evidence";
    evidence.forEach((item) => {
      const li = document.createElement("li");
      li.textContent = `${item.category}: ${item.label} — ${item.detail}`;
      list.append(li);
    });
    article.append(list);
  }

  const followUps = Array.isArray(message.followUps)
    ? message.followUps.filter((item) => typeof item === "string" && item.trim()).slice(0, 4)
    : [];
  if (followUps.length > 0) {
    const wrapper = document.createElement("div");
    wrapper.className = "chat-followup-list";
    followUps.forEach((question) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "button button-ghost chat-followup";
      button.dataset.chatQuestion = question;
      button.textContent = question;
      wrapper.append(button);
    });
    article.append(wrapper);
  }

  if (message.disclaimer) {
    const disclaimer = document.createElement("p");
    disclaimer.className = "chat-disclaimer fine-print";
    disclaimer.textContent = String(message.disclaimer);
    article.append(disclaimer);
  }
}

export function appendChatMessage(containerId, message = {}) {
  const container = document.getElementById(containerId);
  if (!container) return null;

  const article = document.createElement("article");
  fillChatMessage(article, message);
  container.append(article);
  if (container.children.length > MAX_CHAT_MESSAGES) {
    container.replaceChildren(
      ...Array.from(container.children).slice(-MAX_CHAT_MESSAGES)
    );
  }
  if (typeof container.scrollHeight === "number") {
    container.scrollTop = container.scrollHeight;
  }
  return article;
}

export function updateChatMessage(article, message = {}) {
  if (!article) return;
  fillChatMessage(article, message);
}

export function formatMoney(value) {
  if (
    value === null
    || value === undefined
    || value === ""
    || !Number.isFinite(Number(value))
  ) {
    return "—";
  }
  return Number(value).toLocaleString(undefined, {
    style: "currency",
    currency: "USD",
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
}

export function formatNumber(value, digits = 2) {
  if (value === null || value === undefined || Number.isNaN(Number(value))) return "—";
  return Number(value).toLocaleString(undefined, {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  });
}

export function renderExplanationCards(containerId, explanations = {}) {
  const container = document.getElementById(containerId);
  if (!container) return;
  container.replaceChildren();

  const labels = {
    summary: "Overall summary",
    moving_averages: "Moving averages",
    rsi: "RSI",
    macd: "MACD",
    support_resistance: "Support & resistance",
    trend: "Trend",
    patterns: "Candlestick patterns",
    volume: "Volume",
    volatility: "Volatility",
    observations: "Combined observations",
    bullish_evidence: "Bullish-leaning evidence",
    bearish_evidence: "Bearish-leaning evidence",
    conflicting_signals: "Conflicting signals",
    data_quality: "Data quality",
  };

  Object.entries(explanations).forEach(([key, value]) => {
    const card = document.createElement("article");
    card.className = `explanation-card${key === "summary" ? " explanation-summary" : ""}`;
    const heading = document.createElement("h3");
    heading.textContent = labels[key] || key.replaceAll("_", " ");
    const body = document.createElement("p");
    body.textContent = value;
    card.append(heading, body);
    container.append(card);
  });
}

export function renderList(containerId, items, emptyText) {
  const container = document.getElementById(containerId);
  if (!container) return;
  container.replaceChildren();
  if (!items || items.length === 0) {
    const empty = document.createElement("li");
    empty.className = "muted";
    empty.textContent = emptyText;
    container.append(empty);
    return;
  }
  items.forEach((item) => {
    const li = document.createElement("li");
    li.textContent = item;
    container.append(li);
  });
}

export function renderTable(containerId, columns, rows, emptyText) {
  const container = document.getElementById(containerId);
  if (!container) return;
  container.replaceChildren();

  if (!rows || rows.length === 0) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = emptyText;
    container.append(empty);
    return;
  }

  const table = document.createElement("table");
  const head = document.createElement("thead");
  const headRow = document.createElement("tr");
  columns.forEach((column) => {
    const th = document.createElement("th");
    th.textContent = column.label;
    headRow.append(th);
  });
  head.append(headRow);

  const body = document.createElement("tbody");
  rows.forEach((row) => {
    const tr = document.createElement("tr");
    columns.forEach((column) => {
      const td = document.createElement("td");
      td.textContent = column.render ? column.render(row) : String(row[column.key] ?? "—");
      const tone = typeof column.tone === "function" ? column.tone(row) : column.tone;
      if (tone) td.className = `value-${tone}`;
      tr.append(td);
    });
    body.append(tr);
  });
  table.append(head, body);
  container.append(table);
}

function displayTime(value) {
  const text = String(value || "");
  const match = text.match(/^(.*?T\d{2}:\d{2}:\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?$/);
  if (!match) return text;
  const base = match[1].replace("T", " ");
  const zone = match[2];
  if (zone === "Z") return `${base} UTC`;
  if (zone) return `${base} ${zone}`;
  return `${base} UTC`;
}

export function renderPatternCards(
  containerId,
  patternData = {},
  emptyText = "No candlestick patterns met the documented rules in this sample."
) {
  const container = document.getElementById(containerId);
  if (!container) return;
  container.replaceChildren();

  const patterns = Array.isArray(patternData?.patterns) ? patternData.patterns : [];
  if (patterns.length === 0) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = emptyText;
    container.append(empty);
    return;
  }

  patterns.forEach((pattern) => {
    const direction = ["bullish", "bearish", "neutral"].includes(pattern?.direction)
      ? pattern.direction
      : "neutral";
    const card = document.createElement("article");
    card.className = `pattern-card pattern-${direction}`;

    const header = document.createElement("header");
    header.className = "pattern-card-header";
    const title = document.createElement("h3");
    title.textContent = String(pattern?.name || "Unnamed pattern");
    const strength = document.createElement("span");
    strength.className = "pattern-strength";
    strength.textContent = pattern?.strength
      ? `${pattern.strength} strength`
      : "strength not specified";
    header.append(title, strength);

    const meta = document.createElement("p");
    meta.className = "pattern-meta";
    meta.textContent = `${displayTime(pattern?.time)} · ${direction} shape`;

    const body = document.createElement("p");
    body.textContent = String(pattern?.explanation || "");

    const details = document.createElement("details");
    const summary = document.createElement("summary");
    summary.textContent = "Rule used";
    const rule = document.createElement("p");
    rule.className = "fine-print";
    rule.textContent = String(pattern?.rule || "Rule unavailable.");
    details.append(summary, rule);

    card.append(header, meta, body, details);
    container.append(card);
  });
}

// Bot activity is rendered only from text nodes; backend explanations are never
// interpreted as HTML.
export function renderBotActivity(containerId, activities = [], emptyText = "No bot activity yet.") {
  const container = document.getElementById(containerId);
  if (!container) return;
  container.replaceChildren();

  if (!activities || activities.length === 0) {
    const empty = document.createElement("p");
    empty.className = "muted";
    empty.textContent = emptyText;
    container.append(empty);
    return;
  }

  const allowedTypes = new Set([
    "start",
    "stop",
    "analysis",
    "entry",
    "exit",
    "rejection",
    "risk",
    "settings",
    "error",
    "source",
    "correction",
    "pause",
    "resume",
    "reset",
    "info",
  ]);

  activities.forEach((item) => {
    const article = document.createElement("article");
    const rawType = String(item.type || "info");
    const activityType = allowedTypes.has(rawType) ? rawType : "info";
    article.className = `bot-activity-item bot-activity-${activityType}`;

    const meta = document.createElement("p");
    meta.className = "bot-activity-meta";
    const context = [item.symbol, item.interval, item.candle_time].filter(Boolean).join(" · ");
    meta.textContent = `${displayTime(item.time)} · ${String(item.type || "info")}${context ? ` · ${context}` : ""}`;
    const source = ["live", "demo"].includes(item.source) ? item.source : "none";
    if (source !== "none") {
      const chip = document.createElement("span");
      const fallback = item.provider_status === "fallback";
      chip.className = `source-chip source-${fallback ? "unavailable" : source}`;
      chip.textContent = source === "live"
        ? "Public data"
        : fallback
          ? "Demo fallback"
          : "Demo data";
      meta.append(" ", chip);
    }

    const message = document.createElement("p");
    message.className = "bot-activity-message";
    message.textContent = String(item.message || "");

    article.append(meta, message);

    if (item.provider_error) {
      const providerNote = document.createElement("p");
      providerNote.className = "bot-activity-provider-error";
      providerNote.textContent = `Provider failure: ${String(item.provider_error)}`;
      article.append(providerNote);
    }

    const reasons = Array.isArray(item.reasons) ? item.reasons.filter(Boolean) : [];
    if (reasons.length > 0) {
      const list = document.createElement("ul");
      list.className = "bot-activity-reasons";
      reasons.slice(0, 6).forEach((reason) => {
        const li = document.createElement("li");
        li.textContent = String(reason);
        list.append(li);
      });
      if (reasons.length > 6) {
        const more = document.createElement("li");
        more.className = "muted";
        more.textContent = `+${reasons.length - 6} more explanation item(s)`;
        list.append(more);
      }
      article.append(list);
    }

    container.append(article);
  });
}
