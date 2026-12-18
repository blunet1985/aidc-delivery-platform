#!/usr/bin/env python3
"""Create and verify manifests for staged SONiC config backups.

This tool is intended for a backup already staged on the controller.
It does not connect to switches and never prints file contents.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


DEFAULT_REQUIRED = ["config_db.json", "sonic-environment", "sonic_version.yml"]


class BackupManifestError(ValueError):
    pass


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def scan_tree(root: Path) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for current, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        current_path = Path(current)
        kept_dirs: list[str] = []
        for name in sorted(dirnames):
            path = current_path / name
            rel = path.relative_to(root).as_posix()
            st = path.lstat()
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISLNK(st.st_mode):
                entries.append({
                    "path": rel,
                    "type": "symlink",
                    "mode": oct(mode),
                    "target": os.readlink(path),
                })
            else:
                entries.append({
                    "path": rel,
                    "type": "directory",
                    "mode": oct(mode),
                })
                kept_dirs.append(name)
        dirnames[:] = kept_dirs

        for name in sorted(filenames):
            path = current_path / name
            rel = path.relative_to(root).as_posix()
            st = path.lstat()
            mode = stat.S_IMODE(st.st_mode)
            if stat.S_ISLNK(st.st_mode):
                entries.append({
                    "path": rel,
                    "type": "symlink",
                    "mode": oct(mode),
                    "target": os.readlink(path),
                })
            elif stat.S_ISREG(st.st_mode):
                entries.append({
                    "path": rel,
                    "type": "file",
                    "mode": oct(mode),
                    "size_bytes": st.st_size,
                    "sha256": sha256_file(path),
                })
            else:
                entries.append({
                    "path": rel,
                    "type": "special",
                    "mode": oct(mode),
                })
    return sorted(entries, key=lambda item: item["path"])


def ensure_output_outside_root(root: str | Path, output: str | Path) -> Path:
    base = Path(root).resolve()
    output_path = Path(output).resolve()
    if output_path == base or base in output_path.parents:
        raise BackupManifestError("manifest output must be outside the backup root")
    return output_path


def create_manifest(root: str | Path, required: list[str] | None = None) -> dict[str, Any]:
    base = Path(root).resolve()
    if not base.is_dir():
        raise BackupManifestError(f"backup root is not a directory: {base}")
    required_paths = sorted(set(DEFAULT_REQUIRED + (required or [])))
    entries = scan_tree(base)
    entry_map = {entry["path"]: entry for entry in entries}
    missing_required = [path for path in required_paths if entry_map.get(path, {}).get("type") != "file"]
    total_bytes = sum(entry.get("size_bytes", 0) for entry in entries if entry["type"] == "file")
    return {
        "schema_version": 1,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_label": "staged-sonic-config-backup",
        "required_paths": required_paths,
        "entry_count": len(entries),
        "file_count": sum(1 for entry in entries if entry["type"] == "file"),
        "total_file_bytes": total_bytes,
        "missing_required": missing_required,
        "status": "INCOMPLETE" if missing_required else "MANIFEST_CREATED",
        "entries": entries,
    }


def verify_manifest(root: str | Path, manifest_path: str | Path) -> dict[str, Any]:
    base = Path(root).resolve()
    if not base.is_dir():
        raise BackupManifestError(f"backup root is not a directory: {base}")
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    if manifest.get("schema_version") != 1:
        raise BackupManifestError("unsupported manifest schema_version")

    expected_entries = {item["path"]: item for item in manifest.get("entries", [])}
    actual_list = scan_tree(base)
    actual_entries = {item["path"]: item for item in actual_list}

    missing = sorted(set(expected_entries) - set(actual_entries))
    added = sorted(set(actual_entries) - set(expected_entries))
    changed = sorted(
        path for path in set(expected_entries) & set(actual_entries)
        if expected_entries[path] != actual_entries[path]
    )
    required_missing = sorted(
        path for path in manifest.get("required_paths", [])
        if actual_entries.get(path, {}).get("type") != "file"
    )
    passed = not (missing or added or changed or required_missing)
    return {
        "status": "VERIFIED" if passed else "MISMATCH",
        "passed": passed,
        "expected_entry_count": len(expected_entries),
        "actual_entry_count": len(actual_entries),
        "missing": missing,
        "added": added,
        "changed": changed,
        "missing_required": required_missing,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate staged SONiC backup integrity using file hashes")
    sub = parser.add_subparsers(dest="action", required=True)

    create = sub.add_parser("create")
    create.add_argument("--root", required=True)
    create.add_argument("--output", required=True)
    create.add_argument("--required", action="append", default=[])

    verify = sub.add_parser("verify")
    verify.add_argument("--root", required=True)
    verify.add_argument("--manifest", required=True)

    args = parser.parse_args()
    try:
        if args.action == "create":
            root = Path(args.root).resolve()
            output = ensure_output_outside_root(root, args.output)
            manifest = create_manifest(root, args.required)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            print(json.dumps({k: v for k, v in manifest.items() if k != "entries"}, ensure_ascii=False, indent=2))
            return 0 if manifest["status"] == "MANIFEST_CREATED" else 2

        result = verify_manifest(args.root, args.manifest)
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["passed"] else 3
    except (OSError, json.JSONDecodeError, BackupManifestError) as exc:
        print(f"BACKUP MANIFEST ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
