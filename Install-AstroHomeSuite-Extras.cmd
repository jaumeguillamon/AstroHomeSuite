@echo off
setlocal EnableExtensions
set "EXTRAS_PS=%~dp0install\install_extras.ps1"
if not exist "%EXTRAS_PS%" (
  if exist "%LOCALAPPDATA%\AstroHomeSuite-Installer\astrohomesuite-win11-x64-installer\install\install_extras.ps1" (
    set "EXTRAS_PS=%LOCALAPPDATA%\AstroHomeSuite-Installer\astrohomesuite-win11-x64-installer\install\install_extras.ps1"
  ) else if exist "%LOCALAPPDATA%\AstroHomeSuite-Installer\install\install_extras.ps1" (
    set "EXTRAS_PS=%LOCALAPPDATA%\AstroHomeSuite-Installer\install\install_extras.ps1"
  ) else (
    echo [ERROR] Please extract all files from astrohomesuite-win11-x64-installer.zip before running this script.
    pause
    exit /b 1
  )
)
"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%EXTRAS_PS%" %*
pause
