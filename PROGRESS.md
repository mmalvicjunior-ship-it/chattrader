# Chattrader Progress Report

Updated: 2026-12-18

## Repository state

- Git repository root: `C:\Users\jrmal\Downloads\chattrader-git`
- Remote: `https://github.com/mmalvicjunior-ship-it/chattrader.git`
- Current branch: `staging`
- Base commit before this work: `73c40d704f6eb1b6d01ac8ee81d0c462564cf4f2`
- Previous verified code commit: `58211edbcd38890a874ff4fb99e8db507eb6ad28`
- Previous code commit message: `Fix bot schema readiness, market movement validation and provider status labels`
- Latest verified code commit: `762f7ec82f2f05462287c66ee7494ff25210afa1`
- Code commit message: `Add isolated owner payment profile and customer payment experience`
- Latest overall commit before this progress update: `762f7ec82f2f05462287c66ee7494ff25210afa1`
- Push status: **local only at this point** — the owner/customer payment work is committed on `staging` and ready for the verified non-interactive push to `origin staging`. Earlier authenticated pushes succeeded with exit code 0.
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

## Test results

Executed in `C:\Users\jrmal\Downloads\chattrader-git`:

- Focused backend regressions: **70 passed, 1 warning** (`test_bot_schema_readiness`, `test_schema_initialization_concurrency`, `test_market_movement_regressions`, `test_market_intelligence`, `test_kraken_integration`).
- Focused payment-profile backend suite: **7 passed, 1 warning** (`test_payment_profiles`).
- Full backend suite: **651 passed, 26 skipped, 1 warning in 267.68s**; 0 failures.
- Full frontend suite: **167 passed, 0 failed, 0 skipped**.
- Original extracted worktree final verification before transfer: backend **644 passed, 26 skipped**; frontend **162 passed**; focused verification **10 passed**; WebSocket repeat verification **10 passed**.
- The only warning is the existing Starlette/httpx `TestClient` deprecation warning.

## Data preservation

- No production database, environment variable, account, balance, paper trade, transaction, or payment record was modified.
- No database was reset, dropped, recreated, or migrated destructively. The new `owner_payment_profiles` table is additive `CREATE TABLE IF NOT EXISTS` on the auth database and was exercised only in temporary SQLite databases.
- Local SQLite files in the extracted worktree retained their pre-test timestamps (`2026-12-17 19:14`).
- Destructive or schema tests used temporary/in-memory databases only.
- Real trading, withdrawals, charges, refunds, and payouts remain disabled.
- Paper trading remains simulated.
- No temporary debug script, database, cache, or credential file was staged or committed.

## Known issues and limitations

- One non-reproducible WebSocket teardown `CancelledError` was observed in an earlier full run of `test_kraken_relay_keeps_distinct_trades_with_the_same_epoch_and_quote`. It did not reproduce in two subsequent full suites or repeated focused runs; no assertion was weakened and no arbitrary sleep was added.
- PostgreSQL opt-in tests remain skipped locally; a disposable local PostgreSQL could not start due a missing Visual C++ runtime.
- Authenticated Neon staging, Paynow sandbox, and EcoCash sandbox checks remain outstanding.

## Outstanding work

1. Run PostgreSQL tests against an isolated Neon staging database using a temporary schema and per-test cleanup.
2. Perform authenticated Paynow sandbox verification using local environment variables only.
3. Perform authenticated EcoCash sandbox verification using local environment variables only.
4. Repeat production integration and data-integrity checks after deployment approval.

## Required credentials or external actions

- Neon staging DSN for an isolated disposable schema.
- Paynow and EcoCash sandbox credentials in local environment variables only.
- Separate explicit approval before any production deployment.
- No further GitHub authentication action is required for the current verified push.

## Next recommended task

Run the isolated Neon PostgreSQL suite. No production deployment should occur without separate explicit approval.
