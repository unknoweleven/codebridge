"""Generic console-script launcher for the portable (relocatable) layout.

The portable build ships:
  bundled/runtime/python.exe   full CPython runtime (via uv python install)
  bundled/<name>_pkg/          pip --target install of the tool + its deps
  bundled/entry_runner.py      this file

venv exe launchers are NOT relocatable (pyvenv.cfg embeds the build machine's
absolute paths), so we run everything through the bundled interpreter with a
sys.path insert instead. argv: entry_runner.py <tool-name> [tool args...]

Note: the console-script name is NOT always the distribution name (serena's
distribution is "serena_agent"), so we scan every dist-info in the package
tree for the one that owns the requested script.
"""
import os
import sys


def prepare_pkg_path(pkg: str) -> None:
    """Put a pip --target tree on sys.path the way a real site-packages
    directory would be treated.

    A bare sys.path.insert is NOT enough: packages like pywin32 ship a .pth
    file that wires up win32/win32.lib, and .pth files are only executed for
    site directories - without this, `import pywintypes` fails with
    ModuleNotFoundError (which is exactly what happened on Windows).
    """
    if pkg not in sys.path:
        sys.path.insert(0, pkg)
    import site

    site.addsitedir(pkg)  # adds pkg (if missing) AND executes its *.pth files
    dll = os.path.join(pkg, "pywin32_system32")
    if os.path.isdir(dll) and hasattr(os, "add_dll_directory"):
        try:
            os.add_dll_directory(dll)
        except OSError:
            pass


def find_console_script(pkg: str, name: str):
    from importlib.metadata import distributions

    for d in distributions(path=[pkg]):
        for e in d.entry_points or []:
            if e.group == "console_scripts" and e.name == name:
                return e
    return None


def main(argv: list[str]) -> int:
    base = os.path.dirname(os.path.abspath(__file__))
    if len(argv) < 2:
        raise SystemExit("usage: entry_runner.py <tool-name> [args...]")
    name = argv[1]
    pkg = os.path.join(base, f"{name}_pkg")
    prepare_pkg_path(pkg)
    ep = find_console_script(pkg, name)
    if ep is None:
        from importlib.metadata import distributions

        found = ", ".join(
            sorted({d.metadata["Name"] for d in distributions(path=[pkg])})
        )
        raise SystemExit(
            f"entry_runner: no console script '{name}' in {pkg} "
            f"(distributions present: {found or 'none'})"
        )
    sys.argv = [name] + argv[2:]
    return ep.load()()


if __name__ == "__main__":
    sys.exit(main(sys.argv))
