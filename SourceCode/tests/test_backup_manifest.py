import json
import tempfile
import unittest
from pathlib import Path

from sonic_change.backup_manifest import create_manifest, verify_manifest, BackupManifestError, ensure_output_outside_root


class BackupManifestTests(unittest.TestCase):
    def make_backup(self, root: Path):
        (root / "frr").mkdir(parents=True)
        (root / "config_db.json").write_text('{"DEVICE_METADATA":{}}', encoding="utf-8")
        (root / "sonic-environment").write_text("PLATFORM=test\nHWSKU=test\n", encoding="utf-8")
        (root / "sonic_version.yml").write_text("build_version: test\n", encoding="utf-8")
        (root / "frr" / "frr.conf").write_text("router bgp 65000\n", encoding="utf-8")

    def test_create_and_verify_manifest(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "backup"
            root.mkdir()
            self.make_backup(root)
            manifest_path = Path(temp) / "manifest.json"
            manifest = create_manifest(root, ["frr/frr.conf"])
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            result = verify_manifest(root, manifest_path)
            self.assertTrue(result["passed"])
            self.assertEqual(result["status"], "VERIFIED")

    def test_modified_file_is_detected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "backup"
            root.mkdir()
            self.make_backup(root)
            manifest_path = Path(temp) / "manifest.json"
            manifest_path.write_text(json.dumps(create_manifest(root)), encoding="utf-8")
            (root / "config_db.json").write_text('{"changed":true}', encoding="utf-8")
            result = verify_manifest(root, manifest_path)
            self.assertFalse(result["passed"])
            self.assertIn("config_db.json", result["changed"])

    def test_missing_required_file_is_reported(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "backup"
            root.mkdir()
            (root / "config_db.json").write_text("{}", encoding="utf-8")
            result = create_manifest(root)
            self.assertEqual(result["status"], "INCOMPLETE")
            self.assertIn("sonic-environment", result["missing_required"])

    def test_extra_file_is_detected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "backup"
            root.mkdir()
            self.make_backup(root)
            manifest_path = Path(temp) / "manifest.json"
            manifest_path.write_text(json.dumps(create_manifest(root)), encoding="utf-8")
            (root / "unexpected.txt").write_text("unexpected", encoding="utf-8")
            result = verify_manifest(root, manifest_path)
            self.assertFalse(result["passed"])
            self.assertIn("unexpected.txt", result["added"])

    def test_manifest_cannot_be_written_inside_backup_root(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp) / "backup"
            root.mkdir()
            with self.assertRaises(BackupManifestError):
                ensure_output_outside_root(root, root / "manifest.json")


if __name__ == "__main__":
    unittest.main(verbosity=2)
