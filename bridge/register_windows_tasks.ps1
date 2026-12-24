# Register the Windows scheduled tasks that keep the DSH bridge and the
# reverse SSH tunnel alive across logons. Run once as the logged-in user.
# Prerequisite: ~/.ssh/config has a `Host astrbot` entry (HostName/User/IdentityFile).
#
# Both tasks run through launch_hidden.ps1 (PowerShell -WindowStyle Hidden),
# so no console window is visible for anyone to close, and both .bat files
# restart their process automatically when it exits. Task Scheduler also
# retries a failed task every minute.
$root = $PSScriptRoot
$ps = 'C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe'
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable `
  -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)

foreach ($pair in @(@('DshBridge', 'run_bridge.bat'), @('DshTunnel', 'tunnel_124.bat'))) {
  $task = $pair[0]
  $bat = Join-Path $root $pair[1]
  $arg = "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File `"$root\launch_hidden.ps1`" -Target `"$bat`""
  $action = New-ScheduledTaskAction -Execute $ps -Argument $arg -WorkingDirectory $root
  Register-ScheduledTask -TaskName $task -Action $action -Trigger $trigger `
    -Settings $settings -User $env:USERNAME -RunLevel Limited -Force | Out-Null
}

Start-ScheduledTask -TaskName 'DshBridge'
Start-ScheduledTask -TaskName 'DshTunnel'
Write-Host 'DshBridge and DshTunnel registered (hidden, auto-restart) and started.'
