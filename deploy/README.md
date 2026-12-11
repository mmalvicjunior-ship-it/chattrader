# Chattrader deployment files

Single-origin production topology:

```
Browser ──HTTPS/WSS──> Caddy ──HTTP/WS──> FastAPI (one Uvicorn worker) ──TLS──> PostgreSQL/Neon
                          │
                          └── static frontend (index.html, src/, assets/, vendor/)
```

- `Caddyfile` — TLS, static frontend, `/api/*` reverse proxy, WebSocket upgrade,
  active health checks and security headers. Copy it to `/etc/caddy/Caddyfile`.
- `chattrader-backend.service` — systemd unit for the single-worker backend with
  graceful shutdown and filesystem hardening. Copy it to
  `/etc/systemd/system/chattrader-backend.service`.
- `backend.env.example` — production `EnvironmentFile` template. Copy it to
  `/etc/chattrader/backend.env`, fill in real values, then `chmod 600`.
- The full variable reference (including Caddy variables) is the repository's
  top-level `.env.example`.
- Step-by-step instructions and free-hosting notes are in the top-level
  `README.md` under "Single-origin deployment".
- `windows-host.md` + `Caddyfile.tunnel` — prepared runbook for temporarily
  publishing from the existing Windows PC via a free outbound tunnel (no open
  ports, no card). Loopback-only HTTP origin; TLS terminates at the tunnel edge.

## Quick verification after starting services

```bash
# Liveness through Caddy (same origin as the browser)
curl -fsS https://app.example.com/api/health

# Static frontend
curl -fsSI https://app.example.com/

# WebSocket handshake (expect HTTP/1.1 101 Switching Protocols)
curl -i -N \
  -H "Connection: Upgrade" \
  -H "Upgrade: websocket" \
  -H "Sec-WebSocket-Version: 13" \
  -H "Sec-WebSocket-Key: SGVsbG8sIHdvcmxkIQ==" \
  https://app.example.com/api/live/ticks
```

The `curl` WebSocket check is a handshake probe only; it is expected to stay
open or time out after a `101` response. Press Ctrl+C to close it.

## Shutdown behaviour

`systemctl stop chattrader-backend` sends `SIGTERM`. Uvicorn stops accepting new
connections, the FastAPI lifespan stops the in-process Bot and pauses Demo
workers, and the process exits within the unit's `TimeoutStopSec=30`. Never run
more than one worker or replica: Bot/Demo state and locks are process-local.

## Database notes

- **PostgreSQL/Neon (recommended):** set `DATABASE_URL` with `sslmode=require`
  and install `backend/requirements-postgres.txt`. Tables are created
  idempotently at startup; do not run migration scripts against production.
- **SQLite fallback:** set all four absolute storage paths in
  `backend.env.example`; they must be outside the checkout and on persistent
  storage. Back them up with SQLite's online backup API (see `backend/README.md`).

## Caddy variables

Set these for the Caddy process (for example with a systemd drop-in that uses
`EnvironmentFile=/etc/chattrader/caddy.env`):

| Variable | Example | Purpose |
| --- | --- | --- |
| `CHATTRADER_DOMAIN` | `app.example.com` | Public hostname; Caddy obtains TLS automatically. |
| `CHATTRADER_FRONTEND_ROOT` | `/srv/chattrader/frontend` | Absolute path to the frontend directory. |
| `CHATTRADER_BACKEND` | `127.0.0.1:8000` | Private FastAPI address. |

Do not put secrets or database credentials in the Caddy environment.
