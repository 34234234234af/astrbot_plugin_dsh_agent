# Register the logon task that runs dsh_agent_keeper.js (hidden, no console).
# Prerequisite: ~/.ssh/config has a `Host astrbot` entry (HostName/User/IdentityFile).
#
# Behavior: while DSH (DeepSeek Harness.exe) is running, the keeper keeps the
# bridge and reverse SSH tunnel alive; when DSH closes it stops both, and when
# DSH opens again it starts them. Nothing runs while DSH is closed, and there
# are no periodic console flashes (the keeper runs hidden via wscript;
# bridge/tunnel children are spawned with windowsHide).
#
# The old DshBridge / DshTunnel / DshWatchdog tasks are removed.
$root = $PSScriptRoot
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$settings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
  -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew -StartWhenAvailable `
  -RestartCount 999 -RestartInterval (New-TimeSpan -Minutes 1)

foreach ($old in 'DshBridge', 'DshTunnel', 'DshWatchdog') {
  Unregister-ScheduledTask -TaskName $old -Confirm:$false -ErrorAction SilentlyContinue
}

$bat = Join-Path $root 'run_keeper.bat'
$arg = '//B //Nologo "' + (Join-Path $root 'launch_hidden.vbs') + '" "' + $bat + '"'
$action = New-ScheduledTaskAction -Execute 'C:\Windows\System32\wscript.exe' -Argument $arg -WorkingDirectory $root
Register-ScheduledTask -TaskName 'DshKeeper' -Action $action -Trigger $trigger `
  -Settings $settings -User $env:USERNAME -RunLevel Limited -Force | Out-Null

Start-ScheduledTask -TaskName 'DshKeeper'
Write-Host 'DshKeeper registered (hidden, tied to DSH lifecycle) and started.'
