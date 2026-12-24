# Health watchdog for the DSH bridge (local) and the reverse SSH tunnel (AstrBot host).
# Started every minute by the DshWatchdog scheduled task; restarts whatever is down.
$root = $PSScriptRoot
$log = Join-Path $root '.runtime\watchdog.log'
function Write-Log($m) {
  Add-Content -LiteralPath $log -Value ("[{0}] {1}" -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $m) -Encoding UTF8
}
function Test-BridgeLocal {
  try {
    $r = Invoke-WebRequest -Uri 'http://127.0.0.1:8787/health' -TimeoutSec 4 -UseBasicParsing
    return $r.StatusCode -eq 200
  } catch { return $false }
}
function Test-BridgeRemote {
  try {
    $o = & ssh -o BatchMode=yes -o ConnectTimeout=6 astrbot "curl -sS -m 4 http://127.0.0.1:8787/health" 2>$null
    return ($o -match '"ok":true')
  } catch { return $false }
}
function Restart-Task($name) {
  try { Stop-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue } catch { }
  Start-Sleep -Milliseconds 500
  Start-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue
  Start-Sleep -Seconds 4
}

$local = Test-BridgeLocal
if (-not $local) {
  Write-Log 'local bridge health failed -> restarting DshBridge'
  Restart-Task 'DshBridge'
}
$remote = Test-BridgeRemote
if (-not $remote) {
  Write-Log 'remote bridge health failed -> restarting DshTunnel'
  Restart-Task 'DshTunnel'
}
