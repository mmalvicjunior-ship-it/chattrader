# Chattrader Progress Report

Updated: 2026-12-18

## Repository state

- Git repository root: `C:\Users\jrmal\Downloads\chattrader-git`
- Remote: `https://github.com/mmalvicjunior-ship-it/chattrader.git`
- Current branch: `staging`
- Base commit before this work: `73c40d704f6eb1b6d01ac8ee81d0c462564cf4f2`
- Earlier verified code commit: `58211edbcd38890a874ff4fb99e8db507eb6ad28` (`Fix bot schema readiness, market movement validation and provider status labels`)
- Previous verified code commit: `762f7ec82f2f05462287c66ee7494ff25210afa1` (`Add isolated owner payment profile and customer payment experience`)
- Latest verified code commit: `a3ff884cc23e30ee2adbfc93f9176694d6c5c781`
- Code commit message: `Add opt-in Paynow sandbox provider and checkout status flow`
- Push status: **pushed** with exit code 0 to `origin staging`. The sandbox code push was verified remotely at `a3ff884cc23e30ee2adbfc93f9176694d6c5c781`, and the subsequent report-only update was pushed as well; local `staging` was clean after each push.
- Deployment status: **not deployed**. No Vercel deployment, production push, or branch promotion was performed.

The originally active extracted project at `C:\Users\jrmal\Downloads\chattrader-main\chattrader-main` has no `.git` directory. To perform Git work safely, `staging` was cloned into a separate directory and only the verified source, test, and documentation files were transferred explicitly. No local files were overwritten or deleted.

## Completed work

### 1. Bot `UndefinedTable` / schema readiness

Root cause: a pre-upgrade PostgreSQL schema could contain `bot_state` while missing additive lease/version columns. The warm schema cache checked only table names, so cached initialization could skip the additive `ALTER` statements. Long-lived workers could then query before a readiness barrier, and the dashboard error hid the exception detail.

Changes:
- `backend/app/services/database.py`: readiness probe now checks additive columns as well as tables before a cache hit; reruns idempotent DDL on the connecting schema when needed.
- `backend/app/services/paper_storage.py`: added `ensure_schema_initialized()` startup barrier.
- `backend/run_bot_worker.py`, `backend/app/services/bot_worker.py`, `backend/app/main.py`: call the barrier before discovery/serving requests.
- `backend/app/services/bot_trading.py`: unexpected bot errors now include exception type and safe detail, so `UndefinedTable` names the missing relation and SQL.
- `backend/tests/test_schema_initialization_concurrency.py`, `backend/tests/test_bot_schema_readiness.py`: regressions for additive-column healing, startup ordering, and full error detail.

### 2. Incorrect one-month market movements

Root cause: full-history Kraken daily candles were labelled as `1mo`, producing large but arithmetically correct percentages for the wrong window. Result-key fallback could also accept an unrelated asset or quote base.

Changes:
- `backend/app/data/kraken_client.py`: strict, curated response-key matching; no arbitrary single-key substitution.
- `backend/app/services/market_intelligence_service.py`: completed-candle ordering, duplicate rejection, positive/finite price checks, range-span guard, and endpoint/basis validation with explicit notes.
- `backend/tests/test_market_movement_regressions.py`: regressions for `since=`, incorrect symbol mapping, full-history mislabelling, invalid/duplicate observations, mismatched price basis, and a valid 10% move.
- `backend/tests/test_kraken_integration.py`, `backend/tests/test_market_intelligence.py`: deterministic fixtures and completed-candle alignment.

### 3. Provider status inconsistency

Root cause: historical candle availability was being presented as live-provider verification, while provider status is process-local live verification state.

Changes:
- `frontend/src/pages/dashboard.js`: live verification is separate from historical snapshot availability; status text distinguishes historical data, live verification, and selected chart provider.
- `frontend/index.html`: clarified visible labels.
- `frontend/src/pages/connections.js`: `Not tested (live feed)` with existing semantics preserved.
- `frontend/tests/overview_command_center.test.mjs`: regression for the label separation.

### 4. Owner Payment Profile and customer payment experience

Implemented additively on the existing authentication and payment registry:

