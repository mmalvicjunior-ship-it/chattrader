const port = 9223;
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
  for (const view of ["overview", "workspace", "connections", "paper"]) {
    await send("Page.navigate", {
      url: `http://127.0.0.1:5173/?check=${Date.now()}#${view}`,
    });
    await new Promise((resolve) => setTimeout(resolve, 2600));
    const result = await send("Runtime.evaluate", {
      returnByValue: true,
      expression: `(() => {
        const visible = [...document.querySelectorAll("[data-view]")].find((section) => !section.hidden);
        return {
          activeView: visible ? visible.dataset.view : null,
          innerWidth: window.innerWidth,
          scrollWidth: document.documentElement.scrollWidth,
          overflow: document.documentElement.scrollWidth > window.innerWidth,
          chartParent: document.getElementById("chart-section")?.parentElement?.id || null,
          chartError: (document.getElementById("chart-error")?.textContent || "").trim(),
          backend: (document.getElementById("backend-status")?.textContent || "").trim(),
        };
      })()`,
    });
    console.log(JSON.stringify({ viewport: item.label, requested: view, ...result.result.value }));
  }
}

console.log(JSON.stringify({ problems }));
socket.close();
