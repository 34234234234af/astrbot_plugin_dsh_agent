@echo off
setlocal
cd /d "%~dp0"
:loop
echo [%date% %time%] starting node bridge>> ".runtime\bridge.out.log"
node "dsh_bridge.js" >> ".runtime\bridge.out.log" 2>> ".runtime\bridge.err.log"
echo [%date% %time%] bridge exited with %ERRORLEVEL%, restarting in 3s>> ".runtime\bridge.out.log"
timeout /t 3 /nobreak >nul
goto loop
