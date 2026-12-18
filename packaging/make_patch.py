"""Content-addressed incremental release tooling.

Two subcommands:

  manifest  Walk a built dist/CodeBridge tree and emit a JSON manifest
            {version, files: {relpath: sha256}}. Published as a release
            asset so the NEXT release can diff against it.

  patch     Diff the current tree against the PREVIOUS release's manifest
            and emit a patch zip containing ONLY new/changed files plus
            PATCH_META.json (from/to version, files to remove, expected
            hashes of files that will be replaced, contains_runtime flag).

The patch zip stores paths relative to the install root (the CodeBridge/
directory), e.g. "app/version.py", "_internal/web/index.html".

Run by CI (build.yml) and locally; pure stdlib so it is unit-testable.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import zipfile
from pathlib import Path, PurePosixPath

RUNTIME_PREFIX = "bundled/runtime/"


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def build_manifest(dist_dir: Path, version: str = "") -> dict:
    files: dict[str, str] = {}
    for p in sorted(dist_dir.rglob("*")):
        if p.is_file():
            rel = p.relative_to(dist_dir).as_posix()
            files[rel] = sha256_file(p)
    return {"version": version, "files": files}


def safe_relpath(name: str) -> bool:
    """Patch paths must stay inside the install root."""
    if not name or name.startswith("/") or "\\" in name:
        return False
    parts = PurePosixPath(name).parts
    return ".." not in parts and ":" not in name


def build_patch(dist_dir: Path, prev_manifest: dict, from_ver: str,
                to_ver: str, out_path: Path) -> dict:
    cur = build_manifest(dist_dir, to_ver)["files"]
    prev: dict[str, str] = prev_manifest.get("files", {})

    changed = sorted(rel for rel, h in cur.items() if prev.get(rel) != h)
    removed = sorted(rel for rel in prev if rel not in cur)

    meta = {
        "from": from_ver,
        "to": to_ver,
        "files": changed,
        "old_hashes": {rel: prev[rel] for rel in changed if rel in prev},
        "remove": removed,
        "contains_runtime": any(rel.startswith(RUNTIME_PREFIX) for rel in changed),
    }
    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel in changed:
            zf.write(dist_dir / rel, rel)
        zf.writestr("PATCH_META.json",
                    json.dumps(meta, ensure_ascii=False, indent=1))
    return meta


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    m = sub.add_parser("manifest")
    m.add_argument("dist", type=Path)
    m.add_argument("--version", default="")
    m.add_argument("--out", type=Path, required=True)

    p = sub.add_parser("patch")
    p.add_argument("dist", type=Path)
    p.add_argument("--prev", type=Path, required=True)
    p.add_argument("--from", dest="from_ver", required=True)
    p.add_argument("--to", dest="to_ver", required=True)
    p.add_argument("--out", type=Path, required=True)

    args = ap.parse_args()
    if args.cmd == "manifest":
        manifest = build_manifest(args.dist, args.version)
        args.out.write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        print(f"manifest: {len(manifest['files'])} files -> {args.out}")
    else:
        prev = json.loads(args.prev.read_text(encoding="utf-8"))
        meta = build_patch(args.dist, prev, args.from_ver, args.to_ver, args.out)
        print(f"patch {meta['from']} -> {meta['to']}: "
              f"{len(meta['files'])} changed, {len(meta['remove'])} removed, "
              f"runtime={meta['contains_runtime']} -> {args.out}")


if __name__ == "__main__":
    main()