- `backend/app/services/payment_profiles.py`: additive `owner_payment_profiles` table (SQLite/PostgreSQL) keyed by the authenticated owner id; stores a normalised EcoCash phone number only and returns a masked suffix. `CHATTRADER_OWNER_EMAIL` overrides the default authorised owner identity, and no customer or trading data is read or written here.
- `backend/app/api/payment_profiles.py`: `GET /api/payment-profiles/me` returns the signed-in customer's own account, payment options and ledger history; `GET`/`POST /api/payment-profiles/owner` are 403 for every non-owner, require existing session/CSRF protection, and reject credential-shaped fields.
- `backend/app/integrations/payments.py`: credential-free payment option rows report availability, configuration status, sandbox status and `live_processing_enabled: false` for EcoCash, Visa and Mastercard.
- `backend/app/models/schemas.py`, `backend/app/main.py`: response models, startup table initialisation, router wiring and no-store/Vary cache headers for per-user profile responses.
- `frontend/index.html`, `frontend/src/pages/payment_profile.js`: Settings cards for the customer's own profile/history and a hidden owner card that appears only after the backend authorises the account. The owner can save, replace and remove an EcoCash number; only the masked suffix is displayed.
- `frontend/src/services/api.js`, `frontend/src/main.js`, `frontend/src/pages/dashboard.js`, `frontend/src/styles/main.css`: API wrappers, profile clearing on sign-out, refresh on Settings entry, and additive styles.
- `backend/tests/test_payment_profiles.py`, `frontend/tests/payment_merchant_profile.test.mjs`: regressions for owner gating, CSRF, owner/customer isolation, masked display, credential rejection, persistence, additive preservation, sandbox/configuration labels and no browser storage.

Payments remain sandbox/mock-only. No paper balance, trade, refund, withdrawal, payout or real payment is connected to this profile. No PIN, OTP, password, card number, expiry, CVV or provider credential is accepted or stored.

### 5. Paynow/EcoCash sandbox adapter and hosted-checkout status flow

Completed the missing provider-facing sandbox layer on the existing ledger (no parallel payment system):

- `backend/app/integrations/payments.py`: opt-in `ECOCASH_SANDBOX_ADAPTER`/`CARD_GATEWAY_SANDBOX_ADAPTER` selection (`mock` default, `paynow` documented sandbox form interface), server-side integration id/key/return/result URL and timeout configuration, credential-free `provider_client_ready` capability labels, and secret values excluded from config `repr` and every API response.
- `backend/app/integrations/paynow.py`: new local mock plus Paynow-style sandbox client. It builds the documented SHA-512 signed `initiatetransaction` form, verifies every returned/polled form message with a constant-time hash comparison, validates reference and amount, maps documented statuses, rejects off-host or non-HTTP(S) URLs, and converts timeouts/HTTP errors/rejections/malformed replies into typed failures. No card number, expiry, CVV, EcoCash PIN, OTP or credential is ever accepted or sent by Chattrader.
- `backend/app/services/paper_storage.py`: additive v8 ledger columns (`merchant_owner_user_id`, `provider_payment_id`, `browser_url`, `poll_url`, `initiation_status`, `last_provider_status`, `last_status_check_at`) for SQLite and PostgreSQL, with an additive v7→v8 migration. No row is rewritten and no paper-account table is touched.
- `backend/app/services/auth_storage.py`, `backend/app/services/payment_profiles.py`: server-only owner lookup from `CHATTRADER_OWNER_EMAIL`; each new payment records the authorised merchant owner id, while customers never receive that association.
- `backend/app/services/payment_transactions.py`: `initiate_sandbox_transaction`, `check_sandbox_transaction_status` and `apply_paynow_status_update`. Initiation is idempotent and returns only a public hosted browser URL; the signed poll URL stays private. Status polls accept only signed responses with matching reference/amount; pending refreshes labels, terminal states pass through the existing state machine with stable idempotent provider event ids, and conflicting terminal states remain 409. Provider failures are explicit 502/503/504 errors and never become success.
- `backend/app/api/payments.py`: CSRF-protected session endpoints `POST .../{reference}/initiate` and `.../check-status`, plus unauthenticated fail-closed `POST /api/payments/callbacks/paynow` for signed form status updates. The public merchant association is deliberately omitted from customer responses.
- `frontend/src/services/api.js`, `frontend/src/pages/connections.js`: checkout now starts the sandbox provider and shows the HTTPS hosted page only when the backend returns one; history labels initiation/provider status and offers a status-refresh action. Status copy distinguishes pending, successful, failed/declined, cancelled and provider-unavailable states. No navigation destination, form, credential input or browser storage was added.
- `backend/tests/test_payments_paynow.py`, `frontend/tests/payments_sandbox_status.test.mjs`, `backend/tests/test_payments_cards.py`: regressions for signed initiation, hidden poll URL/owner association, capability privacy, timeout/signature/HTTP failures, reference/amount mismatch, pending/success/failure/cancel polling, idempotent/conflicting callbacks, customer isolation, mock honesty, v7→v8 migration, and credential-free UI/status rendering.

