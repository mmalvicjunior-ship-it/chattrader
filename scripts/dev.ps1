#requires -Version 5.1
<#
.SYNOPSIS
    Start the Chattrader backend and frontend together with startup validation.

.DESCRIPTION
    - Reuses an already-running compatible server instead of starting a duplicate.
    - Refuses to trust a process that is listening but missing current API routes or
      provider-registry fields (the cause of the "provider directory unavailable"
      incident: a stale process served old code while the frontend was current).
    - Prints the frontend URL, backend URL, health, database location, and provider
      registry summary.
    - Never writes or overwrites .env. Uses PAPER_TRADING_DB_PATH if already set.

.PARAMETER DatabasePath
    Use an isolated paper-trading database for this launch (recommended for QA).
    Relative paths resolve from the backend folder, matching the backend itself.

.PARAMETER Reload
    Enable uvicorn --reload. watchfiles is installed by requirements.txt.

.EXAMPLE
    .\scripts\dev.ps1

.EXAMPLE
    .\scripts\dev.ps1 -DatabasePath "$env:TEMP\chattrader-qa.sqlite3"
#>
[CmdletBinding()]
param(
    [int]$BackendPort = 8000,
    [int]$FrontendPort = 5173,
    [string]$DatabasePath = "",
    [switch]$Reload
)

$ErrorActionPreference = "Stop"

$root = Split-Path -Parent $PSScriptRoot
$backendDir = Join-Path $root "backend"
$frontendDir = Join-Path $root "frontend"
$venvPython = Join-Path $backendDir ".venv\Scripts\python.exe"
$backendUrl = "http://127.0.0.1:$BackendPort"
$frontendUrl = "http://localhost:$FrontendPort"
$backendLogDir = Join-Path $backendDir "logs"
$frontendLogDir = Join-Path $frontendDir "logs"

function Get-Listener {
    param([int]$Port)
    Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue |
        Select-Object -First 1
}

function Wait-Until {
    param(
        [scriptblock]$Condition,
        [int]$TimeoutSeconds,
        [string]$Label
    )
    $deadline = (Get-Date).AddSeconds($TimeoutSeconds)
    while ((Get-Date) -lt $deadline) {
        try {
            if (& $Condition) { return $true }
        } catch {
            # Keep polling until the deadline; the caller reports the failure.
        }
        Start-Sleep -Milliseconds 500
    }
    Write-Host "Timed out waiting for $Label." -ForegroundColor Red
    return $false
}

function Get-Json {
    param([string]$Url)
    $response = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 8
    return ($response.Content | ConvertFrom-Json)
}

function Get-BackendReport {
    param([string]$BaseUrl)
    $health = Get-Json "$BaseUrl/api/health"
    $providers = Get-Json "$BaseUrl/api/providers"

    $catalog = $null
    $catalogError = $null
    try {
        $catalog = Get-Json "$BaseUrl/api/market/catalog"
    } catch {
        $catalogError = $_.Exception.Message
    }

    $implemented = @($providers.providers | Where-Object {
        $_.PSObject.Properties.Name -contains "implemented" -and $_.implemented -eq $true
    })
    $live = @($implemented | Where-Object {
        $_.capabilities -and $_.capabilities.live_ticks -eq $true
    })
    $schemaOk = ($implemented.Count -gt 0)
    $catalogOk = ($null -ne $catalog)

    return [pscustomobject]@{
        Health          = $health
        Providers       = $providers
        Catalog         = $catalog
        CatalogError    = $catalogError
        SchemaOk        = $schemaOk
        CatalogOk       = $catalogOk
        Implemented     = $implemented
        LiveCapable     = $live
        MarketCount     = if ($catalog) { @($catalog.markets).Count } else { 0 }
        ProviderCount   = if ($catalog) { $catalog.provider_count } else { 0 }
        Compatible      = ($schemaOk -and $catalogOk)
    }
}


function Get-FrontendReport {
    param([string]$BaseUrl)
    $response = Invoke-WebRequest -Uri $BaseUrl -UseBasicParsing -TimeoutSec 8
    $html = $response.Content
    $meta = [regex]::Match($html, '<meta name="chattrader-api-base" content="([^"]*)"')
    $configured = if ($meta.Success) { $meta.Groups[1].Value } else { "" }
    $unconfigured = [string]::IsNullOrWhiteSpace($configured) -or $configured -eq "__CHATTRADER_API_BASE_URL__"
    return [pscustomobject]@{
        ApiBase    = $configured
        PreviewOff = (-not $unconfigured)
    }
}


