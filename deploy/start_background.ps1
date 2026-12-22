# Run ONCE on the VPS in PowerShell:  .\deploy\start_background.ps1
# Starts Desk and Caddy as scheduled tasks with no visible window. Closing any
# PowerShell window will no longer stop them. They also start at every logon.
# Stops anything already on ports 80, 443 and 8765 first, so there is no clash.
$ErrorActionPreference = "Continue"

# 1) Stop the manual copies (only what listens on these three ports).
Get-NetTCPConnection -LocalPort 80,443,8765 -State Listen -ErrorAction SilentlyContinue |
    Select-Object -ExpandProperty OwningProcess -Unique |
    ForEach-Object { Stop-Process -Id $_ -Force -ErrorAction SilentlyContinue }
Start-Sleep -Seconds 2

# 2) Desk: hidden PowerShell that runs the app from C:\Desk.
$deskCmd = "Set-Location C:\Desk; & C:\Desk\.venv\Scripts\python.exe -m uvicorn desk.app:app " +
           "--host 127.0.0.1 --port 8765 --no-access-log --app-dir C:\Desk"
$deskAction = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -Command `"$deskCmd`""

# 3) Caddy: hidden PowerShell that runs the HTTPS proxy.
$caddyCmd = "& C:\Caddy\caddy.exe run --config C:\Caddy\Caddyfile"
$caddyAction = New-ScheduledTaskAction -Execute "powershell.exe" `
    -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -Command `"$caddyCmd`""

$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Days 365) -StartWhenAvailable -AllowStartIfOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest

Register-ScheduledTask -TaskName "DeskServer" -Action $deskAction -Trigger $trigger `
    -Settings $settings -Principal $principal -Force | Out-Null
Register-ScheduledTask -TaskName "CaddyServer" -Action $caddyAction -Trigger $trigger `
    -Settings $settings -Principal $principal -Force | Out-Null

Start-ScheduledTask -TaskName "CaddyServer"
Start-ScheduledTask -TaskName "DeskServer"
Start-Sleep -Seconds 8

$ok = $true
foreach ($p in 443, 8765) {
    $listening = Get-NetTCPConnection -LocalPort $p -State Listen -ErrorAction SilentlyContinue
    Write-Host ("port {0}: {1}" -f $p, $(if ($listening) { "running" } else { "NOT running" }))
    if (-not $listening) { $ok = $false }
}
if ($ok) { Write-Host "Desk and Caddy are running in the background. You can close this window." }
else { Write-Host "Something did not start. Check Task Scheduler for DeskServer and CaddyServer." }
