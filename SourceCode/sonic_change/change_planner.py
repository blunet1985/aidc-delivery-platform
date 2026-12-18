#!/usr/bin/env python3
"""Safety-first SONiC change planner. It validates and plans; it never executes."""
from __future__ import annotations
import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any


class PlanError(ValueError):
    pass


SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


def _mapping(value: Any, name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise PlanError(f"{name} must be a JSON object")
    return value


def _required_text(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise PlanError(f"{name} is required and must be a non-empty string")
    return value.strip()


def _bool_at(root: dict[str, Any], dotted_path: str) -> bool:
    current: Any = root
    for part in dotted_path.split("."):
        if not isinstance(current, dict):
            return False
        current = current.get(part)
    return current is True


def validate_plan(plan: dict[str, Any]) -> None:
    if plan.get("schema_version") != 1:
        raise PlanError("schema_version must be 1")
    _required_text(plan.get("change_id"), "change_id")
    if plan.get("operation") != "image_upgrade":
        raise PlanError("POC V0.1 currently supports operation=image_upgrade only")

    targets = plan.get("targets")
    if not isinstance(targets, list) or not targets:
        raise PlanError("targets must be a non-empty array")

    seen_hosts: set[str] = set()
    canaries: list[str] = []
    for index, raw_target in enumerate(targets):
        target = _mapping(raw_target, f"targets[{index}]")
        host = _required_text(target.get("host"), f"targets[{index}].host")
        for key in ("role", "redundancy_group", "failure_domain", "platform", "hwsku", "expected_current_version"):
            _required_text(target.get(key), f"targets[{index}].{key}")
        if host in seen_hosts:
            raise PlanError(f"duplicate target host: {host}")
        seen_hosts.add(host)
        if target.get("canary") is True:
            canaries.append(host)

    execution = _mapping(plan.get("execution"), "execution")
    if execution.get("max_unavailable_per_group", 1) != 1:
        raise PlanError("POC safety policy requires max_unavailable_per_group=1")
    max_hosts = execution.get("max_hosts_per_batch", 8)
    if not isinstance(max_hosts, int) or max_hosts < 1:
        raise PlanError("execution.max_hosts_per_batch must be a positive integer")
    canary_required = execution.get("canary_required", True)
    if not isinstance(canary_required, bool):
        raise PlanError("execution.canary_required must be boolean")
    if canary_required and len(canaries) != 1:
        raise PlanError("exactly one Canary target is required")
    if len(canaries) > 1:
        raise PlanError("only one Canary target is allowed")

    artifact = _mapping(plan.get("artifact"), "artifact")
    _required_text(artifact.get("image_path"), "artifact.image_path")
    digest = _required_text(artifact.get("sha256"), "artifact.sha256")
    if not SHA256_RE.fullmatch(digest):
        raise PlanError("artifact.sha256 must be a 64-character hexadecimal SHA256")

    rollback = _mapping(plan.get("rollback"), "rollback")
    _required_text(rollback.get("previous_image"), "rollback.previous_image")
    _mapping(plan.get("change_control"), "change_control")
    _mapping(plan.get("preflight"), "preflight")
    _mapping(plan.get("traffic"), "traffic")


def _batch_targets(targets: list[dict[str, Any]], max_hosts: int) -> list[list[dict[str, Any]]]:
    batches: list[list[dict[str, Any]]] = []
    remaining = list(targets)
    while remaining:
        batch: list[dict[str, Any]] = []
        used_groups: set[str] = set()
        used_domains: set[str] = set()
        deferred: list[dict[str, Any]] = []
        for target in remaining:
            group = target["redundancy_group"]
            domain = target["failure_domain"]
            if len(batch) < max_hosts and group not in used_groups and domain not in used_domains:
                batch.append(target)
                used_groups.add(group)
                used_domains.add(domain)
            else:
                deferred.append(target)
        if not batch:
            raise PlanError("unable to construct a safe batch; check target topology metadata")
        batches.append(batch)
        remaining = deferred
    return batches


def build_plan(plan: dict[str, Any]) -> dict[str, Any]:
    validate_plan(plan)
    targets = plan["targets"]
    execution = plan["execution"]
    canaries = [target for target in targets if target.get("canary") is True]
    non_canaries = [target for target in targets if target.get("canary") is not True]

    batches: list[dict[str, Any]] = []
    sequence = 1
    if canaries:
        batches.append({
            "sequence": sequence,
            "stage": "CANARY",
            "hosts": [canaries[0]["host"]],
            "redundancy_groups": [canaries[0]["redundancy_group"]],
            "failure_domains": [canaries[0]["failure_domain"]],
        })
        sequence += 1

    for group in _batch_targets(non_canaries, execution.get("max_hosts_per_batch", 8)):
        batches.append({
            "sequence": sequence,
            "stage": "ROLLING",
            "hosts": [target["host"] for target in group],
            "redundancy_groups": [target["redundancy_group"] for target in group],
            "failure_domains": [target["failure_domain"] for target in group],
        })
        sequence += 1

    gate_paths = [
        ("change_control.approved", "变更审批通过"),
        ("change_control.maintenance_window_confirmed", "维护窗口已确认"),
        ("preflight.passed", "所有目标设备前置检查通过"),
        ("preflight.baseline_captured", "升级前状态基线已采集并归档"),
        ("preflight.bootloader_type_verified", "目标设备启动器类型和实际启动配置已核验"),
        ("preflight.grub_menu_mapping_verified", "SONiC 镜像菜单顺序与安装器索引映射已核验"),
        ("artifact.sha256_verified", "目标镜像 SHA256 已核验"),
        ("artifact.platform_compatibility_verified", "目标镜像平台/ASIC/HwSKU 兼容性已核验"),
        ("artifact.installer_path_reviewed", "目标镜像安装器分支和行为已审查"),
        ("artifact.config_setup_reviewed", "目标镜像 config-setup 实现已审查"),
        ("artifact.rc_local_migration_reviewed", "目标镜像 rc.local 迁移交接逻辑已审查"),
        ("artifact.migration_hooks_reviewed", "目标镜像 pre/post migration hooks 已审查"),
        ("artifact.config_backup_error_handling_reviewed", "config-setup backup 失败处理逻辑已审查"),
        ("rollback.previous_image_verified", "回退镜像身份及完整性已核验"),
        ("rollback.old_config_archive_verified", "旧迁移备份已独立归档并校验"),
        ("rollback.config_backup_integrity_verified", "新生成的迁移备份已进行文件清单/哈希完整性校验"),
        ("rollback.migration_file_manifest_verified", "迁移文件清单及关键文件哈希已核验"),
        ("rollback.config_setup_service_verified", "config-setup.service 启动迁移流程已验证"),
        ("rollback.configuration_migration_compatibility_verified", "配置迁移及旧版本回退兼容性已验证"),
        ("rollback.rollback_tested", "升级失败回退演练已通过"),
        ("rollback.oob_console_verified", "带外 Console/BMC 恢复通道已验证"),
        ("rollback.grubenv_write_readback_verified", "GRUB 环境块写入与回读已在专用设备验证"),
        ("rollback.one_shot_boot_behavior_verified", "GRUB one-shot next_entry 消费行为已验证"),
        ("rollback.previous_image_fallback_verified", "升级失败后自动回到旧镜像的路径已验证"),
        ("rollback.config_layer_isolated_or_external_restore_verified", "旧镜像配置层隔离或外部配置恢复路径已验证"),
        ("rollback.candidate_commit_policy_verified", "仅在新镜像健康检查通过后才提交持久默认启动项的策略已验证"),
    ]
    gate_results = [
        {"gate": path, "description": description, "passed": _bool_at(plan, path)}
        for path, description in gate_paths
    ]
    if plan["traffic"].get("traffic_bearing", True):
        for path, description in (
            ("traffic.drain_verified", "流量 Drain 及路由迁移已验证"),
            ("traffic.alternate_path_capacity_verified", "替代路径容量和业务探测已验证"),
        ):
            gate_results.append({
                "gate": path,
                "description": description,
                "passed": _bool_at(plan, path),
            })

    blockers = [gate for gate in gate_results if not gate["passed"]]
    return {
        "change_id": plan["change_id"],
        "operation": plan["operation"],
        "mode": "PLAN_ONLY",
        "execution_implemented": False,
        "ready_for_canary_review": len(blockers) == 0,
        "target_count": len(targets),
        "batch_count": len(batches),
        "policy": {
            "canary_required": execution.get("canary_required", True),
            "max_unavailable_per_redundancy_group": 1,
            "one_target_per_failure_domain_per_batch": True,
            "stop_after_any_failed_batch": True,
            "switch_write_operations_enabled": False,
        },
        "batches": batches,
        "gates": gate_results,
        "blocking_gates": blockers,
        "next_state": "WAITING_FOR_APPROVAL_AND_EVIDENCE" if blockers else "READY_FOR_MANUAL_CANARY_AUTHORIZATION",
        "notice": "本工具只生成计划，不连接交换机，不安装镜像，不改变启动项，不重启设备。",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="SONiC safety-first change planner (plan-only)")
    parser.add_argument("--plan", default="plans/image_upgrade_example.json", help="path to change plan JSON")
    parser.add_argument("--execute", action="store_true", help="reserved; execution is intentionally disabled")
    args = parser.parse_args()
    if args.execute:
        parser.error("执行功能尚未实现。当前版本只允许生成计划，不能对交换机执行写操作。")
    try:
        with Path(args.plan).open("r", encoding="utf-8") as handle:
            result = build_plan(json.load(handle))
    except (OSError, json.JSONDecodeError, PlanError) as exc:
        print(f"PLAN ERROR: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
