<#
.SYNOPSIS
  Cleanly uninstalls AstroHomeSuite Sync & WBPP Suite (preserves all user astro capture, backup, and Images directories).
#>
[CmdletBinding()]
param(
  [string]$InstallDir = ""
)

$ErrorActionPreference = 'Continue'
if (-not $InstallDir) {
  $InstallDir = 'D:\AstroHomeSuite'
}

Write-Host "Removing AstroHomeSuite installation from $InstallDir ..." -ForegroundColor Cyan
Write-Host '(Your source captures, NAS backups, WBPP output, and Images folders are NEVER deleted.)' -ForegroundColor Green

# Remove bin folder from User PATH
$binDir = Join-Path $InstallDir 'bin'
$currentPath = [Environment]::GetEnvironmentVariable('Path', 'User')
if ($currentPath) {
  $filtered = ($currentPath -split ';') | Where-Object { $_ -and ($_ -ne $binDir) }
  [Environment]::SetEnvironmentVariable('Path', ($filtered -join ';'), 'User')
}

# Remove shortcuts
$DesktopDir = [Environment]::GetFolderPath('Desktop')
foreach ($lnkName in @('AstroHomeSuite.lnk', 'AstroHomeSuite Sync & WBPP.lnk', 'AstroPixels Suite (APS).lnk', 'AstroHome Suite (AHS).lnk', 'AstroHome Suite (AHS) V 2.0.lnk')) {
  $DesktopLink = Join-Path $DesktopDir $lnkName
  if (Test-Path -LiteralPath $DesktopLink) { Remove-Item -LiteralPath $DesktopLink -Force }
}
Get-ChildItem -LiteralPath $DesktopDir -Filter 'AstroHomeSuite V *.lnk' -File -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
Get-ChildItem -LiteralPath $DesktopDir -Filter 'AstroPixels Suite (APS) V *.lnk' -File -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue
Get-ChildItem -LiteralPath $DesktopDir -Filter 'AstroHome Suite (AHS) V *.lnk' -File -ErrorAction SilentlyContinue | Remove-Item -Force -ErrorAction SilentlyContinue

foreach ($menuName in @('AstroHomeSuite', 'AstroPixels Suite (APS)', 'AstroHome Suite (AHS)')) {
  $StartMenuDir = Join-Path ([Environment]::GetFolderPath('Programs')) $menuName
  if (Test-Path -LiteralPath $StartMenuDir) { Remove-Item -LiteralPath $StartMenuDir -Recurse -Force }
}

# Remove HKCU Uninstall registration
$UninstReg = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\AstroHomeSuite'
if (Test-Path -Path $UninstReg) { Remove-Item -Path $UninstReg -Recurse -Force }

# Remove install folder
if (Test-Path -LiteralPath $InstallDir) {
  Remove-Item -LiteralPath $InstallDir -Recurse -Force
}

Write-Host '[OK] AstroHome Suite (AHS) uninstalled cleanly.' -ForegroundColor Green
