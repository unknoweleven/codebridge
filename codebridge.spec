# -*- mode: python ; coding: utf-8 -*-
# PyInstaller spec for CodeBridge (run: pyinstaller codebridge.spec)
# onedir mode -> dist/CodeBridge/ with CodeBridge.exe + _internal/ + web/;
# much faster startup than onefile and fewer antivirus false positives.

a = Analysis(
    ["run_app.py"],
    pathex=["."],
    datas=[("web", "web"), ("packaging/update_helper.py", ".")],
    binaries=[],
    # app/ ships as LOOSE source next to the exe so incremental updates can
    # replace .py files on disk; importing it here would freeze it into PYZ
    excludes=["app"],
    # app/ is excluded, so its dependency closure is NOT scanned - every
    # third-party package app/ imports must be listed here or the frozen exe
    # dies with ModuleNotFoundError when importing the loose app package
    # (fastapi was previously pulled in only via app.main and vanished)
    hiddenimports=[
        # third-party
        "fastapi", "fastapi.staticfiles", "fastapi.responses",
        "uvicorn", "uvicorn.logging", "uvicorn.loops", "uvicorn.protocols",
        "pydantic", "yaml", "fastmcp", "pystray", "pystray._win32",
        "PIL", "webview",
        # stdlib used only by the (excluded) app package - PyInstaller prunes
        # the stdlib the same way, so these must be pinned explicitly
        "argparse", "asyncio", "atexit", "base64", "collections", "copy",
        "hashlib", "hmac", "html", "json", "os", "pathlib", "platform",
        "queue", "re", "secrets", "shlex", "shutil", "signal", "socket",
        "sqlite3", "ssl", "subprocess", "sys", "threading", "time",
        "traceback", "typing", "urllib.error", "urllib.parse",
        "urllib.request", "webbrowser", "zipfile", "multiprocessing",
    ],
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
