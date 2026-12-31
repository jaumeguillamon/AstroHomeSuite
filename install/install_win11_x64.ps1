<#
.SYNOPSIS
  AstroHomeSuite Windows 11 x64 Guided Installer (Bundled Python 3.12.8 x64 Runtime + Extras)
.DESCRIPTION
  Installs AstroHomeSuite Python engine (4 backup profiles, WBPP rules, 7 Images manifests)
  together with an isolated Python 3.12.8 (64-bit AMD64) runtime, shortcuts, PATH CLI shim,
  Windows Long Paths check, Visual C++ x64 runtime check, and optional scientific extras.
#>
[CmdletBinding()]
param(
  [string]$InstallDir = "",
  [string]$DefaultInstallDir = "D:\AstroHomeSuite",
  [switch]$Silent,
  [switch]$AddToPath = $true,
  [switch]$CreateDesktopShortcut = $true,
  [switch]$CreateStartMenu = $true,
  [switch]$InstallExtras = $true,
  [switch]$EnableLongPaths = $false
)

$ErrorActionPreference = 'Stop'
$InstallerRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$AppSourceDir = Join-Path $InstallerRoot 'app'
$BundledRuntimeZip = Join-Path $InstallerRoot 'runtime\python-3.12.8-embed-amd64.zip'
$ExpectedPythonSha256 = '8d3f33be9eb810f23c102f08475af2854e50484b8e4e06275e937be61ce3d2fb'
$PythonDownloadUrl = 'https://www.python.org/ftp/python/3.12.8/python-3.12.8-embed-amd64.zip'
$AppVersion = '2.0.0'

function Write-Header($Title) {
  Write-Host ''
  Write-Host '========================================================================' -ForegroundColor DarkCyan
  Write-Host "  $Title" -ForegroundColor Cyan
  Write-Host '========================================================================' -ForegroundColor DarkCyan
}