Live mode remains recognised but inert; `live_processing_enabled` is always false. All provider work was exercised with injected local test doubles only — no real Paynow, EcoCash or gateway endpoint was contacted.

## Test results

Executed in `C:\Users\jrmal\Downloads\chattrader-git`:

- Focused backend regressions: **70 passed, 1 warning** (`test_bot_schema_readiness`, `test_schema_initialization_concurrency`, `test_market_movement_regressions`, `test_market_intelligence`, `test_kraken_integration`).
- Focused payment-profile backend suite: **7 passed, 1 warning** (`test_payment_profiles`).
- Focused payment backend suites after the sandbox adapter: **70 passed, 1 warning** (`test_payments_paynow`, `test_payments_ecocash`, `test_payments_cards`, `test_payment_profiles`).
- Full backend suite after the final URL-validation change: **664 passed, 26 skipped, 1 warning in 283.16s**; 0 failures.
- Focused frontend sandbox-status suite: **4 passed, 0 failed**.
- Full frontend suite after the sandbox adapter and final confirmation: **171 passed, 0 failed, 0 skipped**.
- One post-push confirmation attempt ran the full backend and frontend suites concurrently; a timing-sensitive live-tick relay test failed once under that CPU contention. The live-tick test then passed 20 repeated focused runs, and both full suites passed again when not run concurrently. No assertion was weakened and no product or test code was changed.
- Original extracted worktree final verification before transfer: backend **644 passed, 26 skipped**; frontend **162 passed**; focused verification **10 passed**; WebSocket repeat verification **10 passed**.
- The only warning is the existing Starlette/httpx `TestClient` deprecation warning.

## Data preservation

- No production database, environment variable, account, balance, paper trade, transaction, or payment record was modified.
- No database was reset, dropped, recreated, or migrated destructively. The `owner_payment_profiles` table is additive `CREATE TABLE IF NOT EXISTS` on the auth database; the v8 payment-provider fields are additive `ALTER TABLE ... ADD COLUMN` statements exercised only in temporary SQLite databases.
- Local SQLite files in the extracted worktree retained their pre-test timestamps (`2026-12-17 19:14`).
- Destructive or schema tests used temporary/in-memory databases only.
- Real trading, withdrawals, charges, refunds, and payouts remain disabled.
- Paper trading remains simulated.
- No temporary debug script, database, cache, or credential file was staged or committed.

## Known issues and limitations

- One non-reproducible WebSocket teardown `CancelledError` was observed in an earlier full run of `test_kraken_relay_keeps_distinct_trades_with_the_same_epoch_and_quote`. It did not reproduce in two subsequent full suites or repeated focused runs; no assertion was weakened and no arbitrary sleep was added.
- PostgreSQL opt-in tests remain skipped locally; a disposable local PostgreSQL could not start due a missing Visual C++ runtime.
- Authenticated Neon staging checks remain outstanding. No real Paynow/EcoCash sandbox account was contacted: all provider flows were verified with injected local test doubles, so operator credential/config validation is still pending.
- Real card-gateway hosted checkout remains unavailable until a merchant contract supplies verified endpoints; the current adapter is the documented Paynow-style sandbox form interface only.

## Outstanding work

1. Run PostgreSQL tests against an isolated Neon staging database using a temporary schema and per-test cleanup.
2. With local environment variables only, verify the opt-in Paynow sandbox adapter against the operator's authorised test integration (never via chat-supplied credentials).
3. Repeat the EcoCash sandbox verification through that authorised Paynow test integration using local environment variables only.
4. Obtain merchant eligibility, identity/age/merchant verification, provider approval and separate authorisation before activating any live card processing.
5. Repeat production integration and data-integrity checks after deployment approval.

## Required credentials or external actions

- Neon staging DSN for an isolated disposable schema.
- Paynow and EcoCash sandbox credentials in local environment variables only.
- Separate explicit approval before any production deployment.
- No further GitHub authentication action is required for the current verified push.

