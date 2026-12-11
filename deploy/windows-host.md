# Temporary public hosting on the Windows PC (free, no credit card)

This is a **prepared runbook, not executed**. It documents how to publish Chattrader
temporarily from this PC while it is powered on, using a free outbound tunnel. It opens **no
inbound firewall ports**, enables **no Remote Desktop**, and requires **no paid service or card**.

## Topology

```
Internet --HTTPS/WSS--> tunnel edge (Cloudflare Quick Tunnel, no account)
         --outbound---- 127.0.0.1:8080  (Caddy, loopback only: static + /api proxy)
         --HTTP/WS----> 127.0.0.1:8000  (FastAPI, exactly one worker)
```

The tunnel process makes an **outbound** connection to the edge, so the router/firewall needs no
port forwarding and the PC's public IP is never exposed.

## Why this is the simplest free option

- **Cloudflare Quick Tunnel** (`cloudflared tunnel --url`): no account, no domain, no card. Gives a
  random `https://<random>.trycloudflare.com` URL with TLS and **working WebSockets**.
  Limits (verified Dec 2026): no uptime guarantee, up to 200 in-flight requests, URL **rotates on
  every restart**, no Server-Sent Events (Chattrader does not use SSE). It stops when the
  `cloudflared` process or the PC stops.
- **Tailscale Funnel** (alternative): free Personal plan, no card, **stable** `https://<machine>.<tailnet>.ts.net`
  hostname, HTTPS + WebSockets, no open ports. Requires a free Tailscale account. Prefer this if you
  want a URL that does not change each restart.

Neither option provides uptime guarantees; both depend on this PC staying awake and online.

## Prerequisites (once)

```powershell
# Stable folders for binaries and runtime data. Keep runtime data OUTSIDE OneDrive
# so a live SQLite file is never synced/corrupted.
New-Item -ItemType Directory -Force C:\ChattraderHost | Out-Null
New-Item -ItemType Directory -Force C:\ChattraderData\users | Out-Null

# Binaries (both free, no account, no card).
Invoke-WebRequest 'https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe' -OutFile C:\ChattraderHost\cloudflared.exe
Invoke-WebRequest 'https://caddyserver.com/api/download?os=windows&arch=amd64' -OutFile C:\ChattraderHost\caddy.exe

# Keep the laptop awake on AC power (prevents the tunnel dying mid-session).
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
```

Do **not** enable Remote Desktop, and do not create inbound firewall rules. If Windows prompts
about `caddy.exe`/`cloudflared.exe`, they only need outbound access.

## Start (each session)

Open a PowerShell window for **each** process. Replace `<PASTE_YOUR_SECRET>` with a secret you
generate locally (never commit or reuse an example):

```powershell
python -c "import secrets; print(secrets.token_urlsafe(48))"
```

### 1) Start the tunnel first, to learn the public URL

```powershell
C:\ChattraderHost\cloudflared.exe tunnel --url http://127.0.0.1:8080
# Copy the printed line: https://<random>.trycloudflare.com
# It will show 502 until the origin below is up; that is expected.
```

### 2) Start the backend with a fresh, isolated database

Use **new** SQLite paths under `C:\ChattraderData`. This leaves the existing
`backend/data/*.sqlite3` databases, the existing paper account, and Neo&#110;n completely untouched.

```powershell
$env:APP_ENV='production'
$env:AUTH_SECRET='<PASTE_YOUR_SECRET>'
$env:AUTH_COOKIE_SECURE='true'
$env:AUTH_COOKIE_SAMESITE='lax'
$env:CORS_ORIGINS='https://<random>.trycloudflare.com'   # exact URL from step 1
$env:TRUSTED_PROXY_IPS='127.0.0.1,::1'
$env:BACKEND_HOST='127.0.0.1'
$env:BACKEND_PORT='8000'
$env:AUTH_DB_PATH='C:\ChattraderData\auth.sqlite3'
$env:USER_DATA_ROOT='C:\ChattraderData\users'
$env:PAPER_TRADING_DB_PATH='C:\ChattraderData\legacy-paper.sqlite3'
$env:DEMO_SIMULATION_DB_PATH='C:\ChattraderData\legacy-demo.sqlite3'

Set-Location 'C:\path\to\chattrader\Python-Chart-Analysis-Bot\backend'
.\.venv\Scripts\python.exe run_production.py
```

`CORS_ORIGINS` must be the exact public HTTPS origin. Because the site is same-origin, requests do
not trigger CORS, but production startup requires at least one valid HTTPS origin.

### 3) Start Caddy (loopback static + API proxy)

```powershell
$env:CHATTRADER_LOCAL_PORT='8080'
$env:CHATTRADER_BIND='127.0.0.1'
$env:CHATTRADER_FRONTEND_ROOT='C:\path\to\chattrader\Python-Chart-Analysis-Bot\frontend'
$env:CHATTRADER_BACKEND='127.0.0.1:8000'

Set-Location 'C:\path\to\chattrader\Python-Chart-Analysis-Bot'
C:\ChattraderHost\caddy.exe run --config deploy\Caddyfile.tunnel --adapter caddyfile
```

The site is **hostless** (`:8080`) with `bind 127.0.0.1`, so it accepts any `Host` header (the tunnel
sends the public `*.trycloudflare.com` host) while remaining reachable only from loopback. A
host-named site such as `127.0.0.1:8080` would answer tunnel requests with an empty `200`/404.

### 4) Verify from outside

```powershell
curl.exe -fsS https://<random>.trycloudflare.com/api/health
curl.exe -fsSI https://<random>.trycloudflare.com/
```

Expected: JSON `{"status":"ok",...}` and `200` HTML. Confirm the live chart (WebSocket) in a
browser; Quick Tunnel forwards WebSocket upgrades.

## Stop

Close the three PowerShell windows (Caddy, backend, cloudflared) or press `Ctrl+C` in each. The
public URL dies immediately. The backend logs a graceful shutdown (Bot stopped, Demo paused;
accounts are not reset).

## Persistent database with Neon (optional)

Yes, Neon Free can back this. It needs no card. Use a **new, dedicated Neon project** so this trial
never touches any existing database; the app creates the schema idempotently on first connect. Set:

```powershell
$env:DATABASE_URL='postgresql://USER:PASSWORD@HOST-POOLER/DBNAME?sslmode=require'
$env:DATABASE_SCHEMA='chattrader'
```

and `pip install -r backend\requirements-postgres.txt` first. With `DATABASE_URL` set, the four
SQLite paths are ignored. Startup validates that a remote URL uses `sslmode=require` (or stronger).

## What this runbook intentionally does NOT do

It opens no firewall ports, creates no tunnel, publishes nothing, changes no DNS, connects to no
production database, and generates/handles no real secret until **you** run it.
