@echo off
setlocal
:loop
"C:\Windows\System32\OpenSSH\ssh.exe" -N ^
  -R 127.0.0.1:8787:127.0.0.1:8787 ^
  -o ServerAliveInterval=30 -o ServerAliveCountMax=3 ^
  -o ExitOnForwardFailure=yes -o StrictHostKeyChecking=accept-new ^
  astrbot
echo [%date% %time%] tunnel exited, retrying in 5s>> "%~dp0.runtime\tunnel.log"
timeout /t 5 /nobreak >nul
goto loop
