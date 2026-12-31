<#
.SYNOPSIS
  Bootstraps pip into AstroHomeSuite's isolated Python 3.12.8 x64 runtime and installs optional extras.
#>
[CmdletBinding()]
param(
  [string]$InstallDir = ""
)

$ErrorActionPreference = 'Stop'
if (-not $InstallDir) {
  $InstallDir = 'D:\AstroHomeSuite'
}
$PythonExe = Join-Path $InstallDir 'runtime\python\python.exe'
$ReqFile = Join-Path $InstallDir 'requirements-extras.txt'

if (-not (Test-Path -LiteralPath $PythonExe)) {
  throw "Bundled Python runtime not found at $PythonExe. Run Install-AstroHomeSuite-Win11-x64.cmd first."
}

$hasPip = $false
try {
  & $PythonExe -m pip --version *> $null
  if ($LASTEXITCODE -eq 0) { $hasPip = $true }
} catch {
  $hasPip = $false
}

if (-not $hasPip) {
  Write-Host '[1/2] Bootstrapping pip from https://bootstrap.pypa.io/get-pip.py ...' -ForegroundColor Cyan
  $getPipPath = Join-Path $env:TEMP 'astrohomesuite-get-pip.py'
  [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
  Invoke-WebRequest -Uri 'https://bootstrap.pypa.io/get-pip.py' -OutFile $getPipPath -UseBasicParsing
  & $PythonExe $getPipPath --no-warn-script-location
  Remove-Item -LiteralPath $getPipPath -Force -ErrorAction SilentlyContinue
}

if (Test-Path -LiteralPath $ReqFile) {
  Write-Host '[2/2] Installing optional astrophotography packages (requirements-extras.txt)...' -ForegroundColor Cyan
  & $PythonExe -m pip install --upgrade --no-warn-script-location -r $ReqFile
} else {
  Write-Host '[2/2] Installing optional astrophotography packages...' -ForegroundColor Cyan
  & $PythonExe -m pip install --upgrade --no-warn-script-location astropy numpy Pillow tifffile
}

Write-Host '[OK] Optional Python extras installed into isolated AstroHomeSuite runtime.' -ForegroundColor Green
