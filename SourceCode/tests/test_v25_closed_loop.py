"""Offline unit/negative tests for AIDC V2.5 Dual-Entry Closed-Loop Delivery Platform."""

from __future__ import annotations

from pathlib import Path
import unittest

from aidc_pipeline.compiler import (
    ProjectValidationError,
    build_quick_clos_project,
    compile_project,
)
from aidc_pipeline.executor_inspector import ExecutionError
from aidc_pipeline.hardware_ledger import (
    PortResolutionError,
    compute_subgroup_breakout_plan,
    resolve_switch_port,
)
from aidc_pipeline.llm_orchestrator import (
    execute_approved_canary_rollout,
    parse_natural_language_intent,
    prepare_delivery_plan_with_token,
)
from aidc_pipeline.stage0_onboarding import (
    PROTECTED_SYSTEM_TABLES,
    WIPE_ENTIRE_BUSINESS_TABLES_ORDERED,
    build_sonic_ztp_json,
    build_sonic_ztp_provision_script,
    expand_ip_targets,
    generate_ztp_dnsmasq_template,
    register_ztp_callback,
)
from aidc_pipeline.web_server import build_live_sandbox_preset


class ClosedLoopV25Tests(unittest.TestCase):
    def setUp(self) -> None:
        import os, tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_rt = os.environ.get("AIDC_RUNTIME_DIR")
        self._prev_runs = os.environ.get("AIDC_RUNS_DIR")
        os.environ["AIDC_RUNTIME_DIR"] = str(Path(self._tmp.name) / "runtime_state")
        os.environ["AIDC_RUNS_DIR"] = str(Path(self._tmp.name) / "runs")

    def tearDown(self) -> None:
        import os
        if self._prev_rt is None:
            os.environ.pop("AIDC_RUNTIME_DIR", None)
        else:
            os.environ["AIDC_RUNTIME_DIR"] = self._prev_rt
        if self._prev_runs is None:
            os.environ.pop("AIDC_RUNS_DIR", None)
        else:
            os.environ["AIDC_RUNS_DIR"] = self._prev_runs
        self._tmp.cleanup()
    def test_exact_silkscreen_collision_guard(self) -> None:
        p_child = resolve_switch_port("DGE1/1", 200)
        p_cage11 = resolve_switch_port("DGE11", 400)
        self.assertEqual(p_child["sonic_port"], "Ethernet0")
        self.assertEqual(p_cage11["sonic_port"], "Ethernet40")
        with self.assertRaises(PortResolutionError):
            resolve_switch_port("DGE1", 200)

    def test_subgroup_breakout_pairing_enforced(self) -> None:
        r1 = resolve_switch_port("DGE1/1", 200)
        r2 = resolve_switch_port("DGE2", 400)
        with self.assertRaisesRegex(PortResolutionError, "Subgroup 1"):
            compute_subgroup_breakout_plan([r1, r2])

        plan = compute_subgroup_breakout_plan([r1])
        self.assertEqual([x["panel_cage"] for x in plan], ["DGE1", "DGE2"])
        self.assertTrue(plan[0]["carries_active_link"])
        self.assertFalse(plan[1]["carries_active_link"])

    def test_duplicate_switch_port_rejected(self) -> None:
        doc = build_live_sandbox_preset()
        doc["links"][1]["z_port"] = "DGE121"
        with self.assertRaisesRegex(ProjectValidationError, "端口占用冲突"):
            compile_project(doc)

    def test_quick_clos_400g_and_200g_compile_cleanly(self) -> None:
        for spd in (400, 200):
            proj = build_quick_clos_project(
                {
                    "project_name": f"Test_{spd}G",
                    "leaf_count": 2,
                    "spine_count": 2,
                    "server_count": 4,
                    "speed_gbps": spd,
                    "use_lag_access": True,
                    "enable_monitor_link": True,
                }
            )
            compiled = compile_project(proj)
            self.assertEqual(len(compiled["per_device"]), 4)
            leaf1_cfg = compiled["per_device"]["leaf_1"]["config_db_patch"]
            self.assertIn("BUFFER_PG", leaf1_cfg)
            self.assertIn("SWITCH", leaf1_cfg)
            self.assertIn("MONITOR_LINK", leaf1_cfg)

    def test_stage0_ztp_and_ip_expansion_and_safety_order(self) -> None:
        self.assertIn("MGMT_INTERFACE", PROTECTED_SYSTEM_TABLES)
        self.assertIn("USER_TABLE", PROTECTED_SYSTEM_TABLES)
        self.assertEqual(set(PROTECTED_SYSTEM_TABLES) & set(WIPE_ENTIRE_BUSINESS_TABLES_ORDERED), set())
        self.assertLess(
            WIPE_ENTIRE_BUSINESS_TABLES_ORDERED.index("BRIDGE"),
            WIPE_ENTIRE_BUSINESS_TABLES_ORDERED.index("VXLAN_TUNNEL"),
        )

        ctrl = "http://" + "ztp-controller.oob:8788"
        zjson = build_sonic_ztp_json(ctrl, ctrl + "/fw/sonic.bin")
        self.assertIn("01-firmware-align", zjson["ztp"])
        self.assertIn("02-aidc-day0-onboarding", zjson["ztp"])
        zscript = build_sonic_ztp_provision_script(ctrl)
        self.assertIn("/api/ztp/callback", zscript)
        dns_cfg = generate_ztp_dnsmasq_template()
        self.assertIn("dhcp-option=239,", dns_cfg)

        cb = register_ztp_callback({"serial": "TESTSN001", "mgmt_ip": "10.200.0.51", "hostname": "ztp-leaf-01"})
        self.assertEqual(cb["status"], "REGISTERED")
        ips = expand_ip_targets("198.51.100.28-30")
        self.assertEqual(ips, ["198.51.100.28", "198.51.100.29", "198.51.100.30"])

    def test_llm_natural_language_parser_and_token_gate(self) -> None:
        parsed = parse_natural_language_intent(
            "2台Spine 4台Leaf 8台GPU服务器，200G拆分，开BFD、LAG和Monitor-Link，互联池10.88.0.0/24"
        )
        self.assertEqual(parsed["parsed_mode"], "CLOS_GENERATED")
        proj = parsed["project"]
        roles = [d["role"] for d in proj["devices"]]
        self.assertEqual(roles.count("spine"), 2)
        self.assertEqual(roles.count("leaf"), 4)
        self.assertEqual(roles.count("server"), 8)
        self.assertEqual(proj["links"][0]["speed_gbps"], 200)

        plan = prepare_delivery_plan_with_token(proj, {})
        self.assertTrue(plan["approval_token"].startswith("APPR-"))
        with self.assertRaisesRegex(ExecutionError, "审批令牌校验失败"):
            execute_approved_canary_rollout("APPR-WRONGTOKEN")


if __name__ == "__main__":
    unittest.main(verbosity=2)
