# Register the Windows scheduled tasks that keep the DSH bridge and the
# reverse SSH tunnel alive across logons. Run once as the logged-in user.
# Prerequisite: ~/.ssh/config has a `Host astrbot` entry (HostName/User/IdentityFile).
$root = $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable

$bridge = New-ScheduledTaskAction -Execute 'C:\Windows\System32\cmd.exe' `
  -Argument ('/c "' + $root + '\run_bridge.bat"') -WorkingDirectory $root
Register-ScheduledTask -TaskName 'DshBridge' -Action $bridge -Trigger $trigger `
  -Settings $settings -User $env:USERNAME -RunLevel Limited -Force | Out-Null

$tunnel = New-ScheduledTaskAction -Execute 'C:\Windows\System32\cmd.exe' `
  -Argument ('/c "' + $root + '\tunnel_124.bat"') -WorkingDirectory $root
Register-ScheduledTask -TaskName 'DshTunnel' -Action $tunnel -Trigger $trigger `
  -Settings $settings -User $env:USERNAME -RunLevel Limited -Force | Out-Null

Start-ScheduledTask -TaskName 'DshBridge'
Start-ScheduledTask -TaskName 'DshTunnel'
Write-Host 'DshBridge and DshTunnel registered and started.'
