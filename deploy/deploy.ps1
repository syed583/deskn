# Run on the VPS in PowerShell:  .\deploy\deploy.ps1
# Pulls the latest code, updates packages, restarts Desk, checks the health endpoint.
# Stops if there are local changes, so nothing is overwritten.
param([string]$Branch = "feature/desk-local")
$ErrorActionPreference = "Stop"
Set-Location C:\Desk

$dirty = git status --porcelain
if ($dirty) {
    Write-Host "Local changes found. Nothing was changed. Check these first:"
    $dirty
    exit 1
}

git fetch origin
git checkout $Branch
git pull --ff-only origin $Branch
& .\.venv\Scripts\python.exe -m pip install -q -r requirements.txt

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
