# Run a .bat/.ps1 helper in a hidden console (no visible window to close).
param([Parameter(Mandatory = $true)][string]$Target)
& cmd.exe /c "`"$Target`""
