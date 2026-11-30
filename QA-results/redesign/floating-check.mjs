const port = 9224;
let targets;
for (let attempt = 0; attempt < 30; attempt += 1) {
  try {
    targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
    break;
  } catch {
    await new Promise((resolve) => setTimeout(resolve, 200));
  }
}
if (!targets) throw new Error("Chrome debugging endpoint did not start");

const page = targets.find((target) => target.type === "page");
if (!page) throw new Error("No Chrome page target found");

const socket = new WebSocket(page.webSocketDebuggerUrl);
await new Promise((resolve, reject) => {
  socket.addEventListener("open", resolve, { once: true });
  socket.addEventListener("error", reject, { once: true });
});

let nextId = 1;
const pending = new Map();
const problems = [];
socket.addEventListener("message", (event) => {
  const message = JSON.parse(String(event.data));
  if (message.id && pending.has(message.id)) {
    const { resolve, reject } = pending.get(message.id);
    pending.delete(message.id);
    if (message.error) reject(new Error(message.error.message));
    else resolve(message.result);
  }
  if (message.method === "Runtime.exceptionThrown") {
    problems.push(`exception: ${message.params.exceptionDetails.text}`);
  }
  if (message.method === "Log.entryAdded" && message.params.entry.level === "error") {
    problems.push(`console: ${message.params.entry.text} ${message.params.entry.url || ""}`);
  }
});

function send(method, params = {}) {
  const id = nextId++;
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    socket.send(JSON.stringify({ id, method, params }));
  });
}

await send("Runtime.enable");
await send("Log.enable");
await send("Page.enable");

const expression = `(() => {
  const button = document.getElementById("floating-start-trade");
  const rect = button.getBoundingClientRect();
  const nav = document.querySelector(".sidebar-nav").getBoundingClientRect();
  const visible = [...document.querySelectorAll("[data-view]")].find((section) => !section.hidden);
  const start = document.getElementById("workspace-start");
  return {
    activeView: visible ? visible.dataset.view : null,
    floatingCount: document.querySelectorAll("#floating-start-trade").length,
    floatingVisible: getComputedStyle(button).display !== "none" && rect.width > 0 && rect.height > 0,
    position: getComputedStyle(button).position,
    rightGap: Math.round(window.innerWidth - rect.right),
    bottomGap: Math.round(window.innerHeight - rect.bottom),
    aboveNav: rect.bottom <= nav.top,
    overflow: document.documentElement.scrollWidth > window.innerWidth,
    workspaceStartDisabled: start.disabled,
    workspaceStartText: (start.textContent || "").replace(/\\s+/g, " ").trim(),
    chartError: (document.getElementById("chart-error")?.textContent || "").trim(),
  };
})()`;

const cases = [
  { label: "desktop", width: 1440, height: 1000, mobile: false },
  { label: "tablet", width: 834, height: 1112, mobile: false },
  { label: "mobile", width: 390, height: 844, mobile: true },
];

for (const item of cases) {
  await send("Emulation.setDeviceMetricsOverride", {
    width: item.width,
    height: item.height,
    deviceScaleFactor: 1,
    mobile: item.mobile,
  });
  for (const view of ["overview", "charts", "paper", "settings"]) {
    await send("Page.navigate", { url: `http://127.0.0.1:5173/?floating=${Date.now()}-${Math.random()}#${view}` });
    await new Promise((resolve) => setTimeout(resolve, 2400));
    const result = await send("Runtime.evaluate", { returnByValue: true, expression });
    console.log(JSON.stringify({ viewport: item.label, requested: view, ...result.result.value }));
  }
}

await send("Emulation.setDeviceMetricsOverride", {
  width: 1440,
  height: 1000,
  deviceScaleFactor: 1,
  mobile: false,
});
await send("Page.navigate", { url: `http://127.0.0.1:5173/?floating-click=${Date.now()}#overview` });
await new Promise((resolve) => setTimeout(resolve, 2400));
await send("Runtime.evaluate", {
  expression: `document.getElementById("floating-start-trade").click()`,
});
await new Promise((resolve) => setTimeout(resolve, 500));
const clickResult = await send("Runtime.evaluate", { returnByValue: true, expression });
console.log(JSON.stringify({ check: "floating-button-click", ...clickResult.result.value }));
console.log(JSON.stringify({ problems }));
socket.close();
