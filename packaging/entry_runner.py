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

base = os.path.dirname(os.path.abspath(__file__))
if len(sys.argv) < 2:
    raise SystemExit("usage: entry_runner.py <tool-name> [args...]")
name = sys.argv[1]
pkg = os.path.join(base, f"{name}_pkg")
sys.path.insert(0, pkg)

from importlib.metadata import distributions  # noqa: E402

dist = None
ep = None
for d in distributions(path=[pkg]):
    for e in d.entry_points or []:
        if e.group == "console_scripts" and e.name == name:
            dist, ep = d, e
            break
    if dist:
        break
if ep is None:
    found = ", ".join(sorted({d.metadata["Name"] for d in distributions(path=[pkg])}))
    raise SystemExit(
        f"entry_runner: no console script '{name}' in {pkg} "
        f"(distributions present: {found or 'none'})"
    )

sys.argv = [name] + sys.argv[2:]
sys.exit(ep.load()())
