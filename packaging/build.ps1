# Локален build на Windows:  powershell -ExecutionPolicy Bypass -File packaging\build.ps1
# Изисква: Python 3.11+ и Inno Setup 6 (https://jrsoftware.org/isdl.php)
$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

python -m venv .venv-build
.\.venv-build\Scripts\python -m pip install --upgrade pip
.\.venv-build\Scripts\pip install -r requirements-app.txt pyinstaller
$version = .\.venv-build\Scripts\python packaging\make_version_info.py
.\.venv-build\Scripts\pyinstaller packaging\ErpNetFiscalAgent.spec --noconfirm --clean

$iscc = @("${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe", "$env:ProgramFiles\Inno Setup 6\ISCC.exe", "$env:LOCALAPPDATA\Programs\Inno Setup 6\ISCC.exe") |
        Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $iscc) { throw "Inno Setup 6 не е намерен. Инсталирайте го: winget install JRSoftware.InnoSetup" }
$erpnet = .\.venv-build\Scripts\python packaging\fetch_erpnet.py
& $iscc "/DAppVersion=$version" "/DErpNetVersion=$erpnet" packaging\installer.iss
Write-Host "`nГотово: dist\installer\ErpNetFiscalAgent-Setup-$version.exe" -ForegroundColor Green
