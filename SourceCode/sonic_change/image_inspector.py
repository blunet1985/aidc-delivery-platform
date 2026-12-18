#!/usr/bin/env python3
"""Offline SONiC installer-image inspector. Never executes the image."""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import tarfile
from pathlib import Path
from typing import Any


VERSION_RE = re.compile(rb'^image_version=["\']?([^"\'\r\n]+)', re.MULTILINE)
VENDOR_MARKER = b"SONiC Huawei RPM Package"
def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_platforms_asic(handle) -> tuple[list[str], str]:
    """Stream the image tar payload; never load a full SONiC image into RAM."""
    try:
        with tarfile.open(fileobj=handle, mode="r|*") as archive:
            for member in archive:
                normalized_name = member.name.removeprefix("./")
                if normalized_name == "installer/platforms_asic":
                    extracted = archive.extractfile(member)
                    if extracted is None:
                        return [], "member_not_readable"
                    if member.size > 4 * 1024 * 1024:
                        return [], "platforms_asic_unexpectedly_large"
                    text = extracted.read(4 * 1024 * 1024 + 1).decode("utf-8", errors="replace")
                    platforms = sorted({
                        line.strip()
                        for line in text.splitlines()
                        if line.strip() and not line.lstrip().startswith("#")
                    })
                    return platforms, "found"
    except (tarfile.TarError, OSError):
        return [], "tar_payload_unreadable"
    return [], "platforms_asic_member_missing"

def inspect_image(image_path: str | Path, expected_platform: str | None = None) -> dict[str, Any]:
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(path)

    with path.open("rb") as handle:
        header = handle.read(4096)
        handle.seek(0)
        payload_offset: int | None = None
        bytes_scanned = 0
        while True:
            line = handle.readline()
            if not line:
                break
            bytes_scanned += len(line)
            if line.rstrip(b"\r\n") == b"exit_marker":
                payload_offset = handle.tell()
                break
            if bytes_scanned > 1024 * 1024:
                break

        version_match = VERSION_RE.search(header)
        image_version = version_match.group(1).decode("utf-8", errors="replace") if version_match else None
        if payload_offset is not None:
            platforms, platform_status = _read_platforms_asic(handle)
        else:
            platforms, platform_status = [], "exit_marker_missing"

    platform_match: bool | None
    if expected_platform is None or platform_status != "found":
        platform_match = None
    else:
        platform_match = expected_platform in platforms

    vendor_specific = VENDOR_MARKER in header
    complete = bool(image_version and payload_offset is not None and platform_status == "found")

    return {
        "image_path": str(path.resolve()),
        "size_bytes": path.stat().st_size,
        "sha256": _sha256(path),
        "image_version": image_version,
        "exit_marker_found": payload_offset is not None,
        "platforms_asic_status": platform_status,
        "platforms_asic": platforms,
        "expected_platform": expected_platform,
        "platform_match": platform_match,
        "vendor_installer_marker_present": vendor_specific,
        "installer_path_assessment": (
            "vendor-specific installer branch requires separate review"
            if vendor_specific
            else "generic installer path candidate; still review the exact target build"
        ),
        "hwsku_sai_sdk_compatibility": "not proven by this header/platform list; requires target-image metadata and vendor release evidence",
        "status": "METADATA_EXTRACTED_REVIEW_REQUIRED" if complete else "INCOMPLETE_FAIL_CLOSED",
        "safety": {
            "image_executed": False,
            "installed": False,
            "switch_accessed": False,
        },
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Inspect a SONiC .bin image without executing or installing it")
    parser.add_argument("--image", required=True, help="local SONiC installer image path")
    parser.add_argument("--expected-platform", help="exact target platform identifier")
    args = parser.parse_args()
    try:
        result = inspect_image(args.image, args.expected_platform)
    except (OSError, ValueError) as exc:
        print(f"IMAGE INSPECTION ERROR: {exc}", file=sys.stderr)
        return 2

    print(json.dumps(result, ensure_ascii=False, indent=2))
    if result["status"] != "METADATA_EXTRACTED_REVIEW_REQUIRED":
        return 2
    if args.expected_platform and result["platform_match"] is not True:
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
