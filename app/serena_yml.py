"""Manage Serena's per-project config file (.serena/project.yml).

CodeBridge owns only three keys there — excluded_tools, read_only and
ignored_paths (exposed in the UI as per-project Serena advanced settings).
Everything else in the file (language, etc.) belongs to Serena/the user and is
preserved byte-for-byte unless one of our keys changes.
"""
from __future__ import annotations

import os
from pathlib import Path

import yaml

OWNED_KEYS = ("excluded_tools", "read_only", "ignored_paths")


def _as_list(value) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [part.strip() for part in value.split(",") if part.strip()]
    return [str(part).strip() for part in value if str(part).strip()]


def _desired(project: dict) -> dict:
    return {
        "excluded_tools": _as_list(project.get("serena_excluded_tools")),
        "read_only": bool(project.get("serena_read_only")),
        "ignored_paths": _as_list(project.get("serena_ignored_paths")),
    }


def sync_serena_project_config(project: dict) -> str:
    """Sync <project path>/.serena/project.yml with the project's advanced
    settings. Returns a short human-readable result for the serena log."""
    base = (project.get("path") or "").strip()
    if not base or not os.path.isdir(base):
        return "serena project.yml: skipped (path missing)"
    wanted = _desired(project)
    nothing_to_set = not wanted["excluded_tools"] and not wanted["read_only"] \
        and not wanted["ignored_paths"]
    yml_path = Path(base) / ".serena" / "project.yml"
    if not yml_path.exists():
        if nothing_to_set:
            return "serena project.yml: not present, nothing to configure"
        data: dict = {}
    else:
        try:
            data = yaml.safe_load(yml_path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError:
            return "serena project.yml: exists but unparseable; left untouched"
        if not isinstance(data, dict):
            return "serena project.yml: unexpected format; left untouched"

    changed = False
    for key, value in wanted.items():
        if value:
            if data.get(key) != value:
                data[key] = value
                changed = True
        elif data.get(key):
            # only treat as a change when the file currently holds a non-empty
            # value; Serena's template ships empty defaults (excluded_tools: [],
            # read_only: false) and clearing must not rewrite those needlessly
            data.pop(key)
            changed = True
    if not changed:
        return "serena project.yml: already up to date"
    yml_path.parent.mkdir(parents=True, exist_ok=True)
    yml_path.write_text(
        yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
        encoding="utf-8",
    )
    parts = []
    if wanted["excluded_tools"]:
        parts.append(f"excluded_tools={wanted['excluded_tools']}")
    if wanted["read_only"]:
        parts.append("read_only=True")
    if wanted["ignored_paths"]:
        parts.append(f"ignored_paths={wanted['ignored_paths']}")
    return "serena project.yml: updated (" + ", ".join(parts) + ")"
