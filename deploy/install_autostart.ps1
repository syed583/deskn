# Run once on the VPS in PowerShell:  .\deploy\install_autostart.ps1
# Starts Desk when this Windows user logs in, and restarts it if it stops.
# Desk runs in your logged-in desktop session, the same as ODIN, so it needs
# automatic logon after a reboot if you want it back without anyone signing in.
$task = "DeskServer"
$action = New-ScheduledTaskAction -Execute "C:\Desk\run_desk.bat" -WorkingDirectory "C:\Desk"
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1) `
    -ExecutionTimeLimit (New-TimeSpan -Days 365) -StartWhenAvailable -AllowStartIfOnBatteries
Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger -Settings $settings `
    -RunLevel Highest -Force | Out-Null
Write-Host "Task '$task' installed. Start it now with: Start-ScheduledTask -TaskName $task"
