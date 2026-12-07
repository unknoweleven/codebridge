# One-command portable build on Windows.
# Output: CodeBridge-portable.zip (unzip and run CodeBridge.exe, no prerequisites).
# Requires: Python 3.11+ on PATH and internet access.

$ErrorActionPreference = "Stop"

$FrpVersion = "0.61.2"
$UvVersion = "0.7.12"
$ZrokVersion = "2.0.11"

if (-not (Test-Path .venv)) { python -m venv .venv }
.\.venv\Scripts\pip install -q -r requirements.txt pyinstaller

New-Item -ItemType Directory -Force bundled | Out-Null

if (-not (Test-Path bundled\frpc.exe)) {
    Write-Host "Downloading frpc v$FrpVersion ..."
    Invoke-WebRequest "https://github.com/fatedier/frp/releases/download/v$FrpVersion/frp_${FrpVersion}_windows_amd64.zip" -OutFile "$env:TEMP\frp.zip"
    Expand-Archive "$env:TEMP\frp.zip" "$env:TEMP\frp" -Force
    Copy-Item "$env:TEMP\frp\frp_${FrpVersion}_windows_amd64\frpc.exe" bundled\
}

if (-not (Test-Path bundled\uv.exe)) {
    Write-Host "Downloading uv v$UvVersion ..."
    Invoke-WebRequest "https://github.com/astral-sh/uv/releases/download/$UvVersion/uv-x86_64-pc-windows-msvc.zip" -OutFile "$env:TEMP\uv.zip"
    Expand-Archive "$env:TEMP\uv.zip" "$env:TEMP\uv" -Force
    Copy-Item "$env:TEMP\uv\uv.exe" bundled\
}

if (-not (Test-Path bundled\zrok2.exe)) {
    Write-Host "Downloading zrok v$ZrokVersion ..."
    Invoke-WebRequest "https://github.com/openziti/zrok/releases/download/v$ZrokVersion/zrok_${ZrokVersion}_windows_amd64.tar.gz" -OutFile "$env:TEMP\zrok.tar.gz"
    tar -xzf "$env:TEMP\zrok.tar.gz" -C "$env:TEMP" zrok2.exe
    Copy-Item "$env:TEMP\zrok2.exe" bundled\
}

# Pre-install serena + mcpo into self-contained venvs so the portable zip
# needs ZERO package downloads on first launch (pypi.org is unreachable on
# many mainland-China networks; uv tool run would retry forever).
if (-not (Test-Path bundled\serena_env\Scripts\serena.exe)) {
    Write-Host "Pre-installing serena into bundled\serena_env ..."
    if (Test-Path bundled\serena_env) { Remove-Item -Recurse -Force bundled\serena_env }
    python -m venv bundled\serena_env
    & bundled\serena_env\Scripts\python.exe -m pip install -q --upgrade pip
    & bundled\serena_env\Scripts\python.exe -m pip install -q "git+https://github.com/oraios/serena"
    if (-not (Test-Path bundled\serena_env\Scripts\serena.exe)) { throw "serena pre-install failed" }
}

if (-not (Test-Path bundled\mcpo_env\Scripts\mcpo.exe)) {
    Write-Host "Pre-installing mcpo into bundled\mcpo_env ..."
    if (Test-Path bundled\mcpo_env) { Remove-Item -Recurse -Force bundled\mcpo_env }
    python -m venv bundled\mcpo_env
    & bundled\mcpo_env\Scripts\python.exe -m pip install -q --upgrade pip
    & bundled\mcpo_env\Scripts\python.exe -m pip install -q mcpo
    if (-not (Test-Path bundled\mcpo_env\Scripts\mcpo.exe)) { throw "mcpo pre-install failed" }
}

.\.venv\Scripts\pyinstaller codebridge.spec --noconfirm

# guard: onedir output must contain the real exe, not just our bundled tools
if (-not (Test-Path dist\CodeBridge\CodeBridge.exe)) {
    throw "dist\CodeBridge\CodeBridge.exe missing - PyInstaller onedir output unexpected"
}

New-Item -ItemType Directory -Force dist\CodeBridge\bundled | Out-Null
Copy-Item bundled\frpc.exe, bundled\uv.exe, bundled\zrok2.exe dist\CodeBridge\bundled\ -Force
Copy-Item bundled\serena_env, bundled\mcpo_env dist\CodeBridge\bundled\ -Recurse -Force

Compress-Archive -Path dist\CodeBridge -DestinationPath CodeBridge-portable.zip -Force
Write-Host "Done -> CodeBridge-portable.zip"
