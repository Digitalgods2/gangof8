@echo off
REM Stop the Gang of 8 dashboard on port 8790.
title Stop Gang of 8
REM Another program may be using this port; stop only Gang of 8, and (/T) the model
REM programs it started, which would otherwise keep working (and spending).
powershell -NoLogo -NoProfile -Command "$used = @(Get-NetTCPConnection -LocalPort 8790 -State Listen -ErrorAction SilentlyContinue | Select-Object -ExpandProperty OwningProcess -Unique); $ours = @($used | Where-Object { (Get-CimInstance Win32_Process -Filter ('ProcessId=' + $_)).CommandLine -match '(cli\.py|gangof8(\.exe)?).? serve|gangof8\.main:app' }); foreach ($id in $ours) { taskkill /F /T /PID $id | Out-Null }; if ($ours) { 'Gang of 8 stopped.' } elseif ($used) { 'Port 8790 is used by another program, which was left alone.' } else { 'Nothing was running on port 8790.' }"
if /i "%~1"=="--no-wait" exit /b 0
timeout /t 2 /nobreak >nul
