# One-command portable build on Windows.
# Output: CodeBridge-portable.zip (unzip and run CodeBridge.exe, no prerequisites).
# Requires: Python 3.11+ on PATH and internet access.

$ErrorActionPreference = "Stop"

$FrpVersion = "0.61.2"
$UvVersion = "0.7.12"
$ZrokVersion = "2.0.11"
# Cloudflare Tunnel daemon (third tunnel provider): official single-file
# binary, same vendoring pattern as frpc/uv/zrok. Upgrade deliberately.
$CloudflaredVersion = "2026.12.2"
$FastmcpVersion = "4.2.7"
# Pin to a COMMIT, not a tag: a tag can be OLDER than the serena that already
# wrote the user's shared ~/.serena state (pickles reference class paths like
# serena.dashboard.dashboard_api which only exist in the newer package layout
# - pinning v2.1.0 made bundled serena crash fatally on unpickling news_read.pkl).
# A commit pin is drift-free AND forward-compatible with that state.
# Upgrade deliberately: update the sha, bump version, ship a release.
$SerenaRef = "15c49a362957deeb31adacabe482ec1e32b1667c"
$Pywin32Version = "312"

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

if (-not (Test-Path bundled\cloudflared.exe)) {
    Write-Host "Downloading cloudflared v$CloudflaredVersion ..."
    Invoke-WebRequest "https://github.com/cloudflare/cloudflared/releases/download/$CloudflaredVersion/cloudflared-windows-amd64.exe" -OutFile bundled\cloudflared.exe
}

# Pre-install serena + mcpo into a fully RELOCATABLE portable layout so the
# zip needs ZERO package downloads on first launch (pypi.org is unreachable
# on many mainland-China networks; uv tool run would retry forever).
#
# Layout (all relative paths, survives being unzipped anywhere):
#   bundled\runtime\        portable CPython (uv python install, flattened)
#   bundled\serena_pkg\     pip --target install of serena + deps
#   bundled\mcpo_pkg\       pip --target install of mcpo + deps
#   bundled\hub_pkg\        pip --target install of fastmcp (external MCP aggregation hub)
#   bundled\entry_runner.py generic console-script launcher
#
# NOTE: do NOT use venvs here. A venv's exe launchers read pyvenv.cfg, which
# embeds the BUILD machine's absolute paths - on the user's machine serena.exe
# exited instantly with code=1 and zero output.

$RuntimePython = "bundled\runtime\python.exe"

if (-not (Test-Path $RuntimePython)) {
    Write-Host "Installing portable Python 3.12 into bundled\runtime ..."
    if (Test-Path bundled\runtime) { Remove-Item -Recurse -Force bundled\runtime }
    $env:UV_PYTHON_INSTALL_DIR = (Resolve-Path bundled).Path + "\runtime"
    & bundled\uv.exe python install 3.12
    if ($LASTEXITCODE -ne 0) { throw "uv python install failed" }
    # uv nests the runtime (Linux: cpython-.../; Windows: cpython-...\install\).
    # Pull python.exe's directory contents up to the runtime root - platform independent.
    $root = (Resolve-Path bundled\runtime).Path
    $py = Get-ChildItem bundled\runtime -Recurse -Filter "python*" |
        Where-Object { $_.Name -in @("python.exe", "python") } | Select-Object -First 1
    if (-not $py) { throw "uv python install produced no python executable under bundled\runtime" }
    if ($py.DirectoryName -ne $root) {
        Get-ChildItem $py.DirectoryName -Force | Move-Item -Destination $root -Force
        # drop only the now-empty nesting skeleton (the versioned dir such as
        # cpython-3.12.x-... which held bin/ or install\) - NOT other top-level dirs
        $rel = [IO.Path]::GetRelativePath($root, $py.DirectoryName)
        $top = ($rel -split '[\\/]')[0]
        if ($top -and $top -ne ".") { Remove-Item (Join-Path $root $top) -Recurse -Force }
    }
    # uv leaves a cpython-* alias symlink/file at the install-dir root; it must
    # not end up inside the zip (dangling after relocation)
    Get-ChildItem $root -Filter "cpython-*" |
        Where-Object { -not $_.PSIsContainer } | Remove-Item -Force
    if (-not (Test-Path $RuntimePython)) { throw "portable runtime missing: $RuntimePython" }
}

if (-not (Test-Path bundled\entry_runner.py)) {
    Copy-Item packaging\entry_runner.py bundled\entry_runner.py -Force
}

if (-not (Test-Path bundled\serena_pkg\serena)) {
    Write-Host "Pre-installing serena into bundled\serena_pkg ..."
    if (Test-Path bundled\serena_pkg) { Remove-Item -Recurse -Force bundled\serena_pkg }
    & bundled\uv.exe pip install -q --python $RuntimePython --target bundled\serena_pkg "git+https://github.com/oraios/serena@$SerenaRef"
    if ($LASTEXITCODE -ne 0) { throw "serena pre-install failed" }
    if (-not (Test-Path bundled\serena_pkg\serena)) { throw "serena pre-install failed (serena package dir missing)" }
}

