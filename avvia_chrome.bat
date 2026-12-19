@echo off
setlocal
set "PORT=9222"
set "PROFILE=%USERPROFILE%\ChromeDebugProfile"
set "CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if exist "%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe" set "CHROME=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if exist "%LocalAppData%\Google\Chrome\Application\chrome.exe" set "CHROME=%LocalAppData%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" (
  echo Chrome non trovato. Installa Google Chrome oppure modifica CHROME in questo file.
  exit /b 1
)
if not exist "%PROFILE%" mkdir "%PROFILE%"
echo Avvio Chrome con remote debugging sulla porta %PORT%...
start "" "%CHROME%" --remote-debugging-port=%PORT% --user-data-dir="%PROFILE%"