## Next recommended task

Run the isolated Neon PostgreSQL suite, then verify the opt-in Paynow adapter against the authorised test integration using local environment variables only. No production deployment or live payment activation should occur without separate explicit approval.

## Staging hosting completion (2026-12-19)

Starting state was verified from the repository itself: clean `staging` branch at `1936acdefdbbc6844d53533ff6104b725c52f5f0`, tracking `origin/staging`.

### Corrections actually made

- `render.yaml`: replaced the invalid Blueprint keys with the documented schema (`runtime`, `envVars`, `autoDeployTrigger`) and made the service explicitly staging-only (`branch: staging`, service name `chattrader-backend-staging`, free plan, `rootDir: backend`).
- `render.yaml`: build command now installs both `requirements.txt` and `requirements-postgres.txt`; `backend/requirements.txt` does not contain the `psycopg` driver required when `DATABASE_URL` is set.
- `render.yaml`: start command now uses the repository's existing fail-closed launcher `python run_production.py` instead of raw Uvicorn, so Render proxy handling is applied.
- `render.yaml`: added `APP_ENV=production` to enforce the existing security validation, `AUTH_COOKIE_SAMESITE=none` for cross-site Vercel → Render cookies (with `AUTH_COOKIE_SECURE=true`), and kept `AUTH_RENDER_PROXY_MODE=true` as the single proxy-trust mode. `PAYMENTS_MODE=sandbox` remains; cards are left unavailable.
- `render.yaml`: `DATABASE_URL`, `AUTH_SECRET`, and `CORS_ORIGINS` are `sync: false` with no committed values; Render prompts for them in the Dashboard.
- `README.md`: documented the staging Blueprint, all required environment variable names, Vercel integration requirements (`CHART_APP_API_BASE_URL` meta tag, exact HTTPS `CORS_ORIGINS`, `credentials: include`, `X-CSRF-Token`, Secure/SameSite cookies, `/api/health`, WebSocket caveat), and the fact that setting a Vercel env var alone does not rewrite the static HTML.
- No Vercel configuration, production environment variable, database, account, balance, trade, session, or payment record was changed.

### Verification results

- Render Blueprint structural validation: PASS (parsed with PyYAML; expected service fields and env-var names/types asserted; no legacy `env`/`autoDeploy` keys).
- `git diff --check`: PASS (only the benign CRLF normalization warning).
- Added-line secret scan: PASS (0 DSNs, password assignments, API-key assignments, secret assignments, bearer tokens, or provider keys in the diff).
- Targeted backend suites: **196 passed, 26 skipped, 1 warning** (`test_auth`, `test_api`, `test_account_isolation`, `test_onboarding`, `test_paper_trading`, `test_paper_persistence`, `test_demo_simulation`, `test_payment_profiles`, `test_payments_paynow`, `test_payments_ecocash`, `test_payments_cards`, `test_payments_capabilities`, `test_postgres_backend`, `test_startup_contract`). PostgreSQL-specific tests skipped because no isolated `TEST_DATABASE_URL` is configured.
- Full backend suite: **664 passed, 26 skipped, 1 warning**. The only warning is the existing Starlette/httpx `TestClient` deprecation notice.
- Full frontend suite: **171 passed, 0 failed, 0 skipped**.
- Health endpoint: `/api/health` is `/api/health` in the Blueprint and returns status/service/version only; no external dependency.
- Persistence audit: all account, session, user profile/onboarding, paper, demo, payment-profile, payment-ledger, and provider-connection stores use the shared PostgreSQL path when `DATABASE_URL` is configured; SQLite paths remain only as local fallbacks. Schema initialization is idempotent/additive. No data was reset, dropped or migrated.

### Neon status

BLOCKED. No Neon CLI, API key, profile, config directory, `.neon` context file, or `DATABASE_URL` is available in this environment. No project ID, branch ID, or database identity was fabricated. The user must confirm the isolated `chattrader-staging` project/branch/database in Neon Console and enter its DSN only in the Render Dashboard; never paste it into chat or Git.

### Remaining manual action

Create the Render web service from this Blueprint after confirming the isolated Neon staging database, set the three `sync: false` values in the Render Dashboard, and then set the frontend API base/meta tag and `CORS_ORIGINS` to the matching HTTPS origins. No deployment is performed by this commit.
