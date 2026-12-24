@echo off
setlocal
cd /d "%~dp0"
echo [%date% %time%] starting node bridge>> ".runtime\bridge.out.log"
node "dsh_bridge.js" >> ".runtime\bridge.out.log" 2>> ".runtime\bridge.err.log"
echo [%date% %time%] bridge exited with %ERRORLEVEL%>> ".runtime\bridge.out.log"
