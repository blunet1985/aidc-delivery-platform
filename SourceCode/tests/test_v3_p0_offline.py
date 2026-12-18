"""Reproducible unit & mutation tests covering V3.0 P0-A (G01-G06 & R1-R6) offline acceptance criteria."""

from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from aidc_v3_p0.offline_importer import (
    audit_offline_bundle,
    canonical_sha256,
    file_sha256,
    run_offline_import,
)

_LOCAL_ARCH = Path(__file__).resolve().parents[1] / "data"
ARCH_ROOT = Path(
    os.environ.get(
        "AIDC_V3_ARCH_ROOT",
        str(_LOCAL_ARCH if _LOCAL_ARCH.is_dir() else "/opt/aidc/handoff_packages/AIDC_V3_Architecture_20261217"),
    )
)
SAMPLE_SRC = ARCH_ROOT / "sample"


def _rehash_sample_dir(tdir: Path) -> None:
    """Recompute semantic digests and file SHA256 manifest in a temporary mutated bundle."""
    bpath = tdir / "bundle.json"
    bobj = json.loads(bpath.read_text(encoding="utf-8"))
    iobj = json.loads((tdir / "engineering_intent.json").read_text(encoding="utf-8"))
    mobj = json.loads((tdir / "mapping.json").read_text(encoding="utf-8"))
    pobj = json.loads((tdir / "hardware_profile.reference.json").read_text(encoding="utf-8"))
    iobj["mapping_sha256"] = canonical_sha256(mobj)
    iobj["profile_sha256"] = canonical_sha256(pobj)
    (tdir / "engineering_intent.json").write_text(json.dumps(iobj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    bobj["intent_sha256"] = canonical_sha256(iobj)
    bobj["mapping_sha256"] = canonical_sha256(mobj)
    bobj["profile_sha256"] = canonical_sha256(pobj)
    bobj["files"] = {rel_k: file_sha256(tdir / rel_k) for rel_k in bobj["files"]}
    bpath.write_text(json.dumps(bobj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


class V3P0OfflineAcceptanceTests(unittest.TestCase):
    def test_g01_bundle_digests_schema_posix_paths_and_blocked_preflight(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out_json = Path(tmp) / "out" / "import_report.json"
            rep = run_offline_import(SAMPLE_SRC, output_report_path=out_json)

            self.assertEqual(rep["contract_version"], "3.0-p0.1")
            self.assertTrue(rep["run_id"].startswith("p0a-"))
            self.assertEqual(rep["project_id"], "AIDC_QoS_13")
            self.assertEqual(rep["revision"], 1)
            self.assertEqual(rep["bundle_sha256"], file_sha256(SAMPLE_SRC / "bundle.json"))
            self.assertEqual(
                rep["intent_sha256"],
                canonical_sha256(json.loads((SAMPLE_SRC / "engineering_intent.json").read_text(encoding="utf-8"))),
            )
            self.assertEqual(rep["design_check"], "PASS")
            self.assertEqual(rep["preflight"], "BLOCKED")
            self.assertIs(rep["deployable"], False)
            self.assertEqual(rep["blockers"], ["OFFLINE_REVIEW", "NO_PHYSICAL_BINDINGS", "NO_LIVE_BASELINES"])
            for ev in rep["evidence"]:
                self.assertNotIn("\\", ev["evidence_ref"])

    def test_g02_devices_links_16_unique_switch_ports_and_fabric_shape(self) -> None:
        rep = run_offline_import(SAMPLE_SRC)
        self.assertEqual(rep["counts"]["switches"], 4)
        self.assertEqual(rep["counts"]["servers"], 4)
        self.assertEqual(rep["counts"]["access_links"], 8)
        self.assertEqual(rep["counts"]["fabric_links"], 4)
        self.assertEqual(rep["counts"]["switch_ports"], 16)
        self.assertEqual(rep["counts"]["bgp_neighbors"], 8)
        dev_roles = {d["device_id"]: d["role"] for d in rep["devices"]}
        self.assertEqual(
            dev_roles,
            {"pod_1_leaf_1": "leaf", "pod_1_leaf_2": "leaf", "spine_1": "spine", "spine_2": "spine"},
        )

        # R6 shape mismatch: fabric.leaf=3 while only 2 leaf devices exist
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "sample"
            shutil.copytree(SAMPLE_SRC, tdir)
            iobj = json.loads((tdir / "engineering_intent.json").read_text(encoding="utf-8"))
            iobj["fabric"]["leaf"] = 3
            (tdir / "engineering_intent.json").write_text(json.dumps(iobj, ensure_ascii=False, indent=2), encoding="utf-8")
            _rehash_sample_dir(tdir)
            fail_rep = audit_offline_bundle(tdir)
            self.assertEqual(fail_rep["design_check"], "FAIL")
            self.assertEqual(fail_rep["errors"][0]["code"], "FABRIC_SHAPE_MISMATCH")

    def test_g03_and_r2_bidirectional_endpoints_vlan_ip_and_bgp_af(self) -> None:
        rep = run_offline_import(SAMPLE_SRC)
        self.assertEqual(len(rep["links"]), 12)
        self.assertEqual(sum(len(d["bgp_neighbors"]) for d in rep["devices"]), 8)

        # Verify R2 reverse-difference checks: alias, missing lanes, extra VLAN on L3 port, extra IP, extra BGP AF, mapping lane
        mutations = [
            ("alias", lambda c, m: c["PORT"]["Ethernet0"].__setitem__("alias", "DGE99"), "CANDIDATE_PORT_ALIAS_MISMATCH"),
            ("lanes_missing", lambda c, m: c["PORT"]["Ethernet0"].pop("lanes"), "CANDIDATE_PORT_LANES_MISSING"),
            ("extra_vlan", lambda c, m: c["VLAN_MEMBER"].__setitem__("Vlan100|Ethernet16", {"tagging_mode": "untagged"}), "CANDIDATE_VLAN_MEMBER_MISMATCH"),
            ("extra_ip", lambda c, m: c["INTERFACE"].__setitem__("Ethernet16|192.0.2.40/31", {}), "CANDIDATE_INTERFACE_MISMATCH"),
            ("extra_af", lambda c, m: c["BGP_NEIGHBOR_AF"].__setitem__("default|192.0.2.243|ipv4-unicast", {"admin_status": "up"}), "CANDIDATE_BGP_AF_MISMATCH"),
            ("mapping_lane", lambda c, m: m["rows"][0]["target_mapping"].__setitem__("asic_lanes", [1, 2, 3, 4]), "MAPPING_LANE_MISMATCH"),
        ]
        for label, mut_fn, exp_code in mutations:
            with self.subTest(mutation=label), tempfile.TemporaryDirectory() as tmp:
                tdir = Path(tmp) / "sample"
                shutil.copytree(SAMPLE_SRC, tdir)
                cpath = tdir / "candidates/pod_1_leaf_1/config_db.candidate.json"
                mpath = tdir / "mapping.json"
                cobj = json.loads(cpath.read_text(encoding="utf-8"))
                mobj = json.loads(mpath.read_text(encoding="utf-8"))
                mut_fn(cobj, mobj)
                cpath.write_text(json.dumps(cobj, ensure_ascii=False, indent=2), encoding="utf-8")
                mpath.write_text(json.dumps(mobj, ensure_ascii=False, indent=2), encoding="utf-8")
                _rehash_sample_dir(tdir)
                fail_rep = audit_offline_bundle(tdir)
                self.assertEqual(fail_rep["design_check"], "FAIL")
                self.assertEqual(fail_rep["errors"][0]["code"], exp_code)

    def test_g04_and_r3_policy_graph_qos_derivation_and_hostname_protection(self) -> None:
        rep = run_offline_import(SAMPLE_SRC)
        self.assertEqual(rep["counts"]["pfc_by_priority"], {"3": 12, "5": 4})
        for dev in rep["devices"]:
            prot = {(p["table"], p["key"], p["candidate_value"]) for p in dev["protected_fields"]}
            self.assertIn(("DEVICE_METADATA", "localhost.hostname", dev["device_id"]), prot)

        # R3 parameter & reference checks: WRED threshold, dangling scheduler, wrong PG index, PFC_WD action, missing DSCP map
        qos_mutations = [
            ("wred", lambda c: c["WRED_PROFILE"]["LabECN"].__setitem__("green_min_threshold", "500000"), "CANDIDATE_WRED_PROFILE_MISMATCH"),
            ("qref", lambda c: c["QUEUE"]["Ethernet0|5"].__setitem__("scheduler", "MISSING"), "CANDIDATE_QUEUE_DANGLING_SCHEDULER"),
            ("pg", lambda c: c["BUFFER_PG"].__setitem__("Ethernet0|4", c["BUFFER_PG"].pop("Ethernet0|5")), "CANDIDATE_BUFFER_PG_MISMATCH"),
            ("wd", lambda c: c["PFC_WD"]["Ethernet0"].__setitem__("action", "forward"), "CANDIDATE_PFC_WD_MISMATCH"),
            ("qos_map", lambda c: c.pop("DSCP_TO_TC_MAP"), "CANDIDATE_DSCP_MAP_MISMATCH"),
        ]
        for label, mut_fn, exp_code in qos_mutations:
            with self.subTest(qos_mutation=label), tempfile.TemporaryDirectory() as tmp:
                tdir = Path(tmp) / "sample"
                shutil.copytree(SAMPLE_SRC, tdir)
                cpath = tdir / "candidates/pod_1_leaf_1/config_db.candidate.json"
                cobj = json.loads(cpath.read_text(encoding="utf-8"))
                mut_fn(cobj)
                cpath.write_text(json.dumps(cobj, ensure_ascii=False, indent=2), encoding="utf-8")
                _rehash_sample_dir(tdir)
                fail_rep = audit_offline_bundle(tdir)
                self.assertEqual(fail_rep["design_check"], "FAIL")
                self.assertEqual(fail_rep["errors"][0]["code"], exp_code)

    def test_g05_r1_cross_version_workbook_and_r4_atomic_fail_overwrite(self) -> None:
        # R1: Workbook VLAN 100 mixed with intent/candidate VLAN 300 must be rejected
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "sample"
            shutil.copytree(SAMPLE_SRC, tdir)
            iobj = json.loads((tdir / "engineering_intent.json").read_text(encoding="utf-8"))
            iobj["servers"]["pod_1_endpoint_1"]["vlan"] = 300
            (tdir / "engineering_intent.json").write_text(json.dumps(iobj, ensure_ascii=False, indent=2), encoding="utf-8")
            for leaf_name in ("pod_1_leaf_1", "pod_1_leaf_2"):
                cp = tdir / f"candidates/{leaf_name}/config_db.candidate.json"
                cobj = json.loads(cp.read_text(encoding="utf-8"))
                cobj["VLAN"]["Vlan300"] = {"vlanid": "300"}
                cobj["VLAN_MEMBER"]["Vlan300|Ethernet0"] = cobj["VLAN_MEMBER"].pop("Vlan100|Ethernet0")
                cp.write_text(json.dumps(cobj, ensure_ascii=False, indent=2), encoding="utf-8")
            _rehash_sample_dir(tdir)
            fail_rep = audit_offline_bundle(tdir)
            self.assertEqual(fail_rep["design_check"], "FAIL")
            self.assertEqual(fail_rep["errors"][0]["code"], "WORKBOOK_INTENT_VLAN_MISMATCH")

        # R4: First write a PASS report, then feed invalid IP & malformed PORT row to the SAME output path ->
        # must atomically overwrite with FAIL and new run_id (never leave stale PASS!)
        with tempfile.TemporaryDirectory() as tmp:
            out_report = Path(tmp) / "out" / "import_report.json"
            pass_rep = audit_offline_bundle(SAMPLE_SRC, output_report_path=out_report)
            self.assertEqual(pass_rep["design_check"], "PASS")

            # Bad IP
            tdir_ip = Path(tmp) / "bad_ip_sample"
            shutil.copytree(SAMPLE_SRC, tdir_ip)
            iobj = json.loads((tdir_ip / "engineering_intent.json").read_text(encoding="utf-8"))
            iobj["links"]["LNK-0009"]["bgp"]["a_ip"] = "192.0.2.999/31"
            (tdir_ip / "engineering_intent.json").write_text(json.dumps(iobj, ensure_ascii=False, indent=2), encoding="utf-8")
            _rehash_sample_dir(tdir_ip)
            fail_ip = audit_offline_bundle(tdir_ip, output_report_path=out_report)
            disk_ip = json.loads(out_report.read_text(encoding="utf-8"))
            self.assertEqual(fail_ip["design_check"], "FAIL")
            self.assertEqual(disk_ip["design_check"], "FAIL")
            self.assertNotEqual(disk_ip["run_id"], pass_rep["run_id"])
            self.assertEqual(disk_ip["errors"][0]["code"], "INVALID_IP_ADDRESS")

            # Re-seed PASS, then test malformed PORT row ("malformed" string instead of dict)
            audit_offline_bundle(SAMPLE_SRC, output_report_path=out_report)
            tdir_row = Path(tmp) / "bad_row_sample"
            shutil.copytree(SAMPLE_SRC, tdir_row)
            cp = tdir_row / "candidates/pod_1_leaf_1/config_db.candidate.json"
            cobj = json.loads(cp.read_text(encoding="utf-8"))
            cobj["PORT"]["Ethernet0"] = "malformed"
            cp.write_text(json.dumps(cobj, ensure_ascii=False, indent=2), encoding="utf-8")
            _rehash_sample_dir(tdir_row)
            fail_row = audit_offline_bundle(tdir_row, output_report_path=out_report)
            disk_row = json.loads(out_report.read_text(encoding="utf-8"))
            self.assertEqual(fail_row["design_check"], "FAIL")
            self.assertEqual(disk_row["design_check"], "FAIL")
            self.assertEqual(disk_row["errors"][0]["code"], "INVALID_CANDIDATE_ROW_TYPE")

    def test_g06_and_r6_reference_mode_diff_cannot_be_masked_by_mapping(self) -> None:
        rep = run_offline_import(SAMPLE_SRC)
        self.assertIn("SERVER_NIC_UNCONFIRMED", rep["warnings"])
        self.assertIn("REFERENCE_MODE_DIFF", rep["warnings"])
        self.assertEqual(len(rep["reference_mode_diffs"]), 8)
        self.assertIs(rep["deployable"], False)
        self.assertEqual(rep["preflight"], "BLOCKED")

        # R6: Mutating mapping.current_breakout_mode while hardware_profile still records 2x200G must FAIL and keep 8 diffs
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp) / "sample"
            shutil.copytree(SAMPLE_SRC, tdir)
            mpath = tdir / "mapping.json"
            mobj = json.loads(mpath.read_text(encoding="utf-8"))
            for row in mobj["rows"]:
                for sk in ("source_mapping", "target_mapping"):
                    if row[sk].get("current_breakout_mode") == "2x200G":
                        row[sk]["current_breakout_mode"] = row[sk]["target_breakout_mode"]
            mpath.write_text(json.dumps(mobj, ensure_ascii=False, indent=2), encoding="utf-8")
            _rehash_sample_dir(tdir)
            fail_rep = audit_offline_bundle(tdir)
            self.assertEqual(fail_rep["design_check"], "FAIL")
            self.assertEqual(fail_rep["errors"][0]["code"], "MAPPING_PROFILE_BREAKOUT_CONFLICT")
            self.assertEqual(len(fail_rep["reference_mode_diffs"]), 8)

        # Verify original sample directory was never mutated
        sha_lines = (ARCH_ROOT / ("SAMPLE_SHA256SUMS" if (ARCH_ROOT / "SAMPLE_SHA256SUMS").is_file() else "SHA256SUMS")).read_text(encoding="utf-8").strip().splitlines()
        for line in sha_lines:
            exp_h, rel_p = line.split(None, 1)
            self.assertEqual(file_sha256(ARCH_ROOT / rel_p.strip()), exp_h)


if __name__ == "__main__":
    unittest.main(verbosity=2)
