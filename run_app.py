"""PyInstaller entry point.

app.main uses package-relative imports, so PyInstaller must not treat it as a
top-level script. This wrapper imports the package normally and forwards
command-line arguments (--headless etc.) untouched.
"""
import multiprocessing

from app.main import main

if __name__ == "__main__":
    multiprocessing.freeze_support()  # required on frozen Windows builds
    main()
