# One-command Windows build:  powershell -ExecutionPolicy Bypass -File build.ps1
# Needs on the BUILD machine only: Python 3.12 (py launcher) and Inno Setup 6. End users need nothing.
$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

py -3.12 -m venv .venv
$py = ".\.venv\Scripts\python.exe"
& $py -m pip install --upgrade pip
& $py -m pip install -r requirements.txt -r requirements-build.txt

Write-Host "== Running tests ==" -ForegroundColor Cyan
& $py -m pytest -q -m "not slow"
if ($LASTEXITCODE -ne 0) { throw "Tests failed - refusing to build an installer" }

Write-Host "== Bundling with PyInstaller ==" -ForegroundColor Cyan
& $py -m PyInstaller --noconfirm --clean xtrader.spec
if (-not (Test-Path "dist\ExnessTrader\ExnessTrader.exe")) { throw "PyInstaller output missing" }

$wv = "installer\MicrosoftEdgeWebview2Setup.exe"
if (-not (Test-Path $wv)) {
  Write-Host "Downloading WebView2 bootstrapper..." -ForegroundColor Cyan
  try { Invoke-WebRequest -Uri "https://go.microsoft.com/fwlink/p/?LinkId=2124703" -OutFile $wv } catch { Write-Warning "Could not download WebView2 bootstrapper; installer will rely on the runtime already present." }
}

$iscc = (Get-Command iscc.exe -ErrorAction SilentlyContinue).Source
if (-not $iscc) { $iscc = "${env:ProgramFiles(x86)}\Inno Setup 6\ISCC.exe" }
if (-not (Test-Path $iscc)) { throw "Inno Setup 6 not found. Install it from https://jrsoftware.org/isinfo.php" }
& $iscc /DAppVersion=1.0.0 installer\setup.iss
Write-Host "Installer: installer\Output\ExnessTrader-Setup-1.0.0.exe" -ForegroundColor Green
