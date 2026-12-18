import json
import unittest
from pathlib import Path

from sonic_change.change_state_machine import simulate


PLAN_PATH = Path(__file__).resolve().parents[1] / "data" / "plans" / "image_upgrade_example.json"


def load_plan():
    return json.loads(PLAN_PATH.read_text(encoding="utf-8"))


class StateMachineTests(unittest.TestCase):
    def test_success_commits_every_target(self):
        result = simulate(load_plan(), "success")
        self.assertFalse(result["stopped"])
        self.assertEqual(set(result["states"].values()), {"COMMITTED"})
        self.assertFalse(result["device_commands_executed"])

    def test_canary_failure_rolls_back_and_stops(self):
        result = simulate(load_plan(), "canary-postcheck-fail")
        self.assertTrue(result["stopped"])
        self.assertEqual(result["states"]["leaf-a1"], "ROLLED_BACK")
        self.assertNotIn("leaf-a2", result["states"])

    def test_rollback_failure_requires_manual_recovery(self):
        result = simulate(load_plan(), "rollback-fail")
        self.assertTrue(result["stopped"])
        self.assertEqual(result["states"]["leaf-a1"], "COMMITTED")
        self.assertEqual(result["states"]["leaf-a2"], "MANUAL_RECOVERY_REQUIRED")
        self.assertNotIn("leaf-b2", result["states"])

    def test_reconnect_timeout_requires_oob_recovery(self):
        result = simulate(load_plan(), "reconnect-timeout")
        self.assertTrue(result["stopped"])
        self.assertEqual(result["states"]["leaf-a1"], "MANUAL_RECOVERY_REQUIRED")
        self.assertNotIn("leaf-a2", result["states"])

    def test_rolling_batch_failure_rolls_back_current_batch_and_stops(self):
        result = simulate(load_plan(), "rolling-batch-fail")
        self.assertTrue(result["stopped"])
        self.assertEqual(result["states"]["leaf-a1"], "COMMITTED")
        self.assertEqual(result["states"]["leaf-a2"], "ROLLED_BACK")
        self.assertEqual(result["states"]["leaf-b1"], "ROLLED_BACK")
        self.assertNotIn("leaf-b2", result["states"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
