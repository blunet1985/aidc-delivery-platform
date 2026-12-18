import copy
import json
import unittest
from pathlib import Path

from sonic_change.change_planner import PlanError, build_plan

PLAN_PATH = Path(__file__).resolve().parents[1] / "data" / "plans" / "image_upgrade_example.json"


def load_plan():
    return json.loads(PLAN_PATH.read_text(encoding="utf-8"))


def make_ready(plan):
    for section in ("change_control", "preflight", "artifact", "rollback", "traffic"):
        for key, value in list(plan[section].items()):
            if isinstance(value, bool):
                plan[section][key] = True
    return plan


class ChangePlannerTests(unittest.TestCase):
    def test_example_is_blocked_by_missing_evidence(self):
        result = build_plan(load_plan())
        self.assertFalse(result["ready_for_canary_review"])
        self.assertGreater(len(result["blocking_gates"]), 0)
        self.assertFalse(result["execution_implemented"])

    def test_canary_is_always_first_and_alone(self):
        result = build_plan(load_plan())
        self.assertEqual(result["batches"][0]["stage"], "CANARY")
        self.assertEqual(result["batches"][0]["hosts"], ["leaf-a1"])

    def test_same_redundancy_group_never_appears_twice_in_a_batch(self):
        result = build_plan(load_plan())
        for batch in result["batches"]:
            self.assertEqual(len(batch["redundancy_groups"]), len(set(batch["redundancy_groups"])))

    def test_same_failure_domain_never_appears_twice_in_a_batch(self):
        result = build_plan(load_plan())
        for batch in result["batches"]:
            self.assertEqual(len(batch["failure_domains"]), len(set(batch["failure_domains"])))

    def test_ready_plan_requires_all_evidence(self):
        result = build_plan(make_ready(load_plan()))
        self.assertTrue(result["ready_for_canary_review"])
        self.assertEqual(result["blocking_gates"], [])

    def test_duplicate_host_is_rejected(self):
        plan = load_plan()
        plan["targets"].append(copy.deepcopy(plan["targets"][0]))
        with self.assertRaises(PlanError):
            build_plan(plan)

    def test_multiple_canaries_are_rejected(self):
        plan = load_plan()
        plan["targets"][1]["canary"] = True
        with self.assertRaises(PlanError):
            build_plan(plan)

    def test_non_one_unavailable_per_group_is_rejected(self):
        plan = load_plan()
        plan["execution"]["max_unavailable_per_group"] = 2
        with self.assertRaises(PlanError):
            build_plan(plan)

    def test_invalid_sha256_is_rejected(self):
        plan = load_plan()
        plan["artifact"]["sha256"] = "not-a-real-hash"
        with self.assertRaises(PlanError):
            build_plan(plan)

    def test_unknown_operation_is_rejected(self):
        plan = load_plan()
        plan["operation"] = "arbitrary_shell"
        with self.assertRaises(PlanError):
            build_plan(plan)


if __name__ == "__main__":
    unittest.main(verbosity=2)
