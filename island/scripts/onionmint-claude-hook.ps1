# OnionMint Dynamic Island — Local Claude Code / Terminal Hook Bridge (Windows PowerShell)
# Sends live agent steps & blocking Allow [Y] / Deny [N] permission approvals to http://127.0.0.1:17442
param(
    [Parameter(Mandatory=$true)][ValidateSet("step","permission","done")] [string]$Mode,
    [string]$Project = (Split-Path -Leaf (Get-Location)),
    [string]$Agent = "Claude Code",
    [string]$Title = "",
    [string]$Command = "",
    [int]$Step = 1,
    [int]$Total = 4
)

$base = "http://127.0.0.1:17442"
try {
    if ($Mode -eq "step") {
        $body = @{ project = $Project; agent = $Agent; step = $Step; total = $Total; title = $Title; status = "running" } | ConvertTo-Json -Compress
        Invoke-RestMethod -Method Post -Uri "$base/hook/step" -ContentType "application/json" -Body $body -TimeoutSec 3 | Out-Null
    } elseif ($Mode -eq "permission") {
        $body = @{ id = [guid]::NewGuid().ToString(); project = $Project; agent = $Agent; command = $Command } | ConvertTo-Json -Compress
        $res = Invoke-RestMethod -Method Post -Uri "$base/hook/permission" -ContentType "application/json" -Body $body -TimeoutSec 120
        Write-Output ($res | ConvertTo-Json -Compress)
        if ($res.decision -eq "deny") { exit 2 }
    } elseif ($Mode -eq "done") {
        $body = @{ project = $Project; agent = $Agent; summary = $Title; last_command = $Command } | ConvertTo-Json -Compress
        Invoke-RestMethod -Method Post -Uri "$base/hook/done" -ContentType "application/json" -Body $body -TimeoutSec 3 | Out-Null
    }
} catch {
    # Fail open cleanly if Island is not running
    exit 0
}