function Resolve-DatabasePath {
    $configured = $env:PAPER_TRADING_DB_PATH
    if (-not [string]::IsNullOrWhiteSpace($DatabasePath)) {
        if (-not [string]::IsNullOrWhiteSpace($configured)) {
            Write-Host "Both -DatabasePath and PAPER_TRADING_DB_PATH are set; -DatabasePath wins for this launch." -ForegroundColor Yellow
        }
        $configured = $DatabasePath
        $source = "-DatabasePath"
    } elseif (-not [string]::IsNullOrWhiteSpace($configured)) {
        $source = "PAPER_TRADING_DB_PATH"
    } else {
        return [pscustomobject]@{
            Path   = (Join-Path $backendDir "data\paper_trading.sqlite3")
            Source = "default"
        }
    }

    if ([System.IO.Path]::IsPathRooted($configured)) {
        $resolved = $configured
    } else {
        $resolved = Join-Path $backendDir $configured
    }
    return [pscustomobject]@{ Path = $resolved; Source = $source }
}

if (-not (Test-Path $venvPython)) {
    throw "Backend virtual environment not found at $venvPython. Follow the README setup steps first."
}
if (-not (Test-Path (Join-Path $frontendDir "server.mjs"))) {
    throw "Frontend server not found at $frontendDir\server.mjs."
}
$nodeCommand = Get-Command node -ErrorAction SilentlyContinue
if (-not $nodeCommand) {
    throw "Node.js was not found on PATH. Install Node.js 18+ to run the frontend."
}

$db = Resolve-DatabasePath

# ---- Backend -------------------------------------------------------------
$backendListener = Get-Listener $BackendPort
$backendStarted = $false
if ($backendListener) {
    Write-Host "Backend port $BackendPort is already in use; checking the running API..." -ForegroundColor Cyan
    $existing = $null
    try {
        $existing = Get-BackendReport $backendUrl
    } catch {
        throw "Port $BackendPort is listening but /api/health is not answering. Stop PID $($backendListener.OwningProcess) and rerun."
    }
    if (-not $existing.Compatible) {
        $missing = @()
        if (-not $existing.SchemaOk) { $missing += "/api/providers lacks implemented/supported_symbols" }
        if (-not $existing.CatalogOk) { $missing += "/api/market/catalog unavailable ($($existing.CatalogError))" }
        throw @"
A process is listening on port $BackendPort but is NOT running the current backend
($($missing -join '; ')).
This is the stale-server condition that makes the provider directory look unavailable.
Stop the owning process (PID $($backendListener.OwningProcess)) and rerun this script.
No duplicate server was started.
"@
    }
    Write-Host "Reusing the compatible backend already running on port $BackendPort." -ForegroundColor Green
} else {
    if (-not (Test-Path $backendLogDir)) { New-Item -ItemType Directory -Path $backendLogDir | Out-Null }
    $backendOut = Join-Path $backendLogDir "backend.out.log"
    $backendErr = Join-Path $backendLogDir "backend.err.log"

    if (-not [string]::IsNullOrWhiteSpace($DatabasePath)) {
        $env:PAPER_TRADING_DB_PATH = $DatabasePath
    }

    $uvicornArgs = @("-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", "$BackendPort")
    if ($Reload) { $uvicornArgs += "--reload" }

    Write-Host "Starting backend on $backendUrl ..." -ForegroundColor Cyan
    $backendProcess = Start-Process -FilePath $venvPython -ArgumentList $uvicornArgs `
        -WorkingDirectory $backendDir -RedirectStandardOutput $backendOut `
        -RedirectStandardError $backendErr -WindowStyle Hidden -PassThru
    $backendStarted = $true

    $ready = Wait-Until -TimeoutSeconds 40 -Label "backend health" -Condition {
        (Get-Json "$backendUrl/api/health").status -eq "ok"
    }
    if (-not $ready) {
        Write-Host "Backend did not become healthy. Last error log lines:" -ForegroundColor Red
        if (Test-Path $backendErr) { Get-Content $backendErr -Tail 25 }
        throw "Backend startup failed (PID $($backendProcess.Id))."
    }
}

