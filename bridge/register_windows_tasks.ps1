# Register the Windows scheduled tasks that keep the DSH bridge and the
# reverse SSH tunnel alive. Run once as the logged-in user.
# Prerequisite: ~/.ssh/config has a `Host astrbot` entry (HostName/User/IdentityFile).
#
# Bridge and tunnel run through launch_hidden.vbs (WScript hidden window), so
# no console window is visible for anyone to close, and both .bat files
# restart their process automatically when it exits. A separate watchdog task
# (every minute) checks http://127.0.0.1:8787/health locally and from the
# AstrBot host, and restarts the bridge/tunnel if either is down.
$root = $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable `
  -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)

foreach ($pair in @(@('DshBridge', 'run_bridge.bat'), @('DshTunnel', 'tunnel_124.bat'))) {
  $task = $pair[0]
  $bat = Join-Path $root $pair[1]
  $arg = '//B //Nologo "' + (Join-Path $root 'launch_hidden.vbs') + '" "' + $bat + '"'
  $action = New-ScheduledTaskAction -Execute 'C:\Windows\System32\wscript.exe' -Argument $arg -WorkingDirectory $root
  Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger `
    -Settings $settings -User $env:USERNAME -RunLevel Limited -Force | Out-Null
}

$watchTrigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
  -RepetitionInterval (New-TimeSpan -Minutes 1) -RepetitionDuration (New-TimeSpan -Days 3650)
$watchSettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit (New-TimeSpan -Minutes 2) -MultipleInstances IgnoreNew -StartWhenAvailable
$watchAction = New-ScheduledTaskAction -Execute 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe' `
  -Argument "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$root\watchdog.ps1`"" -WorkingDirectory $root
Register-ScheduledTask -TaskName 'DshWatchdog' -Action $watchAction -Trigger $watchTrigger `
  -Settings $watchSettings -User $env:USERNAME -RunLevel Limited -Force | Out-Null

Start-ScheduledTask -TaskName 'DshBridge'
Start-ScheduledTask -TaskName 'DshTunnel'
Write-Host 'DshBridge, DshTunnel (hidden, auto-restart) and DshWatchdog registered and started.'
