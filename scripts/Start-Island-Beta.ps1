<#
.SYNOPSIS
    Launches OnionMint Island Open Beta (100% local Windows 11 desktop agent + Split-Brain Vision).

.EXAMPLE
    # Single-PC local mode (auto-discovers localhost :11492 / :11491)
    powershell -ExecutionPolicy Bypass -File .\scripts\Start-Island-Beta.ps1

.EXAMPLE
    # 2-Device Split-Brain mode (Desktop Planner + Laptop Live-Screen Vision GPU)
    powershell -ExecutionPolicy Bypass -File .\scripts\Start-Island-Beta.ps1 `
        -PlannerUrl "http://127.0.0.1:11492" `
        -VisionUrl "http://192.168.1.50:11491"
#>
param(
    [string]$PlannerUrl = "http://127.0.0.1:11492",
    [string]$VisionUrl = "",
    [string]$LanPeers = "",
    [int]$DaemonPort = 17443,
    [int]$HookPort = 17442,
    [switch]$NoUi
)

$ErrorActionPreference = "Stop"
$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path

# 1. Ensure local Python venv + httpx
$VenvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    Write-Host "[OnionMint Beta] Creating local Python venv + installing httpx..." -ForegroundColor Cyan
    $pyCmd = Get-Command py -ErrorAction SilentlyContinue
    if ($pyCmd) {
        & $pyCmd.Source -3 -m venv (Join-Path $RepoRoot ".venv")
    } else {
        python -m venv (Join-Path $RepoRoot ".venv")
    }
    if ($LASTEXITCODE -ne 0) { throw "Failed to create Python virtual environment." }
    & $VenvPy -m pip install --quiet --upgrade httpx
    if ($LASTEXITCODE -ne 0) { throw "Failed to install httpx into .venv." }
}

# 2. Configure 100% local / LAN Split-Brain environment (loopback-only daemon by default)
$env:PYTHONPATH = $RepoRoot
$env:ONIONMINT_ALLOW_DIRECT_CUDA = "1"
$env:ONIONMINT_DAEMON_HOST = "127.0.0.1"
if ($PlannerUrl) { $env:ONIONMINT_DIRECT_LLM_URL = $PlannerUrl.TrimEnd("/") }
if ($VisionUrl) { $env:ONIONMINT_VISION_LLM_URL = $VisionUrl.TrimEnd("/") }
if ($LanPeers) { $env:ONIONMINT_LAN_PEERS = $LanPeers }

# 3. Stop any stale Copilot daemon on the same port and launch a fresh warm daemon
try {
    curl.exe -s -X POST "http://127.0.0.1:$DaemonPort/shutdown" | Out-Null
    Start-Sleep -Milliseconds 350
} catch {}

Write-Host "[OnionMint Beta] Starting warm local Copilot daemon on 127.0.0.1:$DaemonPort..." -ForegroundColor Cyan
Start-Process -FilePath $VenvPy `
    -ArgumentList @("-m", "onionmint.copilot_agent.daemon", "--host", "127.0.0.1", "--port", "$DaemonPort", "--hook-port", "$HookPort") `
    -WorkingDirectory $RepoRoot `
    -WindowStyle Hidden

# 4. Launch OnionMint Island desktop binary (if built or placed in dist/)
if (-not $NoUi) {
    $islandCandidates = @(
        (Join-Path $RepoRoot "dist\OnionMintIsland.exe"),
        (Join-Path $RepoRoot "island\src-tauri\target\release\onionmint-island.exe"),
        (Join-Path $RepoRoot "onionmint-island.exe")
    )
    $IslandExe = $islandCandidates | Where-Object { Test-Path $_ } | Select-Object -First 1
    if ($IslandExe) {
        Get-Process -Name "onionmint-island" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue
        Start-Sleep -Milliseconds 250
        Write-Host "[OnionMint Beta] Launching OnionMint Island ($IslandExe)..." -ForegroundColor Green
        Start-Process -FilePath $IslandExe -WorkingDirectory $RepoRoot
    } else {
        Write-Host "[OnionMint Beta] Island .exe not built yet. Build it once with:" -ForegroundColor Yellow
        Write-Host "    cd `"$RepoRoot\island`"; npm ci; npx tauri build --no-bundle" -ForegroundColor Yellow
    }
}

# 5. Wait for warm daemon health & report discovered local/Split-Brain GPUs
Write-Host "[OnionMint Beta] Checking local Split-Brain endpoints..." -ForegroundColor Cyan
$health = $null
for ($i = 0; $i -lt 25; $i++) {
    Start-Sleep -Milliseconds 500
    try {
        $raw = curl.exe -s "http://127.0.0.1:$DaemonPort/health"
        if ($raw) {
            $parsed = $raw | ConvertFrom-Json
            if ($parsed.ok -and -not $parsed.initializing) {
                $health = $parsed
                break
            }
        }
    } catch {}
}

if ($health) {
    Write-Host "[OnionMint Beta] READY (100% Local)" -ForegroundColor Green
    Write-Host "  Planner (System 2) : $($health.planner_url) ($($health.planner_model))"
    Write-Host "  Precision Vision   : $($health.vision_url) ($($health.vision_model), available=$($health.vision_available))"
    Write-Host "  Live-Screen Eyes   : $($health.reflex_url) ($($health.reflex_model))"
} else {
    Write-Host "[OnionMint Beta] Daemon is still initializing — check http://127.0.0.1:$DaemonPort/health" -ForegroundColor Yellow
}
