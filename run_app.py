"""PyInstaller entry point.

app.main uses package-relative imports, so PyInstaller must not treat it as a
top-level script. This wrapper imports the package normally and forwards
command-line arguments (--headless etc.) untouched.
"""
import multiprocessing
import os
import sys


def ensure_stdio() -> None:
    """PyInstaller windowed builds (console=False) have sys.stdout/stderr =
    None; uvicorn's default log formatter then crashes on isatty(). Point
    them at the null device — component logs stay visible in the app's own
    log panel."""
    for name in ("stdout", "stderr"):
        if getattr(sys, name, None) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))


ensure_stdio()

# clear Mark-of-the-Web on release-zip installs before pythonnet/CLR loads
if sys.platform == "win32":
    from app.win_unblock import self_unblock

    self_unblock()

from app.main import main  # noqa: E402  (after stdio guard on purpose)

if __name__ == "__main__":
    multiprocessing.freeze_support()  # required on frozen Windows builds
    main()