$backendReport = Get-BackendReport $backendUrl
if (-not $backendReport.Compatible) {
    throw "Backend started but does not expose the current provider registry/catalog routes. Check $backendLogDir."
}

# ---- Frontend ------------------------------------------------------------
$frontendListener = Get-Listener $FrontendPort
if ($frontendListener) {
    Write-Host "Frontend port $FrontendPort is already in use; checking the running frontend..." -ForegroundColor Cyan
    $frontendReport = $null
    try {
        $frontendReport = Get-FrontendReport -BaseUrl "http://127.0.0.1:$FrontendPort"
    } catch {
        throw "Port $FrontendPort is listening but the frontend did not answer. Stop PID $($frontendListener.OwningProcess) and rerun this script."
    }
    if (-not $frontendReport.PreviewOff) {
        throw @"
A process is listening on port $FrontendPort but is serving the public DEMO PREVIEW instead of the local Chattrader frontend.
Stop the owning process (PID $($frontendListener.OwningProcess)) and rerun this script.
No duplicate server was started.
"@
    }
    Write-Host "Reusing the local frontend already running on port $FrontendPort." -ForegroundColor Green
} else {
    if (-not (Test-Path $frontendLogDir)) { New-Item -ItemType Directory -Path $frontendLogDir | Out-Null }
    $frontendOut = Join-Path $frontendLogDir "frontend.out.log"
    $frontendErr = Join-Path $frontendLogDir "frontend.err.log"

    $env:FRONTEND_HOST = "127.0.0.1"
    $env:FRONTEND_PORT = "$FrontendPort"
    Write-Host "Starting frontend on http://127.0.0.1:$FrontendPort ..." -ForegroundColor Cyan
    Start-Process -FilePath $nodeCommand.Source -ArgumentList "server.mjs" `
        -WorkingDirectory $frontendDir -RedirectStandardOutput $frontendOut `
        -RedirectStandardError $frontendErr -WindowStyle Hidden | Out-Null

    $frontendReady = Wait-Until -TimeoutSeconds 20 -Label "frontend" -Condition {
        (Invoke-WebRequest "http://127.0.0.1:$FrontendPort/" -UseBasicParsing -TimeoutSec 3).StatusCode -eq 200
    }
    if (-not $frontendReady) {
        if (Test-Path $frontendErr) { Get-Content $frontendErr -Tail 25 }
        throw "Frontend startup failed on port $FrontendPort."
    }
}

# ---- Summary -------------------------------------------------------------
$providerSummary = ($backendReport.Implemented | ForEach-Object { $_.id }) -join ", "
$liveSummary = ($backendReport.LiveCapable | ForEach-Object { $_.id }) -join ", "
$dbExists = Test-Path $db.Path
$backendLabel = if ($backendStarted) { "started" } else { "already running" }

Write-Host ""
Write-Host "Chattrader is ready" -ForegroundColor Green
Write-Host "  Frontend : $frontendUrl"
Write-Host "  Backend  : $backendUrl  ($backendLabel, health=$($backendReport.Health.status), v$($backendReport.Health.version))"
Write-Host "  Database : $($db.Path)  [$($db.Source); $(if ($dbExists) { 'existing' } else { 'will be created' })]"
Write-Host "  Registry : $($backendReport.Implemented.Count) implemented ($providerSummary)"
Write-Host "             $($backendReport.LiveCapable.Count) live-capable ($liveSummary)"
Write-Host "  Catalog  : $($backendReport.MarketCount) instruments across $($backendReport.ProviderCount) providers"
Write-Host ""
Write-Host "Open $frontendUrl in your browser. Press Ctrl+C only stops this launcher;"
Write-Host "the spawned servers keep running. Logs: backend\logs, frontend\logs."
if ($BackendPort -ne 8000) {
    Write-Host "Note: the frontend defaults to http://127.0.0.1:8000. To use port $BackendPort, set window.CHART_APP_API_BASE_URL before the frontend modules load." -ForegroundColor Yellow
}
