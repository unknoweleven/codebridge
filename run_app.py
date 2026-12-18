"""PyInstaller entry point.

app.main uses package-relative imports, so PyInstaller must not treat it as a
top-level script. This wrapper imports the package normally and forwards
command-line arguments (--headless etc.) untouched.

app/ ships as LOOSE source files next to CodeBridge.exe (NOT inside the
frozen PYZ): in-app incremental updates replace .py files on disk, which is
impossible while they live inside the executable. The spec excludes the
app package; this bootstrap puts the exe directory on sys.path so the real
package is imported from disk.
"""
import multiprocessing
import os
import sys

if getattr(sys, "frozen", False):
    _here = os.path.dirname(os.path.abspath(sys.executable))
    if _here not in sys.path:
        sys.path.insert(0, _here)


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
if sys.platform == "win32" and getattr(sys, "frozen", False):
    from app.win_unblock import self_unblock, unblock_tree

    self_unblock()
    # a fresh in-app update may drop new files carrying Mark-of-the-Web even
    # when the exe itself is already clean (self_unblock's fast path would
    # otherwise skip the sweep) - patched files must never stay blocked
    unblock_tree(os.path.dirname(os.path.abspath(sys.executable)))

from app.main import main  # noqa: E402  (after stdio guard on purpose)

if __name__ == "__main__":
    multiprocessing.freeze_support()  # required on frozen Windows builds
    main()
