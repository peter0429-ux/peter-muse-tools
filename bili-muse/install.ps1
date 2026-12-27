$ErrorActionPreference = "Stop"
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root

$VenvPy = Join-Path $Root ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    Write-Host "[1/3] creating venv in $Root\.venv ..."
    & python -m venv .venv
}

Write-Host "[2/3] installing dependencies ..."
& $VenvPy -m pip install --upgrade pip
& $VenvPy -m pip install -r (Join-Path $Root "requirements.txt")

Write-Host "[3/3] checking CLI ..."
$Launcher = Join-Path $Root "bili-muse.cmd"
& $Launcher --version

Write-Host ""
Write-Host "Installed. Launcher: $Launcher"
Write-Host "Try: & '$Launcher' whoami"
Write-Host "If pip is slow in China, run: `$env:PIP_INDEX_URL='https://pypi.tuna.tsinghua.edu.cn/simple'; .\install.ps1"