if (-not (Test-Path bundled\hub_pkg\fastmcp)) {
    Write-Host "Pre-installing fastmcp into bundled\hub_pkg (external MCP aggregation hub) ..."
    if (Test-Path bundled\hub_pkg) { Remove-Item -Recurse -Force bundled\hub_pkg }
    & bundled\uv.exe pip install -q --python $RuntimePython --target bundled\hub_pkg "fastmcp==$FastmcpVersion" "pywin32==$Pywin32Version"
    if ($LASTEXITCODE -ne 0) { throw "fastmcp pre-install failed" }
    if (-not (Test-Path bundled\hub_pkg\fastmcp)) { throw "fastmcp pre-install failed (fastmcp package dir missing)" }
}

if (-not (Test-Path bundled\mcpo_pkg\mcpo)) {
    Write-Host "Pre-installing mcpo into bundled\mcpo_pkg ..."
    if (Test-Path bundled\mcpo_pkg) { Remove-Item -Recurse -Force bundled\mcpo_pkg }
    & bundled\uv.exe pip install -q --python $RuntimePython --target bundled\mcpo_pkg mcpo
    if ($LASTEXITCODE -ne 0) { throw "mcpo pre-install failed" }
    if (-not (Test-Path bundled\mcpo_pkg\mcpo)) { throw "mcpo pre-install failed (mcpo package dir missing)" }
}

.\.venv\Scripts\pyinstaller codebridge.spec --noconfirm

# guard: onedir output must contain the real exe, not just our bundled tools
if (-not (Test-Path dist\CodeBridge\CodeBridge.exe)) {
    throw "dist\CodeBridge\CodeBridge.exe missing - PyInstaller onedir output unexpected"
}

# app/ ships as loose source next to the exe (excluded from the PYZ) so the
# in-app updater can replace .py files on disk; strip __pycache__ copies
$AppDst = "dist\CodeBridge\app"
if (Test-Path $AppDst) { Remove-Item -Recurse -Force $AppDst }
Copy-Item app $AppDst -Recurse -Force
Get-ChildItem $AppDst -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force

New-Item -ItemType Directory -Force dist\CodeBridge\bundled | Out-Null
Copy-Item bundled\frpc.exe, bundled\uv.exe, bundled\zrok2.exe, bundled\cloudflared.exe, bundled\entry_runner.py dist\CodeBridge\bundled\ -Force
# Strip __pycache__ from the COPIED runtime before manifest/patch generation:
# uv's installer leaves stale stdlib .pyc files whose bytes differ between
# builds, so the content-addressed manifest flagged them as "runtime changed"
# and every patch was forced into contains_runtime=True -> the in-app one-click
# updater (by design) refuses runtime patches and users had to grab the full
# zip even when only app/web/serena_pkg actually changed.
# remove stale copies first: Copy-Item -Recurse -Force would nest dir-in-dir on a rerun
foreach ($d in "runtime", "serena_pkg", "mcpo_pkg", "hub_pkg") {
    if (Test-Path "dist\CodeBridge\bundled\$d") { Remove-Item -Recurse -Force "dist\CodeBridge\bundled\$d" }
}
Copy-Item bundled\runtime, bundled\serena_pkg, bundled\mcpo_pkg, bundled\hub_pkg dist\CodeBridge\bundled\ -Recurse -Force
Get-ChildItem dist\CodeBridge\bundled -Recurse -Directory -Filter "__pycache__" | Remove-Item -Recurse -Force
# serena (pinned commit) ships serena/dashboard/ WITHOUT __init__.py (an
# implicit namespace package). That works on a CLEAN install, but an
# overwrite-style upgrade leaves the OLD serena/dashboard.py (single-file
# module from <=0.6.40) next to it -- and Python resolves the .py MODULE
# over a directory that lacks __init__.py, so `from
# serena.dashboard.dashboard_api import ...` dies with ModuleNotFoundError
# (v0.6.41 field report). Writing an empty __init__.py makes dashboard/ a
# REGULAR package, and regular packages always win over same-named .py
# files -- overwrite upgrades become immune to this stale-file conflict.
$DashDir = "dist\CodeBridge\bundled\serena_pkg\serena\dashboard"
if ((Test-Path $DashDir) -and -not (Test-Path "$DashDir\__init__.py")) {
    New-Item -ItemType File -Path "$DashDir\__init__.py" | Out-Null
    Write-Host "injected serena/dashboard/__init__.py (namespace -> regular package)"
}

Compress-Archive -Path dist\CodeBridge -DestinationPath CodeBridge-portable.zip -Force
Write-Host "Done -> CodeBridge-portable.zip"
