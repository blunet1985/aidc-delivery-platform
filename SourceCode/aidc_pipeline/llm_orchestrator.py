"""One-Prompt LLM/MCP Orchestrator, Approval Token Gate, Canary Batch Rollout, and Git Audit Trail.

Architecture rule:
  - Natural language prompts ONLY map to validated topology parameters — never raw ConfigDB JSON or CLI.
  - Every push requires an explicit approval_token generated from (project_sha256 + preflight diff).
  - Multi-switch rollouts follow Spine-first -> Canary switch + 5D Inspect -> Remaining batch circuit-breaker.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import subprocess
from typing import Any

from .compiler import (
    build_quick_clos_project,
    canonical_sha256,
    compile_project,
    default_roce_global_policy,
)
from .executor_inspector import (
    ARTIFACTS_DIR,
    get_artifacts_dir,
    ExecutionError,
    inspect_switches,
    preflight_diff,
    push_to_switches,
    rollback_last_push,
)
import os
from .stage0_onboarding import RUNTIME_DIR, check_factory_clean, get_runtime_dir

_DEFAULT_APPROVAL_FILE = RUNTIME_DIR / "pending_approval.json"
APPROVAL_FILE = _DEFAULT_APPROVAL_FILE


def get_approval_file() -> Path:
    if os.environ.get("AIDC_RUNTIME_DIR", "").strip() or APPROVAL_FILE == _DEFAULT_APPROVAL_FILE:
        return get_runtime_dir() / "pending_approval.json"
    return APPROVAL_FILE
PROJECT_ROOT = Path(__file__).resolve().parents[1]


def parse_natural_language_intent(prompt_text: str) -> dict[str, Any]:
    """Deterministically extract Clos topology & RoCE/BGP parameters from a Chinese/English prompt."""
    txt = str(prompt_text or "").strip()
    if not txt:
        raise ValueError("交付指令不能为空")

    low = txt.lower()

    # Check if user explicitly asks for the 198.51.100.29 sandbox preset
    if ("沙箱" in txt or "sandbox" in low or "dge121" in low) and not re.search(r"\d+\s*台?\s*spine", low):
        from .web_server import build_live_sandbox_preset

        doc = build_live_sandbox_preset()
        if "不绑" in txt or "离线" in txt:
            for d in doc["devices"]:
                d["ansible_host"] = ""
        return {
            "parsed_mode": "LIVE_SANDBOX_PRESET",
            "summary": "识别为 198.51.100.29 安全沙箱交付意图 (DGE121/DGE122 + 隔离 VRF + 全套 RoCE/BGP/LAG/ML)",
            "project": doc,
        }

    def _extract_int(patterns: list[str], default: int) -> int:
        for pat in patterns:
            m = re.search(pat, low)
            if m:
                return int(m.group(1))
        return default

    spine_count = _extract_int([r"(\d+)\s*台?\s*spine", r"spine\s*[:=×x*]?\s*(\d+)"], 2)
    leaf_count = _extract_int([r"(\d+)\s*台?\s*leaf", r"leaf\s*[:=×x*]?\s*(\d+)"], 2)
    server_count = _extract_int(
        [r"(\d+)\s*台?\s*(?:gpu|服务器|server|节点)", r"(?:gpu|server)s?\s*[:=×x*]?\s*(\d+)"],
        4,
    )
    uplinks = _extract_int([r"上联\s*(\d+)", r"(\d+)\s*条?上联", r"uplinks?\s*[:=]?\s*(\d+)"], 1)

    speed_gbps = 400
    if "200g" in low or "2x200" in low or "拆分" in txt:
        speed_gbps = 200
    elif "100g" in low:
        speed_gbps = 100

    pool_m = re.search(r"(\d+\.\d+\.\d+\.\d+/\d+)", txt)
    interconnect_pool = pool_m.group(1) if pool_m else "10.64.0.0/24"
    base_asn = _extract_int([r"asn\s*[:=]?\s*(\d{4,10})", r"as\s*(\d{4,10})"], 65001)
    start_dge = _extract_int([r"从?\s*dge\s*(\d+)\s*开始", r"起始口?\s*dge\s*(\d+)"], 1)

    use_lag = any(k in low for k in ("lag", "portchannel", "聚合", "双上联", "svi"))
    enable_ml = any(k in low for k in ("monitor-link", "monitor_link", "联动", "ml"))
    roce_off = any(k in low for k in ("关闭roce", "无pfc", "普通三层", "standard_l3"))
    bfd_off = any(k in low for k in ("关bfd", "关闭bfd", "no bfd"))

    vrf_m = re.search(r"(vrf_[a-zA-Z0-9_]+)", txt, flags=re.IGNORECASE)
    vrf_name = vrf_m.group(1) if vrf_m else "default"

    # Bind leaf_1 to live switch ONLY if user explicitly mentions 198.51.100.29 or 实机/switch
    ansible_map: dict[str, str] = {}
    if "198.51.100.29" in txt or "绑定switch" in low or "推真机" in txt:
        ansible_map["leaf_1"] = "switch"
        if start_dge == 1:
            # Default to safe unused high ports DGE121.. when binding 198.51.100.29 unless user specified ports
            start_dge = 121

    pol = default_roce_global_policy(
        {
            "roce_profile_mode": "standard_l3" if roce_off else "roce_hpc_full",
            "bgp_bfd_enabled": not bfd_off,
        }
    )

    proj = build_quick_clos_project(
        {
            "project_name": f"AIDC_{speed_gbps}G_{spine_count}S_{leaf_count}L",
            "spine_count": spine_count,
            "leaf_count": leaf_count,
            "server_count": server_count,
            "uplinks_per_pair": uplinks,
            "speed_gbps": speed_gbps,
            "interconnect_pool": interconnect_pool,
            "base_asn": base_asn,
            "start_dge_index": start_dge,
            "vrf_name": vrf_name,
            "use_lag_access": use_lag,
            "enable_monitor_link": enable_ml,
            "dev_ansible_map": ansible_map,
            "global_policy": pol,
        }
    )

    summary = (
        f"已解析意图：{spine_count} 台 Spine + {leaf_count} 台 Leaf + {server_count} 台服务器 | "
        f"速率 {speed_gbps}G (起始 DGE{start_dge}) | 互联池 {interconnect_pool} | "
        f"模式 {'普通L3' if roce_off else 'RoCEv2全套无损(PFC5+ECN+PFCWD+QP哈希)'} | "
        f"LAG+SVI={'开' if use_lag else '关'} | Monitor-Link={'开' if enable_ml else '关'}"
    )
    return {
        "parsed_mode": "CLOS_GENERATED",
        "summary": summary,
        "project": proj,
    }


def prepare_delivery_plan_with_token(project_doc: dict[str, Any], host_mapping: dict[str, str]) -> dict[str, Any]:
    """Stage 01->03 Orchestration: Compile, check factory-clean status & preflight diff, issue Approval Token."""
    get_runtime_dir().mkdir(parents=True, exist_ok=True)
    compiled = compile_project(project_doc)

    bound_clean_checks: dict[str, Any] = {}
    for dev_id, alias in sorted(host_mapping.items()):
        if alias:
            bound_clean_checks[dev_id] = check_factory_clean(alias)

    pf = preflight_diff(compiled, host_mapping) if host_mapping else {"overall_ready": True, "devices": {}}

    token_material = {
        "project_sha256": compiled["project_sha256"],
        "host_mapping": host_mapping,
        "preflight_counts": {
            k: v.get("counts") for k, v in (pf.get("devices") or {}).items() if isinstance(v, dict)
        },
    }
    token = "APPR-" + hashlib.sha256(
        json.dumps(token_material, sort_keys=True).encode("utf-8")
    ).hexdigest()[:16].upper()

    pending = {
        "issued_at": datetime.now(timezone.utc).isoformat(),
        "approval_token": token,
        "project_name": compiled["project_name"],
        "project_sha256": compiled["project_sha256"],
        "host_mapping": host_mapping,
        "project_doc": project_doc,
    }
    get_approval_file().write_text(json.dumps(pending, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "approval_token": token,
        "project_name": compiled["project_name"],
        "project_sha256": compiled["project_sha256"],
        "factory_clean_check": bound_clean_checks,
        "preflight": pf,
        "compiled": compiled,
    }


def execute_approved_canary_rollout(
    approval_token: str,
    *,
    allow_breakout: bool = False,
    save_startup: bool = False,
) -> dict[str, Any]:
    """Verify mandatory Approval Token, then roll out Spine-first -> Canary + 5D Inspect -> Remaining Batch."""
    if not get_approval_file().is_file():
        raise ExecutionError("当前没有待审批的交付计划，请先执行「编译与预检」获取审批令牌")

    pending = json.loads(get_approval_file().read_text(encoding="utf-8"))
    expected_tok = pending.get("approval_token", "")
    if not approval_token or approval_token.strip() != expected_tok:
        raise ExecutionError(f"审批令牌校验失败（收到 {approval_token!r}，期望 {expected_tok!r}），拒绝下发！")

    compiled = compile_project(pending["project_doc"])
    if compiled["project_sha256"] != pending["project_sha256"]:
        raise ExecutionError("检测到拓扑或配置在预检后发生变更，原审批令牌已失效，请重新预检！")

    host_mapping: dict[str, str] = pending.get("host_mapping") or {}
    bound_devs = [d for d, alias in host_mapping.items() if alias and d in compiled["per_device"]]
    if not bound_devs:
        raise ExecutionError("当前计划未绑定任何 Ansible 实机，无需执行远程推送")

    # Sort Spine/Core first, Leaf second
    role_priority = {"core": 0, "spine": 1, "leaf": 2}
    ordered_devs = sorted(
        bound_devs,
        key=lambda d: (role_priority.get(compiled["devices"][d]["role"], 9), d),
    )

    canary_dev = ordered_devs[0]
    remaining_devs = ordered_devs[1:]
    stages_log: list[dict[str, Any]] = []

    # --- Batch 1: Canary Switch Push + Immediate 5-D Inspection Circuit Breaker ---
    canary_map = {canary_dev: host_mapping[canary_dev]}
    canary_push = push_to_switches(
        compiled,
        canary_map,
        allow_breakout=allow_breakout,
        save_startup=False,
    )
    canary_inspect = inspect_switches(compiled, canary_map)
    stages_log.append(
        {
            "batch": "CANARY_FIRST_NODE",
            "devices": [canary_dev],
            "push": canary_push,
            "inspection_summary": canary_inspect["summary"],
            "overall_status": canary_inspect["overall_status"],
        }
    )

    if canary_inspect["summary"]["FAIL"] > 0:
        # Circuit breaker: halt immediately before touching remaining switches!
        audit_commit = commit_git_audit(f"CANARY_HALTED {compiled['project_name']} on {canary_dev}")
        return {
            "rollout_status": "HALTED_AT_CANARY",
            "canary_device": canary_dev,
            "stages": stages_log,
            "inspection": canary_inspect,
            "workorder": build_remediation_workorder(canary_inspect),
            "git_audit": audit_commit,
        }

    # --- Batch 2: Remaining Switches ---
    if remaining_devs:
        rem_map = {d: host_mapping[d] for d in remaining_devs}
        rem_push = push_to_switches(
            compiled,
            rem_map,
            allow_breakout=allow_breakout,
            save_startup=False,
        )
        stages_log.append({"batch": "REMAINING_BATCH", "devices": remaining_devs, "push": rem_push})

    full_inspect = inspect_switches(compiled, host_mapping)
    if save_startup and full_inspect["summary"]["FAIL"] == 0:
        from .executor_inspector import _ansible_shell

        for d in ordered_devs:
            _ansible_shell(host_mapping[d], "sudo config save -y")

    workorder = build_remediation_workorder(full_inspect)
    audit_commit = commit_git_audit(
        f"ROLLOUT_OK {compiled['project_name']} devs={','.join(ordered_devs)} pass={full_inspect['summary']['PASS']}"
    )
    return {
        "rollout_status": "COMPLETED",
        "ordered_devices": ordered_devs,
        "stages": stages_log,
        "inspection": full_inspect,
        "workorder": workorder,
        "git_audit": audit_commit,
    }


def build_remediation_workorder(inspection_report: dict[str, Any]) -> list[dict[str, str]]:
    """Translate 5-D inspection FAIL / WARN_NO_CABLE items into field-ready Chinese troubleshooting tickets."""
    tickets: list[dict[str, str]] = []
    for dev_id, rep in (inspection_report.get("devices") or {}).items():
        host = rep.get("hostname", dev_id)
        for chk in rep.get("checks") or []:
            st = chk["status"]
            if st == "PASS":
                continue
            if st == "WARN_NO_CABLE":
                action = (
                    f"【现场插纤待办】请在交换机 {dev_id} (实机 {host}) 核对 {chk['item']}："
                    f"设计要求为「{chk['expected']}」，当前交换机侧配置已 100% 就绪，插好光模块与光纤亮灯后复测即可自动转绿。"
                )
                severity = "P2_待插纤/对端未开光"
            else:
                if "LLDP" in chk["domain"]:
                    action = (
                        f"【光纤错连整改】交换机 {dev_id} ({host}) 的 {chk['item']} 实测对端为「{chk['actual']}」，"
                        f"与设计矩阵「{chk['expected']}」不符！请机房人员按布线表拔插调换光纤。"
                    )
                else:
                    action = (
                        f"【配置/协议异常】交换机 {dev_id} ({host}) 的 {chk['item']} 未达预期 "
                        f"(期望: {chk['expected']} | 实测: {chk['actual']})，建议执行一键回滚或检查守护进程日志。"
                    )
                severity = "P0_必须整改"
            tickets.append(
                {
                    "device": dev_id,
                    "hostname": host,
                    "severity": severity,
                    "domain": chk["domain"],
                    "item": chk["item"],
                    "instruction": action,
                }
            )
    return tickets


def commit_git_audit(message: str) -> dict[str, str]:
    """Automatically version-control delivery artifacts in local Git repository for immutable audit trail."""
    get_artifacts_dir().mkdir(parents=True, exist_ok=True)
    git_dir = PROJECT_ROOT / ".git"
    try:
        if not git_dir.is_dir():
            subprocess.run(["git", "init", "-q"], cwd=PROJECT_ROOT, check=True)
            subprocess.run(["git", "config", "user.name", "AIDC-Delivery-Bot"], cwd=PROJECT_ROOT, check=True)
            subprocess.run(["git", "config", "user.email", "aidc-bot@local"], cwd=PROJECT_ROOT, check=True)
            gitignore = PROJECT_ROOT / ".gitignore"
            if not gitignore.is_file():
                gitignore.write_text("__pycache__/\n*.pyc\nweb_8788.log\n", encoding="utf-8")

        subprocess.run(["git", "add", "-A"], cwd=PROJECT_ROOT, check=True)
        status = subprocess.check_output(["git", "status", "--porcelain"], cwd=PROJECT_ROOT, text=True).strip()
        if status:
            subprocess.run(["git", "commit", "-q", "-m", message], cwd=PROJECT_ROOT, check=True)
        head_sha = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], cwd=PROJECT_ROOT, text=True).strip()
        return {"git_commit": head_sha, "message": message}
    except Exception as exc:
        return {"git_commit": "SKIPPED", "message": str(exc)}
