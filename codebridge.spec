# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for CodeBridge (run: pyinstaller codebridge.spec)

a = Analysis(
    ["app/main.py"],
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
    a.binaries,
    a.datas,
    name="CodeBridge",
    console=False,
    icon=None,
)