function Assert-Win11X64 {
  if (-not [Environment]::Is64BitOperatingSystem) {
    throw 'This installer requires 64-bit (x64 / AMD64) Windows 10 or Windows 11.'
  }
  $arch = [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString()
  if ($arch -ne 'X64') {
    Write-Warning "Detected OS architecture '$arch'. AstroHomeSuite ships with an x64 (AMD64) Python runtime."
  }
  $osCaption = (Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue).Caption
  Write-Host "[OK] Platform verified: $osCaption ($arch)" -ForegroundColor Green
}

function Test-Sha256File([string]$FilePath, [string]$ExpectedHash) {
  $actual = (Get-FileHash -LiteralPath $FilePath -Algorithm SHA256).Hash.ToLowerInvariant()
  return ($actual -eq $ExpectedHash.ToLowerInvariant())
}

function Ensure-VcRedistX64 {
  $vcDll = Join-Path $env:SystemRoot 'System32\vcruntime140.dll'
  $vcDll1 = Join-Path $env:SystemRoot 'System32\vcruntime140_1.dll'
  if ((Test-Path -LiteralPath $vcDll) -and (Test-Path -LiteralPath $vcDll1)) {
    Write-Host '[OK] Microsoft Visual C++ x64 Runtime detected (vcruntime140.dll).' -ForegroundColor Green
    return
  }
  Write-Warning 'Visual C++ 2015-2022 x64 Runtime (vcruntime140.dll) was not found in System32.'
  $shouldInstallVc = $true
  if (-not $Silent) {
    $ans = Read-Host 'Install Microsoft.VCRedist.2015+.x64 via winget now? [Y/n]'
    if ($ans -match '^[Nn]') { $shouldInstallVc = $false }
  }
  if ($shouldInstallVc -and (Get-Command winget -ErrorAction SilentlyContinue)) {
    try {
      & winget install -e --id Microsoft.VCRedist.2015+.x64 --accept-package-agreements --accept-source-agreements --silent
      Write-Host '[OK] Visual C++ x64 Redistributable installed.' -ForegroundColor Green
    } catch {
      Write-Warning "Could not auto-install VC++ x64 Redistributable: $($_.Exception.Message)"
    }
  }
}

function Ensure-WindowsLongPaths([bool]$AutoAttempt) {
  $regPath = 'HKLM:\SYSTEM\CurrentControlSet\Control\FileSystem'
  $val = (Get-ItemProperty -Path $regPath -Name 'LongPathsEnabled' -ErrorAction SilentlyContinue).LongPathsEnabled
  if ($val -eq 1) {
    Write-Host '[OK] Windows 11 LongPathsEnabled (>260 chars) is already active.' -ForegroundColor Green
    return
  }
  Write-Host '[INFO] Windows Win32 LongPathsEnabled is currently disabled (win_paths.py still uses \\?\ automatically).' -ForegroundColor Yellow
  if (-not $AutoAttempt -and -not $Silent) {
    $ans = Read-Host 'Enable OS-wide Win32 LongPathsEnabled in Registry (prompts Administrator UAC)? [y/N]'
    if ($ans -match '^[Yy]') { $AutoAttempt = $true }
  }
  if ($AutoAttempt) {
    try {
      Start-Process -FilePath 'reg.exe' -ArgumentList 'ADD "HKLM\SYSTEM\CurrentControlSet\Control\FileSystem" /v LongPathsEnabled /t REG_DWORD /d 1 /f' -Verb RunAs -Wait
      Write-Host '[OK] Enabled Windows 11 LongPathsEnabled = 1.' -ForegroundColor Green
    } catch {
      Write-Warning 'Skipped elevated LongPathsEnabled update; AstroHomeSuite win_paths.py \\?\ prefix remains active.'
    }
  }
}

function Add-ToUserPath([string]$BinDir) {
  $current = [Environment]::GetEnvironmentVariable('Path', 'User')
  $parts = @()
  if ($current) {
    $parts = $current -split ';' | Where-Object { $_ -and $_.Trim() -ne '' }
  }
  if ($parts -notcontains $BinDir) {
    $updated = (($parts + $BinDir) -join ';')
    [Environment]::SetEnvironmentVariable('Path', $updated, 'User')
    $env:Path = "$BinDir;$env:Path"
    Write-Host "[OK] Added $BinDir to User PATH ('astrohomesuite' command ready in new terminals)." -ForegroundColor Green
  } else {
    Write-Host "[OK] $BinDir already present in User PATH." -ForegroundColor Green
  }
}

function New-ShellShortcut([string]$ShortcutPath, [string]$TargetPath, [string]$Arguments, [string]$WorkingDir, [string]$Description, [string]$IconPath = "") {
  $parentDir = Split-Path -Parent $ShortcutPath
  if (-not (Test-Path -LiteralPath $parentDir)) {
    New-Item -ItemType Directory -Path $parentDir -Force | Out-Null
  }
  $shell = New-Object -ComObject WScript.Shell
  $lnk = $shell.CreateShortcut($ShortcutPath)
  $lnk.TargetPath = $TargetPath
  if ($Arguments) { $lnk.Arguments = $Arguments }
  $lnk.WorkingDirectory = $WorkingDir
  $lnk.Description = $Description
  if ($IconPath -and (Test-Path -LiteralPath $IconPath)) {
    $lnk.IconLocation = "$IconPath,0"
  } else {
    $fallbackIcon = Join-Path $env:SystemRoot 'System32\imageres.dll'
    if (Test-Path -LiteralPath $fallbackIcon) {
      $lnk.IconLocation = "$fallbackIcon,165"
    }
  }
  $lnk.Save()
}

Write-Header "AstroHomeSuite Windows 11 x64 Installer v$AppVersion"
Assert-Win11X64

if (-not $InstallDir) {
  $defaultDir = if ([string]::IsNullOrWhiteSpace($DefaultInstallDir)) { 'D:\AstroHomeSuite' } else { $DefaultInstallDir.Trim().Trim('"') }
  if ($Silent) {
    $InstallDir = $defaultDir
  } else {
    $inputDir = Read-Host "Install directory [$defaultDir]"
    $InstallDir = if ([string]::IsNullOrWhiteSpace($inputDir)) { $defaultDir } else { $inputDir.Trim().Trim('"') }
  }
}

$InstallDir = [System.IO.Path]::GetFullPath($InstallDir)
$TargetAppDir = Join-Path $InstallDir 'app'
$TargetRuntimeDir = Join-Path $InstallDir 'runtime\python'
$TargetInstallSupportDir = Join-Path $InstallDir 'install'
$TargetBinDir = Join-Path $InstallDir 'bin'
$PythonExe = Join-Path $TargetRuntimeDir 'python.exe'
$PythonWExe = Join-Path $TargetRuntimeDir 'pythonw.exe'

Write-Host "[1/6] Preparing installation folder: $InstallDir" -ForegroundColor Cyan
try {
  Get-Process -Name 'pythonw','python' -ErrorAction SilentlyContinue | Where-Object {
    $_.Path -and $_.Path.StartsWith($InstallDir, [System.StringComparison]::OrdinalIgnoreCase)
  } | Stop-Process -Force -ErrorAction SilentlyContinue
} catch {}
New-Item -ItemType Directory -Path $TargetAppDir, $TargetRuntimeDir, $TargetInstallSupportDir, $TargetBinDir -Force | Out-Null

# Never delete or overwrite existing user config.json on upgrade/reinstall
$ExistingConfig = Join-Path $TargetAppDir 'config.json'
$HasExistingConfig = Test-Path -LiteralPath $ExistingConfig
if ($HasExistingConfig) {
  Write-Host '[INFO] Existing config.json detected - preserving user configuration untouched.' -ForegroundColor Green
} else {
  $LegacyAppDir = 'D:\AstroHomeSuite\app'
  $LegacyConfig = Join-Path $LegacyAppDir 'config.json'
  if ((Test-Path -LiteralPath $LegacyConfig) -and ($TargetAppDir.TrimEnd('\') -ine $LegacyAppDir.TrimEnd('\'))) {
    Copy-Item -LiteralPath $LegacyConfig -Destination $ExistingConfig -Force
    foreach ($pat in @('motion_profile_*.json', 'motion_recent_objects.json', 'motion_last_config.json')) {
      Get-ChildItem -LiteralPath $LegacyAppDir -Filter $pat -File -ErrorAction SilentlyContinue | ForEach-Object {
        $dst = Join-Path $TargetAppDir $_.Name
        if (-not (Test-Path -LiteralPath $dst)) {
          Copy-Item -LiteralPath $_.FullName -Destination $dst -Force -ErrorAction SilentlyContinue
        }
      }
    }
    $HasExistingConfig = $true
    Write-Host "[OK] Migrated existing user config & motion profiles from $LegacyAppDir -> $TargetAppDir" -ForegroundColor Green
  }
}

# Clear stale Chrome/Edge app-window cache on upgrade so updated desktop_ui.html loads immediately
foreach ($cacheSub in @(
  '.ui-profile-chrome\Default\Cache',
  '.ui-profile-chrome\Default\Code Cache',
  '.ui-profile-chrome\Default\GPUCache',
  '.ui-profile\Default\Cache',
  '.ui-profile\Default\Code Cache',
  '.ui-profile\Default\GPUCache'
)) {
  $cachePath = Join-Path $InstallDir $cacheSub
  if (Test-Path -LiteralPath $cachePath) {
    Remove-Item -LiteralPath $cachePath -Recurse -Force -ErrorAction SilentlyContinue
  }
}

Write-Host '[2/6] Installing AstroHome Suite (AHS) Python modules & workspace config...' -ForegroundColor Cyan
if ($HasExistingConfig) {
  Get-ChildItem -LiteralPath $AppSourceDir | Where-Object { $_.Name -ne 'config.json' } | ForEach-Object {
    Copy-Item -LiteralPath $_.FullName -Destination $TargetAppDir -Recurse -Force
  }
  Write-Host '[OK] Existing user configuration (config.json) preserved without modification.' -ForegroundColor Green
} else {
  Copy-Item -Path (Join-Path $AppSourceDir '*') -Destination $TargetAppDir -Recurse -Force
}
Copy-Item -Path (Join-Path $InstallerRoot 'install\*') -Destination $TargetInstallSupportDir -Recurse -Force
Copy-Item -LiteralPath (Join-Path $InstallerRoot 'requirements-extras.txt') -Destination (Join-Path $InstallDir 'requirements-extras.txt') -Force

Write-Host '[3/6] Installing isolated Python 3.12.8 (x64) runtime...' -ForegroundColor Cyan
$RuntimeArchiveToUse = $BundledRuntimeZip
if (-not (Test-Path -LiteralPath $RuntimeArchiveToUse)) {
  $TempDownload = Join-Path $env:TEMP 'python-3.12.8-embed-amd64.zip'
  Write-Host "Bundled runtime archive absent; downloading verified Python 3.12.8 x64 from python.org..." -ForegroundColor Yellow
  [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
  Invoke-WebRequest -Uri $PythonDownloadUrl -OutFile $TempDownload -UseBasicParsing
  $RuntimeArchiveToUse = $TempDownload
}

if (-not (Test-Sha256File -FilePath $RuntimeArchiveToUse -ExpectedHash $ExpectedPythonSha256)) {
  throw "SHA-256 verification failed for Python x64 runtime archive: $RuntimeArchiveToUse"
}
Write-Host '[OK] Python 3.12.8 x64 SHA-256 checksum verified.' -ForegroundColor Green

Expand-Archive -LiteralPath $RuntimeArchiveToUse -DestinationPath $TargetRuntimeDir -Force

# Configure python312._pth so bundled app/ and site-packages work seamlessly
$PthFile = Get-ChildItem -LiteralPath $TargetRuntimeDir -Filter 'python*._pth' | Select-Object -First 1
if ($PthFile) {
  $pthLines = @(
    'python312.zip',
    '.',
    '..\..\app',
    'Lib\site-packages',
    'import site'
  )
  Set-Content -LiteralPath $PthFile.FullName -Value $pthLines -Encoding ASCII
  Write-Host "[OK] Configured $($PthFile.Name) module search paths and site-packages." -ForegroundColor Green
}

Write-Host '[4/6] Checking Windows 11 x64 runtime prerequisites & extras...' -ForegroundColor Cyan
Ensure-VcRedistX64
Ensure-WindowsLongPaths -AutoAttempt:$EnableLongPaths

# Create bin shims & convenience launchers
$CliShim = @"
@echo off
"$PythonExe" "$TargetAppDir\cli_runner.py" %*
"@
Set-Content -LiteralPath (Join-Path $TargetBinDir 'astrohomesuite.cmd') -Value $CliShim -Encoding ASCII

$GuiShim = @"
@echo off
start "" "$PythonWExe" "$TargetAppDir\desktop_gui.py"
"@
Set-Content -LiteralPath (Join-Path $TargetBinDir 'astrohomesuite-gui.cmd') -Value $GuiShim -Encoding ASCII

$GuiVbs = @"
Set sh = CreateObject("WScript.Shell")
sh.CurrentDirectory = "$TargetAppDir"
sh.Run """$PythonWExe"" ""$TargetAppDir\desktop_gui.py""", 0, False
"@
Set-Content -LiteralPath (Join-Path $InstallDir 'Launch-AstroHomeSuite.vbs') -Value $GuiVbs -Encoding ASCII

$DryRunLauncher = @"
@echo off
setlocal
title AstroHome Suite (AHS) Windows 11 x64 - CLI Mode
echo ========================================================================
echo   AstroHome Suite (AHS) Windows 11 x64 CLI (Optional - Desktop GUI needs no CMD)
echo ========================================================================
"$PythonExe" "$TargetAppDir\cli_runner.py" --task all --dry-run
echo.
set /p PROCEED=Choose action: [B]rowse folders in Explorer, [Y] Live Sync & WBPP, [N] Cancel: 
if /I "%PROCEED%"=="B" (
    "$PythonExe" "$TargetAppDir\cli_runner.py" --browse --task all --dry-run
) else if /I "%PROCEED%"=="Y" (
    "$PythonExe" "$TargetAppDir\cli_runner.py" --task all
) else (
    echo Cancelled. Double-click Launch-AstroHomeSuite.vbs for the Desktop GUI window.
)
pause
"@
Set-Content -LiteralPath (Join-Path $InstallDir 'Launch-AstroHomeSuite-CLI.cmd') -Value $DryRunLauncher -Encoding ASCII

$ExtrasCmd = @"
@echo off
powershell -NoLogo -NoProfile -ExecutionPolicy Bypass -File "$TargetInstallSupportDir\install_extras.ps1" -InstallDir "$InstallDir"
pause
"@
Set-Content -LiteralPath (Join-Path $InstallDir 'Install-AstroHomeSuite-Extras.cmd') -Value $ExtrasCmd -Encoding ASCII

$UninstallCmd = @"
@echo off
powershell -NoLogo -NoProfile -ExecutionPolicy Bypass -File "$TargetInstallSupportDir\Uninstall-AstroHomeSuite.ps1" -InstallDir "$InstallDir"
pause
"@
Set-Content -LiteralPath (Join-Path $InstallDir 'Uninstall-AstroHomeSuite.cmd') -Value $UninstallCmd -Encoding ASCII

Write-Host '[5/6] Creating Desktop GUI shortcuts, CLI PATH entry & Uninstall registration...' -ForegroundColor Cyan
if ($AddToPath) { Add-ToUserPath -BinDir $TargetBinDir }

$AppIconPath = Join-Path $TargetAppDir 'astrohomesuite.ico'
$ShortcutDisplayTitle = 'AstroHome Suite (AHS) V 2.0'

if ($CreateStartMenu) {
  $StartMenuDir = Join-Path ([Environment]::GetFolderPath('Programs')) 'AstroHome Suite (AHS)'
  foreach ($legacyMenu in @('AstroHomeSuite', 'AstroPixels Suite', 'AstroPixels Suite (APS)')) {
    $LegacyStartMenuDir = Join-Path ([Environment]::GetFolderPath('Programs')) $legacyMenu
    if (Test-Path -LiteralPath $LegacyStartMenuDir) { Remove-Item -LiteralPath $LegacyStartMenuDir -Recurse -Force -ErrorAction SilentlyContinue }
  }
  if (Test-Path -LiteralPath $StartMenuDir) {
    Get-ChildItem -LiteralPath $StartMenuDir -Filter 'AstroHome Suite*.lnk' -File -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
  }
  New-ShellShortcut -ShortcutPath (Join-Path $StartMenuDir "$ShortcutDisplayTitle.lnk") -TargetPath $PythonWExe -Arguments "`"$TargetAppDir\desktop_gui.py`"" -WorkingDir $TargetAppDir -Description 'AstroHome Suite (AHS) V 2.0 Windows 11 Desktop App (Zero CMD)' -IconPath $AppIconPath
  New-ShellShortcut -ShortcutPath (Join-Path $StartMenuDir 'AstroHome Suite (AHS) CLI (Dry-Run & Sync).lnk') -TargetPath (Join-Path $InstallDir 'Launch-AstroHomeSuite-CLI.cmd') -Arguments '' -WorkingDir $TargetAppDir -Description 'Optional command-line dry-run and sync' -IconPath $AppIconPath
  New-ShellShortcut -ShortcutPath (Join-Path $StartMenuDir 'Install Optional Python Extras.lnk') -TargetPath (Join-Path $InstallDir 'Install-AstroHomeSuite-Extras.cmd') -Arguments '' -WorkingDir $InstallDir -Description 'Install pip and Astropy/NumPy/Pillow/tifffile extras'
  New-ShellShortcut -ShortcutPath (Join-Path $StartMenuDir 'Uninstall AstroHome Suite (AHS).lnk') -TargetPath (Join-Path $InstallDir 'Uninstall-AstroHomeSuite.cmd') -Arguments '' -WorkingDir $InstallDir -Description 'Uninstall AstroHome Suite (AHS) Windows 11 Suite'
  Write-Host "[OK] Start Menu shortcuts created in $StartMenuDir" -ForegroundColor Green
}

if ($CreateDesktopShortcut) {
  $DesktopDir = [Environment]::GetFolderPath('Desktop')
  foreach ($legacyName in @('AstroHomeSuite.lnk', 'AstroHomeSuite Sync & WBPP.lnk', 'AstroPixels Suite.lnk', 'AstroPixels Suite (APS).lnk')) {
    $LegacyDesktopLink = Join-Path $DesktopDir $legacyName
    if (Test-Path -LiteralPath $LegacyDesktopLink) { Remove-Item -LiteralPath $LegacyDesktopLink -Force -ErrorAction SilentlyContinue }
  }
  Get-ChildItem -LiteralPath $DesktopDir -Filter 'AstroHomeSuite V *.lnk' -File -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
  Get-ChildItem -LiteralPath $DesktopDir -Filter 'AstroPixels Suite V *.lnk' -File -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
  Get-ChildItem -LiteralPath $DesktopDir -Filter 'AstroPixels Suite (APS) V *.lnk' -File -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
  Get-ChildItem -LiteralPath $DesktopDir -Filter 'AstroHome Suite (AHS) V *.lnk' -File -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
  $DesktopLink = Join-Path $DesktopDir "$ShortcutDisplayTitle.lnk"
  if (Test-Path -LiteralPath $DesktopLink) { Remove-Item -LiteralPath $DesktopLink -Force -ErrorAction SilentlyContinue }
  New-ShellShortcut -ShortcutPath $DesktopLink -TargetPath $PythonWExe -Arguments "`"$TargetAppDir\desktop_gui.py`"" -WorkingDir $TargetAppDir -Description 'AstroHome Suite (AHS) V 2.0 Windows 11 Desktop Application (No CMD)' -IconPath $AppIconPath
  try {
    $ie4uinit = Join-Path $env:SystemRoot 'System32\ie4uinit.exe'
    if (Test-Path -LiteralPath $ie4uinit) { Start-Process -FilePath $ie4uinit -ArgumentList '-show' -WindowStyle Hidden -ErrorAction SilentlyContinue }
  } catch {}
  Write-Host "[OK] Desktop GUI shortcut created: $DesktopLink" -ForegroundColor Green
}

# Register in HKCU Uninstall (Windows 11 Settings -> Installed Apps)
$UninstReg = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\AstroHomeSuite'
New-Item -Path $UninstReg -Force | Out-Null
Set-ItemProperty -Path $UninstReg -Name 'DisplayName' -Value 'AstroHome Suite (AHS) V 2.0 - Sync & WBPP Suite (Win11 x64)'
Set-ItemProperty -Path $UninstReg -Name 'DisplayVersion' -Value $AppVersion
Set-ItemProperty -Path $UninstReg -Name 'Publisher' -Value 'AstroHome Suite (AHS)'
Set-ItemProperty -Path $UninstReg -Name 'InstallLocation' -Value $InstallDir
if (Test-Path -LiteralPath $AppIconPath) {
  Set-ItemProperty -Path $UninstReg -Name 'DisplayIcon' -Value "$AppIconPath,0"
}
Set-ItemProperty -Path $UninstReg -Name 'UninstallString' -Value "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$TargetInstallSupportDir\Uninstall-AstroHomeSuite.ps1`" -InstallDir `"$InstallDir`""
Set-ItemProperty -Path $UninstReg -Name 'NoModify' -Type DWord -Value 1
Set-ItemProperty -Path $UninstReg -Name 'NoRepair' -Type DWord -Value 1

if ($PSBoundParameters.ContainsKey('InstallExtras')) {
  if ($InstallExtras) {
    & (Join-Path $TargetInstallSupportDir 'install_extras.ps1') -InstallDir $InstallDir
  }
} elseif ($Silent) {
  if ($InstallExtras) {
    & (Join-Path $TargetInstallSupportDir 'install_extras.ps1') -InstallDir $InstallDir
  }
} else {
  $wantExtras = Read-Host 'Optional: bootstrap pip + install scientific extras (astropy, numpy, Pillow, tifffile) now? [Y/n]'
  if ($wantExtras -notmatch '^[Nn]') {
    & (Join-Path $TargetInstallSupportDir 'install_extras.ps1') -InstallDir $InstallDir
  }
}

Write-Host '[6/6] Verifying bundled Python 3.12.8 x64 runtime & Desktop GUI modules...' -ForegroundColor Cyan
$verifyOut = & $PythonExe -c "import sys, win_paths, sync_engine, wbpp_engine, dso_library, desktop_gui; print(f'Python {sys.version.split()[0]} x64 + Desktop GUI verified')"
Write-Host "[OK] $verifyOut" -ForegroundColor Green

Write-Header 'AstroHome Suite (AHS) V 2.0 Windows 11 x64 Installation Complete'
Write-Host "Install Location : $InstallDir" -ForegroundColor White
Write-Host "Desktop App      : Double-click '$ShortcutDisplayTitle' on Desktop (Zero CMD)" -ForegroundColor White
Write-Host "Python Runtime   : $PythonWExe (3.12.8 x64)" -ForegroundColor White
Write-Host "Config Snapshot  : $TargetAppDir\config.json" -ForegroundColor White
Write-Host ''
if (-not $Silent) {
  $launchGui = Read-Host 'Open AstroHome Suite (AHS) Windows Desktop App now? [Y/n]'
  if ($launchGui -notmatch '^[Nn]') {
    Start-Process -FilePath $PythonWExe -ArgumentList "`"$TargetAppDir\desktop_gui.py`"" -WorkingDirectory $TargetAppDir
  }
}
