// Minimal zero-dependency static file server for local frontend development.
// Run with: npm start
import { createServer } from "node:http";
import { readFile, stat } from "node:fs/promises";
import { extname, join, normalize, resolve, sep } from "node:path";
import { fileURLToPath } from "node:url";

const rootDir = resolve(fileURLToPath(new URL(".", import.meta.url)));
const host = process.env.FRONTEND_HOST || "127.0.0.1";
const port = Number(process.env.FRONTEND_PORT || 5173);
const isProduction = ["production", "prod"].includes(
  (process.env.APP_ENV || "").trim().toLowerCase()
);
let configuredApiBase = (process.env.CHART_APP_API_BASE_URL || "").trim();
if (isProduction && configuredApiBase) {
  let parsedApiBase;
  try {
    parsedApiBase = new URL(configuredApiBase);
  } catch (error) {
    if (!(error instanceof TypeError)) throw error;
    throw new Error("CHART_APP_API_BASE_URL must be an HTTPS origin in production.");
  }
  if (
    parsedApiBase.protocol !== "https:" ||
    parsedApiBase.username ||
    parsedApiBase.password ||
    parsedApiBase.pathname !== "/" ||
    parsedApiBase.search ||
    parsedApiBase.hash
  ) {
    throw new Error("CHART_APP_API_BASE_URL must be an HTTPS origin in production.");
  }
  configuredApiBase = parsedApiBase.origin;
}
const apiBaseUrl =
  configuredApiBase || (isProduction ? "" : "http://127.0.0.1:8000");
// Preview mode is an explicit opt-in for static-only demos with no backend.
// A missing API base means same-origin production routing, NOT preview.
const previewMode = ["1", "true"].includes(
  (process.env.CHATTRADER_PREVIEW || "").trim().toLowerCase(),
);

const MIME_TYPES = {
  ".html": "text/html; charset=utf-8",
  ".js": "text/javascript; charset=utf-8",
  ".mjs": "text/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".json": "application/json; charset=utf-8",
  ".svg": "image/svg+xml",
  ".ico": "image/x-icon",
};

function safePath(urlPath) {
  const decoded = decodeURIComponent(urlPath.split("?")[0]);
  const relative = normalize(decoded).replace(/^(\.\.[/\\])+/, "");
  const absolute = join(rootDir, relative === "/" ? "index.html" : relative);
  if (absolute !== rootDir && !absolute.startsWith(rootDir + sep)) {
    return null;
  }
  return absolute;
}

const server = createServer(async (request, response) => {
  try {
    let filePath = safePath(request.url || "/");
    if (!filePath) {
      response.writeHead(403).end("Forbidden");
      return;
    }

    const info = await stat(filePath).catch(() => null);
    if (info?.isDirectory()) {
      filePath = join(filePath, "index.html");
    }

    let body = await readFile(filePath);
    if (extname(filePath).toLowerCase() === ".html") {
      let html = body.toString("utf8");
      // Replace only inside the meta tags' content attributes. A blanket
      // replaceAll would also rewrite the token literal inside index.html's
      // boot script comparison (`configuredApiBase === "__CHATTRADER_API_BASE_URL__"`),
      // making that comparison trivially true whenever a base URL is
      // injected and forcing a same-origin fallback on separate-port setups.
      html = html.replaceAll(
        'content="__CHATTRADER_API_BASE_URL__"',
        `content="${apiBaseUrl}"`,
      );
      // Preview requires the explicit CHATTRADER_PREVIEW opt-in (see above).
      html = html.replaceAll(
        'content="__CHATTRADER_PREVIEW__"',
        `content="${String(previewMode)}"`,
      );
      body = html;
    }
    response.writeHead(200, {
      "Content-Type": MIME_TYPES[extname(filePath).toLowerCase()] || "application/octet-stream",
      "Cache-Control": "no-cache",
    });
    response.end(body);
  } catch {
    response.writeHead(404, { "Content-Type": "text/plain; charset=utf-8" });
    response.end("Not found");
  }
});

server.listen(port, host, () => {
  console.log(`Frontend running at http://${host}:${port}`);
});
