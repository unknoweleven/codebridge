# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for CodeBridge (run: pyinstaller codebridge.spec)
# onedir mode -> dist/CodeBridge/ with CodeBridge.exe + _internal/ + web/;
# much faster startup than onefile and fewer antivirus false positives.

a = Analysis(
    ["run_app.py"],
    pathex=["."],
    datas=[("web", "web")],
    binaries=[],
    hiddenimports=["uvicorn.logging", "uvicorn.loops", "uvicorn.protocols",
                   "pystray._win32"],
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="CodeBridge",
    console=False,
    icon=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="CodeBridge",
)
