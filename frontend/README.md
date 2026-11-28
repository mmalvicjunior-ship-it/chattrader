# Frontend

Zero-build browser UI written in HTML, CSS, and JavaScript modules. It consumes the documented backend API; all analysis logic stays in Python.

## Layout

| Path | Responsibility |
| --- | --- |
| `index.html` | Page shell, dashboard controls, chat panel, and automated bot panel |
| `server.mjs` | Tiny zero-dependency static server for local development |
| `src/main.js` | Application bootstrap and state coordination |
| `src/styles/main.css` | Dark/light theming, dashboard layout, and chat styling |
| `src/components/` | Reusable UI helpers (status, cards, chat messages, trade forms) |
| `src/pages/dashboard.js` | Dashboard, chat, and automated bot controller |
| `src/services/api.js` | Backend API client, including `sendChatMessage()` and `/api/bot/*` calls |
| `src/services/chart.js` | Candlestick and indicator chart rendering |

The chart is drawn with the free, open-source [TradingView Lightweight Charts](https://github.com/tradingview/lightweight-charts) library (Apache-2.0), pinned to v4.2.3 and vendored in `vendor/` so the UI works without a CDN. No paid chart service is used.

The dashboard includes symbol/timeframe/range controls, indicator toggles, analysis cards, an integrated educational chat panel, an automated paper-trading panel, and a virtual trading form. Virtual account data is restored from the backend on load and whenever the user returns to the tab; after each simulated trade or reset, the full account view is re-rendered from the API response. Chat requests are separate: they call only `POST /api/chat` and never invoke a paper-trade or reset endpoint. Bot requests call only `/api/bot/*`; the browser never contacts a broker or submits a real order. Every screen that interprets data includes an educational disclaimer; the UI never claims certainty.

## Phase 3 dashboard sections

- **Candlestick patterns** are shown as cards with direction, time, strength, explanation, and the exact rule used. Timestamps without an explicit offset are labelled UTC. Chart markers are opt-in, off by default, capped at 12, and never replace the cards.
- **Volume observation** shows the latest volume MA, relative volume, trend, price/volume context, and a collapsible methodology note. The optional volume chart adds a histogram plus the volume MA line.
- **Volatility observation** shows ATR, ATR%, historical volatility, interval, annualization basis, and a collapsible methodology note. The optional ATR chart uses the same Python-calculated ATR series. Different timeframes are explicitly labelled as not directly comparable.
- **Combined observations** separate bullish-leaning evidence, bearish-leaning evidence, conflicting signals, and data quality from raw observations.

All chart instances are created once in `createCharts()`. Toggles only hide/show their panels and
clear or repopulate series data; no chart is destroyed or recreated on a toggle change. Resize is
deferred with `requestAnimationFrame()` so the browser has applied panel visibility first. Volume
and ATR panels are off by default to keep the initial view uncluttered. Loading, empty, and
request-error states are rendered for each new section.

A new load clears cached chart series and analysis state before requesting data, so old candles
are never shown as if they belong to a new selection. Chart time conversion and labels use the
interval of the successfully loaded response, even if a different timeframe has since been
selected in the controls. A failed load keeps charts clear, shows the error, and remains retryable.

## Phase 4 educational chat panel

The chat panel sits on the existing dashboard. It sends the current symbol, interval, and range as
a **fallback** with each question, but a symbol, interval, or range typed into the question itself
takes priority. It supports trend/market-condition questions, indicator and candlestick
explanations, clarification prompts, out-of-scope refusals, and multi-timeframe comparisons.
Suggested buttons populate the input, and the form can also accept free-form questions.

Assistant messages show:

- the grounded `answer` plus explicit `demo data`, `live public data`, or `no market data` labels;
- a `Context: symbol · interval · range` line built from the backend's resolved context, marked
  `(inferred)` when the assistant reused a previous selection;
- single-timeframe metadata (uncertainty, data quality) or multi-timeframe metadata (intervals,
  range, agreement);
- up to six evidence items using the backend's `bullish`, `bearish`, `neutral`, `conflicting`, and
  `informational` categories;
- clickable follow-up question buttons and the shared educational disclaimer.

A pending assistant message appears immediately after the user sends a question and is replaced in
place when the answer arrives. Suggested and follow-up buttons are disabled while a request is in
flight, so a double-click cannot submit twice. Follow-ups are handled by a delegated click listener,
so buttons created with an answer work without re-binding.

`appendChatMessage()` and `updateChatMessage()` in `src/components/ui.js` build every node with
`document.createElement()` and assign content only with `textContent`. User text, backend answers,
evidence, metadata, and errors are never parsed as HTML, so injected markup is displayed literally.
The browser keeps only the returned conversation ID in memory and caps the visible message list at
40 entries; full history is capped and retained only by the Python process while it runs. Nothing
is persisted by the frontend.

The panel is styled for dark/light themes and narrow screens. The input row stacks on mobile, the
message log scrolls independently, and the chat section introduces no horizontal overflow. The
theme choice is stored in `localStorage` when available and applied before the first chart render;
chart indicator colours follow the selected theme.

## Automated paper-trading panel

Start Bot sends the currently selected symbol, interval, and range to `POST /api/bot/start`
together with the chosen virtual loss limit ($1.00, $1.25, or $1.50) and stop policy. Stop Bot
calls `POST /api/bot/stop`; buttons and risk selects are disabled while a session is active.
Risk settings can only be changed while stopped. The panel polls `/api/bot/status` every three
seconds while the bot is starting, running, or paused, and refreshes on tab focus.

The panel shows `Stopped`, `Starting`, `Running`, `Paused`, or `Risk Limit Reached`, the selected
symbol/timeframe/history, virtual account balance, session starting equity, marked session P/L,
open positions, completed session exits, and the stop reason. Recent activity cards include the
UTC time, event type, candle context, and up to six backend explanation items. `renderBotActivity()`
builds every node with `document.createElement()` and assigns content with `textContent`, so
backend explanations are never interpreted as HTML.

The strategy rules, cooldown, caps, and the warning that a loss limit is not a guarantee are
visible in a collapsible details section. The panel uses the shared theme variables and stacks its
summary cards and controls on narrow screens.

## Frontend checks

The frontend has no build step. Run `npm test` for the built-in Node test suite (chat payload
context, safe pending/follow-up rendering, message capping, API headers/errors, source badges, bot
controls, and DOM id consistency). Syntax can be checked with `node --check` on each module in
`src/`. HTML element IDs referenced by `getElementById()` can be verified against `index.html`
with a small read-only script; every referenced ID must exist exactly once. A browser-level check
can drive the chat form and bot controls over the local static server and the FastAPI backend,
confirm safe `textContent` rendering, inspect request URLs for unexpected paper-trading, broker, or
order calls, and capture desktop/mobile screenshots without installing automation libraries.

## Setup

No npm install is needed for development; `package.json` only defines scripts.

```powershell
cd frontend
npm start
```

Open <http://127.0.0.1:5173>. The backend must be running at <http://127.0.0.1:8000>.

To point the UI at a different backend, edit `backendBaseUrl` in `src/services/api.js` or set `window.CHART_APP_API_BASE_URL` before the modules load in `index.html`.
