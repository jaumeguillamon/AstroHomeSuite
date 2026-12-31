<#
.SYNOPSIS
  Compiles a single standalone AstroHomeSuite-Setup-2.0.0-win11-x64.exe using Inno Setup 6 on Windows 11.
#>
$ErrorActionPreference = 'Stop'
$BundleRoot = Split-Path -Parent (Split-Path -Parent $MyInvocation.MyCommand.Path)
$RuntimeZip = Join-Path $BundleRoot 'runtime\python-3.12.8-embed-amd64.zip'
$RuntimeExtracted = Join-Path $BundleRoot 'runtime\python'
$IssPath = Join-Path $BundleRoot 'packaging\AstroHomeSuiteSetup.iss'

if (-not (Test-Path -LiteralPath $RuntimeExtracted)) {
  if (-not (Test-Path -LiteralPath $RuntimeZip)) {
    throw "Missing bundled Python runtime zip at $RuntimeZip"
  }
  New-Item -ItemType Directory -Path $RuntimeExtracted -Force | Out-Null
  Expand-Archive -LiteralPath $RuntimeZip -DestinationPath $RuntimeExtracted -Force
  $PthFile = Get-ChildItem -LiteralPath $RuntimeExtracted -Filter 'python*._pth' | Select-Object -First 1
  if ($PthFile) {
    Set-Content -LiteralPath $PthFile.FullName -Value @('python312.zip', '.', '..\..\app', 'Lib\site-packages', 'import site') -Encoding ASCII
  }
}

$IsccCandidates = @(
  "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe",
  "$env:ProgramFiles(x86)\Inno Setup 6\ISCC.exe",
  "$env:ProgramFiles\Inno Setup 6\ISCC.exe"
)
$Iscc = $IsccCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
if (-not $Iscc) {
  if (Get-Command winget -ErrorAction SilentlyContinue) {
    Write-Host 'Inno Setup 6 not found. Installing JRSoftware.InnoSetup via winget...' -ForegroundColor Yellow
    & winget install -e --id JRSoftware.InnoSetup --accept-package-agreements --accept-source-agreements
    $Iscc = $IsccCandidates | Where-Object { Test-Path -LiteralPath $_ } | Select-Object -First 1
  }
}
if (-not $Iscc) {
  throw 'Inno Setup 6 (ISCC.exe) is required to build the single-file .exe installer.'
}

& $Iscc $IssPath
Write-Host '[OK] Built standalone Windows 11 x64 .exe installer under dist-win11-x64\' -ForegroundColor Green
