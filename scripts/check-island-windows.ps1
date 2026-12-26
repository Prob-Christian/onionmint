# Run from a Developer PowerShell for VS 2022. Use a separate working copy.
[CmdletBinding()]
param([switch]$Package)
$ErrorActionPreference = 'Stop'
if ($env:OS -ne 'Windows_NT') { throw 'This check requires Windows.' }
$root = Split-Path -Parent $PSScriptRoot
$work = Join-Path ([IO.Path]::GetTempPath()) ("IslandChecks-" + [guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $work | Out-Null
function Assert-IslandExit([string] $stage) {
    if ($LASTEXITCODE -ne 0) { throw "$stage failed ($LASTEXITCODE)." }
}
Push-Location $root
try {
    & .\scripts\build-tray-exe.ps1
    # Render with synthetic data and assert control geometry before starting any real workers.
    $shots = Join-Path $work 'screens'
    $arguments = '--render-preview "' + $shots + '"'
    $render = Start-Process -FilePath (Join-Path $root 'dist\OnionMintTray.exe') -ArgumentList $arguments -Wait -PassThru
    if ($render.ExitCode -ne 0) { throw 'Tray layout or preview validation failed.' }
    foreach ($tab in @('onboarding','overview_standby','overview_active','copilot','proxy','settings','models','storage')) {
        if (-not (Test-Path -LiteralPath (Join-Path $shots ("tray_" + $tab + ".png")))) {
            throw "Missing preview for $tab"
        }
    }
    $src = Get-Content -LiteralPath '.\tray\OnionMintTray.cs' -Raw -Encoding UTF8
    $section = [regex]::Match($src,'(?s)// BEGIN IslandPolicy(.*?)// END IslandPolicy')
    if (-not $section.Success) { throw 'Missing Island policy.' }
    $policy = Join-Path $work 'Policy.cs'
    $exe = Join-Path $work 'PolicyChecks.exe'
    Set-Content -LiteralPath $policy -Encoding UTF8 -Value ('using System; using System.Text.RegularExpressions;' + $section.Groups[1].Value)
    $compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
    if (-not (Test-Path $compiler)) { $compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework\v4.0.30319\csc.exe' }
    & $compiler /nologo "/out:$exe" $policy .\tests\IslandPolicyChecks.cs
    Assert-IslandExit 'Policy compilation'
    & $exe
    Assert-IslandExit 'Policy checks'
    & python .\tests\island_tray_smoke.py
    Assert-IslandExit 'Tray clarification hook'
    $fixture = Join-Path $work 'IslandProxyFixture.exe'
    & $compiler /nologo "/out:$fixture" .\tests\IslandProxyFixture.cs
    Assert-IslandExit 'Proxy fixture compilation'
    & python .\tests\island_proxy_loopback.py --fixture $fixture
    Assert-IslandExit 'Proxy loopback suite'
    & $compiler /nologo /target:winexe /out:dist\IslandWindowsCheck.exe /r:dist\OnionMintTray.exe /r:System.Windows.Forms.dll /r:System.Drawing.dll /r:System.Web.Extensions.dll .\tests\IslandWindowsCheck.cs
    Assert-IslandExit 'Windows check utility'
    $logic = Start-Process -FilePath (Join-Path $root 'dist\IslandWindowsCheck.exe') -ArgumentList '--logic-check' -Wait -PassThru
    if ($logic.ExitCode -ne 0) { throw 'Windows check utility did not load the Tray engine.' }
    Set-Location .\island
    & npm.cmd ci --no-audit --no-fund
    Assert-IslandExit 'Dependency installation'
    & npm.cmd run build
    Assert-IslandExit 'Frontend build'
    & cargo test --locked --manifest-path .\src-tauri\Cargo.toml --lib
    Assert-IslandExit 'Rust tests'
    & cargo build --locked --manifest-path .\src-tauri\Cargo.toml --example listening-check --features tauri/custom-protocol
    Assert-IslandExit 'Standalone listening check'
    if ($Package) {
        & npm.cmd run tauri -- build --bundles nsis
        Assert-IslandExit 'Windows NSIS build'
        Write-Host 'Check the NSIS bundle path in the build output above. No installer was launched.'
    }
    Write-Host 'Automated checks passed. Run the desktop checklist in README-Island.md before release.'
} finally {
    Pop-Location
    if (Test-Path -LiteralPath $work) { Remove-Item -LiteralPath $work -Recurse -Force }
}
