import io
import tarfile
import tempfile
import unittest
from pathlib import Path

from sonic_change.image_inspector import inspect_image


def make_sonic_image(path: Path, platforms: str = "x86_64-test-platform\n", vendor: bool = False, filler_bytes: int = 0, dot_prefix: bool = False):
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as archive:
        if filler_bytes:
            filler = b"x" * filler_bytes
            filler_info = tarfile.TarInfo("payload/filler.bin")
            filler_info.size = len(filler)
            archive.addfile(filler_info, io.BytesIO(filler))
        data = platforms.encode()
        member_name = "./installer/platforms_asic" if dot_prefix else "installer/platforms_asic"
        info = tarfile.TarInfo(member_name)
        info.size = len(data)
        archive.addfile(info, io.BytesIO(data))
    prefix = b"#!/bin/bash\n"
    if vendor:
        prefix += b"# SONiC Huawei RPM Package\n"
    prefix += b'image_version="SONiC-OS-test_1.0"\nexit_marker\n'
    path.write_bytes(prefix + buffer.getvalue())


class ImageInspectorTests(unittest.TestCase):
    def test_extracts_version_platform_and_hash(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "test.bin"
            make_sonic_image(path)
            result = inspect_image(path, "x86_64-test-platform")
            self.assertEqual(result["image_version"], "SONiC-OS-test_1.0")
            self.assertEqual(result["platform_match"], True)
            self.assertEqual(len(result["sha256"]), 64)
            self.assertEqual(result["status"], "METADATA_EXTRACTED_REVIEW_REQUIRED")
            self.assertFalse(result["safety"]["image_executed"])

    def test_streams_large_image_payload_and_accepts_dot_prefix(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "large.bin"
            make_sonic_image(path, filler_bytes=2 * 1024 * 1024, dot_prefix=True)
            result = inspect_image(path, "x86_64-test-platform")
            self.assertEqual(result["platform_match"], True)
            self.assertEqual(result["platforms_asic_status"], "found")

    def test_platform_mismatch_is_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "test.bin"
            make_sonic_image(path)
            result = inspect_image(path, "x86_64-other-platform")
            self.assertFalse(result["platform_match"])

    def test_vendor_marker_requires_separate_installer_review(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "vendor.bin"
            make_sonic_image(path, vendor=True)
            result = inspect_image(path)
            self.assertTrue(result["vendor_installer_marker_present"])
            self.assertIn("vendor-specific", result["installer_path_assessment"])

    def test_missing_platform_member_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "incomplete.bin"
            path.write_bytes(b'#!/bin/bash\nimage_version="test"\nexit_marker\nnot-a-tar')
            result = inspect_image(path, "x86_64-test-platform")
            self.assertEqual(result["status"], "INCOMPLETE_FAIL_CLOSED")
            self.assertIsNone(result["platform_match"])

    def test_missing_file_is_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(FileNotFoundError):
                inspect_image(Path(temp) / "missing.bin")


if __name__ == "__main__":
    unittest.main(verbosity=2)
