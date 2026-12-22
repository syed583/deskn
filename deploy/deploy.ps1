# Run on the VPS in PowerShell:  .\deploy\deploy.ps1
# Pulls the latest code, updates packages, restarts Desk, checks the health endpoint.
# Stops if there are local changes, so nothing is overwritten.
param([string]$Branch = "feature/desk-local")
# git prints progress and notes on stderr; that is not a failure, so checks use $LASTEXITCODE.
$ErrorActionPreference = "Continue"
Set-Location C:\Desk

$dirty = git status --porcelain
if ($dirty) {
    Write-Host "Local changes found. Nothing was changed. Check these first:"
    $dirty
    exit 1
}

git fetch origin 2>&1 | Out-Null
if ((git rev-parse --abbrev-ref HEAD) -ne $Branch) { git checkout $Branch 2>&1 | Out-Null }
git pull --ff-only origin $Branch 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { Write-Host "git pull failed. Nothing was restarted."; exit 1 }
& .\.venv\Scripts\python.exe -m pip install -q -r requirements.txt
if ($LASTEXITCODE -ne 0) { Write-Host "Package install failed. Nothing was restarted."; exit 1 }

# Stop whatever is serving port 8765 (Desk only), then start it again.
Get-NetTCPConnection -LocalPort 8765 -State Listen -ErrorAction SilentlyContinue |
    ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2
Start-Process -FilePath "C:\Desk\run_desk.bat" -WorkingDirectory "C:\Desk"

for ($i = 0; $i -lt 20; $i++) {
    Start-Sleep -Seconds 2
    try {
        $h = Invoke-RestMethod -Uri "http://127.0.0.1:8765/api/health" -TimeoutSec 3
        Write-Host "Desk is up: mode=$($h.mode) odin_connected=$($h.odin_connected)"
        exit 0
    } catch { }
}
Write-Host "Desk did not answer on port 8765. Check the Desk window for errors."
exit 1
