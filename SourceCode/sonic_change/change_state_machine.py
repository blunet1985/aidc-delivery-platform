#!/usr/bin/env python3
"""Deterministic, offline state-machine simulation for SONiC change workflows.

No network, SSH, Ansible, switch command, image operation or reboot is performed.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from .change_planner import build_plan


ALLOWED = {
    "PENDING": {"PREFLIGHT_PASSED"},
    "PREFLIGHT_PASSED": {"BACKUP_CAPTURED"},
    "BACKUP_CAPTURED": {"DRAIN_VERIFIED", "INSTALL_REQUESTED"},
    "DRAIN_VERIFIED": {"INSTALL_REQUESTED"},
    "INSTALL_REQUESTED": {"REBOOT_REQUESTED"},
    "REBOOT_REQUESTED": {"WAITING_FOR_RECONNECT"},
    "WAITING_FOR_RECONNECT": {"RECONNECTED", "MANUAL_RECOVERY_REQUIRED"},
    "RECONNECTED": {"POSTCHECK_PASSED", "POSTCHECK_FAILED"},
    "POSTCHECK_PASSED": {"COMMITTED", "ROLLBACK_REQUIRED"},
    "POSTCHECK_FAILED": {"ROLLBACK_REQUIRED"},
    "ROLLBACK_REQUIRED": {"ROLLBACK_REQUESTED"},
    "ROLLBACK_REQUESTED": {"ROLLBACK_VERIFIED", "MANUAL_RECOVERY_REQUIRED"},
    "ROLLBACK_VERIFIED": {"ROLLED_BACK"},
    "COMMITTED": set(),
    "ROLLED_BACK": set(),
    "MANUAL_RECOVERY_REQUIRED": set(),
}


class SimulationError(ValueError):
    pass


class Simulator:
    def __init__(self, traffic_bearing: bool, scenario: str):
        self.traffic_bearing = traffic_bearing
        self.scenario = scenario
        self.states: dict[str, str] = {}
        self.events: list[dict[str, Any]] = []
        self.sequence = 0

    def transition(self, host: str, new_state: str, reason: str) -> None:
        old_state = self.states[host]
        if new_state not in ALLOWED[old_state]:
            raise SimulationError(f"illegal transition for {host}: {old_state} -> {new_state}")
        self.states[host] = new_state
        self.sequence += 1
        self.events.append({
            "event": self.sequence,
            "host": host,
            "from": old_state,
            "to": new_state,
            "reason": reason,
        })

    def process_host(self, host: str, fail_postcheck: bool = False, reconnect_timeout: bool = False) -> None:
        self.transition(host, "PREFLIGHT_PASSED", "simulated read-only preflight passed")
        self.transition(host, "BACKUP_CAPTURED", "simulated config and image baseline captured")
        if self.traffic_bearing:
            self.transition(host, "DRAIN_VERIFIED", "simulated drain and alternate-path checks passed")
        self.transition(host, "INSTALL_REQUESTED", "simulated image install accepted")
        self.transition(host, "REBOOT_REQUESTED", "simulated reboot request")
        self.transition(host, "WAITING_FOR_RECONNECT", "SSH loss is treated as an expected reboot state")

        if reconnect_timeout:
            self.transition(host, "MANUAL_RECOVERY_REQUIRED", "reconnect timeout; device may be unbootable, require OOB console")
            return

        self.transition(host, "RECONNECTED", "management connection restored")
        if fail_postcheck:
            self.transition(host, "POSTCHECK_FAILED", "injected post-upgrade health-check failure")
        else:
            self.transition(host, "POSTCHECK_PASSED", "version, containers, ASIC, links and service checks passed")

    def rollback_batch(self, hosts: list[str], fail_rollback: bool = False) -> None:
        for host in hosts:
            state = self.states[host]
            if state == "MANUAL_RECOVERY_REQUIRED":
                continue
            if state in ("POSTCHECK_PASSED", "POSTCHECK_FAILED"):
                self.transition(host, "ROLLBACK_REQUIRED", "batch failed; revert all changed hosts in this batch")
            if self.states[host] == "ROLLBACK_REQUIRED":
                self.transition(host, "ROLLBACK_REQUESTED", "simulated previous-image and config restoration")
                if fail_rollback:
                    self.transition(host, "MANUAL_RECOVERY_REQUIRED", "rollback verification failed; stop automation and escalate")
                else:
                    self.transition(host, "ROLLBACK_VERIFIED", "simulated old version, config and service checks passed")
                    self.transition(host, "ROLLED_BACK", "host restored to pre-change baseline")

    def run(self, plan_result: dict[str, Any]) -> dict[str, Any]:
        batches = plan_result["batches"]
        for batch in batches:
            hosts = batch["hosts"]
            for host in hosts:
                self.states.setdefault(host, "PENDING")

            failed_host: str | None = None
            unreachable_host: str | None = None

            for index, host in enumerate(hosts):
                if self.scenario == "reconnect-timeout" and batch["stage"] == "CANARY":
                    self.process_host(host, reconnect_timeout=True)
                    unreachable_host = host
                    break

                inject_failure = (
                    self.scenario == "canary-postcheck-fail" and batch["stage"] == "CANARY"
                ) or (
                    self.scenario in ("rolling-batch-fail", "rollback-fail")
                    and batch["stage"] == "ROLLING"
                    and index == len(hosts) - 1
                )
                self.process_host(host, fail_postcheck=inject_failure)
                if inject_failure:
                    failed_host = host
                    break

            if unreachable_host:
                return self.result(plan_result, stopped=True, stop_reason=f"{unreachable_host} did not reconnect; OOB recovery required")

            if failed_host:
                rollback_failure = self.scenario == "rollback-fail"
                self.rollback_batch(hosts, fail_rollback=rollback_failure)
                return self.result(plan_result, stopped=True, stop_reason=f"postcheck failed on {failed_host}; later batches cancelled")

            for host in hosts:
                self.transition(host, "COMMITTED", "all postchecks passed; batch committed")

        return self.result(plan_result, stopped=False, stop_reason="all simulated batches passed")

    def result(self, plan_result: dict[str, Any], stopped: bool, stop_reason: str) -> dict[str, Any]:
        return {
            "simulation_only": True,
            "device_commands_executed": False,
            "network_connections_opened": False,
            "scenario": self.scenario,
            "change_id": plan_result["change_id"],
            "stopped": stopped,
            "stop_reason": stop_reason,
            "states": self.states,
            "event_count": len(self.events),
            "events": self.events,
        }


def simulate(plan: dict[str, Any], scenario: str) -> dict[str, Any]:
    supported = {"success", "canary-postcheck-fail", "rollback-fail", "reconnect-timeout", "rolling-batch-fail"}
    if scenario not in supported:
        raise SimulationError(f"unsupported scenario: {scenario}")
    plan_result = build_plan(plan)
    simulator = Simulator(
        traffic_bearing=plan.get("traffic", {}).get("traffic_bearing", True),
        scenario=scenario,
    )
    return simulator.run(plan_result)


def main() -> int:
    parser = argparse.ArgumentParser(description="Offline SONiC change-state-machine simulator")
    parser.add_argument("--plan", default="plans/image_upgrade_example.json")
    parser.add_argument(
        "--scenario",
        default="success",
        choices=["success", "canary-postcheck-fail", "rollback-fail", "reconnect-timeout", "rolling-batch-fail"],
    )
    args = parser.parse_args()
    try:
        plan = json.loads(Path(args.plan).read_text(encoding="utf-8"))
        result = simulate(plan, args.scenario)
    except (OSError, json.JSONDecodeError, SimulationError, ValueError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
