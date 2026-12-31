@echo off
setlocal EnableExtensions
title AstroHomeSuite Windows 11 x64 Installer (2.0.0)

REM Verify Windows 64-bit x64 architecture
set "ARCH=%PROCESSOR_ARCHITECTURE%"
if /I "%ARCH%"=="x86" if defined PROCESSOR_ARCHITEW6432 set "ARCH=%PROCESSOR_ARCHITEW6432%"
if /I not "%ARCH%"=="AMD64" (
  echo [ERROR] AstroHomeSuite Windows 11 x64 Installer requires a 64-bit x64 processor ^(detected: %ARCH%^).
  pause
  exit /b 1
)

set "DEFAULT_INSTALL_DIR=D:\AstroHomeSuite"
set "SCRIPT_DIR=%~dp0"
set "PS_SCRIPT=%SCRIPT_DIR%install\install_win11_x64.ps1"

set "PS_BIN="
where pwsh >nul 2>&1 && set "PS_BIN=pwsh"
if not defined PS_BIN set "PS_BIN=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"

set "NEED_EXTRACT=0"
if not exist "%PS_SCRIPT%" set "NEED_EXTRACT=1"
if not exist "%SCRIPT_DIR%app\desktop_gui.py" set "NEED_EXTRACT=1"

if "%NEED_EXTRACT%"=="1" (
  echo.
  echo [INFO] Installer was opened from inside an unextracted ZIP archive.
  echo        Locating and extracting astrohomesuite-win11-x64-installer.zip automatically...
  echo.
  set "ASTRO_EXTRACTED_DIR=%LOCALAPPDATA%\AstroHomeSuite-Installer"
  "%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -STA -NoLogo -NoProfile -ExecutionPolicy Bypass -Command "$ErrorActionPreference='Stop'; $dest=$env:ASTRO_EXTRACTED_DIR; $dirs=@(); try { $dlReg=(Get-ItemProperty 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders' -Name '{374DE290-123F-4565-9164-39C4925E467B}' -ErrorAction SilentlyContinue).'{374DE290-123F-4565-9164-39C4925E467B}'; if ($dlReg) { $dirs += [Environment]::ExpandEnvironmentVariables($dlReg) } } catch {}; $dirs += @((Join-Path $env:USERPROFILE 'Downloads'), [Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('MyDocuments'), (Join-Path $env:USERPROFILE 'OneDrive\Downloads')); $cands=@(); foreach ($d in ($dirs | Select-Object -Unique)) { if ($d -and (Test-Path -LiteralPath $d)) { $cands += Get-ChildItem -LiteralPath $d -Filter 'astrohomesuite-win11-x64-installer*.zip' -File -ErrorAction SilentlyContinue } }; $zipFile=$cands | Sort-Object LastWriteTime -Descending | Select-Object -First 1; if (-not $zipFile) { Add-Type -AssemblyName System.Windows.Forms; $dlg=New-Object System.Windows.Forms.OpenFileDialog; $dlg.Title='Select astrohomesuite-win11-x64-installer.zip to extract and install'; $dlg.Filter='AstroHomeSuite Installer ZIP (*.zip)|*.zip'; if ($dlg.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { $zipFile=Get-Item -LiteralPath $dlg.FileName } }; if (-not $zipFile) { throw 'ZIP_NOT_FOUND' }; Write-Host ('[OK] Extracting ' + $zipFile.FullName + ' -> ' + $dest) -ForegroundColor Cyan; if (Test-Path -LiteralPath $dest) { Remove-Item -LiteralPath $dest -Recurse -Force -ErrorAction SilentlyContinue }; New-Item -ItemType Directory -Path $dest -Force | Out-Null; Expand-Archive -LiteralPath $zipFile.FullName -DestinationPath $dest -Force"
  if errorlevel 1 (
    echo.
    echo [ERROR] Could not locate or extract astrohomesuite-win11-x64-installer.zip automatically.
    echo         Please right-click the .zip file, select "Extract All...",
    echo         and run Install-AstroHomeSuite-Win11-x64.cmd from the extracted folder.
    echo.
    pause
    exit /b 1
  )
  if exist "%ASTRO_EXTRACTED_DIR%\astrohomesuite-win11-x64-installer\install\install_win11_x64.ps1" (
    set "PS_SCRIPT=%ASTRO_EXTRACTED_DIR%\astrohomesuite-win11-x64-installer\install\install_win11_x64.ps1"
  ) else if exist "%ASTRO_EXTRACTED_DIR%\install\install_win11_x64.ps1" (
    set "PS_SCRIPT=%ASTRO_EXTRACTED_DIR%\install\install_win11_x64.ps1"
  )
)

if not exist "%PS_SCRIPT%" (
  echo [ERROR] PowerShell installer script not found: "%PS_SCRIPT%"
  echo         Please extract all files from the ZIP archive before running the installer.
  pause
  exit /b 1
)

"%PS_BIN%" -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%PS_SCRIPT%" -DefaultInstallDir "%DEFAULT_INSTALL_DIR%" %*
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
  echo.
  echo [ERROR] Installation did not complete cleanly ^(exit code %EXIT_CODE%^).
  pause
)
exit /b %EXIT_CODE%
