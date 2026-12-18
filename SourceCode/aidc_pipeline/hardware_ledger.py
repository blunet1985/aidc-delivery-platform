"""Exact 128-port hardware ledger extracted from NWS8420 /usr/share/sonic/device/.../platform.json."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DATA_FILE = Path(__file__).resolve().parents[1] / "data" / "nws8420_128ports.json"


class PortResolutionError(ValueError):
    """Raised on invalid, colliding, or unaddressable panel alias / breakout subgroup violation."""


def load_128port_ledger() -> list[dict[str, Any]]:
    if DATA_FILE.is_file():
        return json.loads(DATA_FILE.read_text(encoding="utf-8"))
    # Deterministic fallback if running outside WSL
    rows = []
    for idx in range(1, 129):
        parent = f"Ethernet{(idx - 1) * 4}"
        base_lane = (idx - 1) * 4 + 1
        rows.append(
            {
                "idx": idx,
                "parent": parent,
                "alias": f"DGE{idx}",
                "children_200g": [f"DGE{idx}/1", f"DGE{idx}/2"],
                "lanes": [base_lane, base_lane + 1, base_lane + 2, base_lane + 3],
                "group": (idx - 1) // 4 + 1,
                "subgroup": (idx - 1) // 2 + 1,
            }
        )
    return rows


def resolve_switch_port(
    port_spec: str,
    speed_gbps: int,
    ledger: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve exact silk-screen alias (e.g. 'DGE121', 'DGE1/1') or SONiC port ('Ethernet480').

    Never strips slashes ('DGE1/1' != 'DGE11'). Enforces cage parent vs breakout child rules.
    """
    ports = ledger or load_128port_ledger()
    token = str(port_spec or "").strip()
    if not token:
        raise PortResolutionError("端口名不能为空")

    by_alias_400 = {p["alias"]: p for p in ports}
    by_parent = {p["parent"]: p for p in ports}
    by_child_alias: dict[str, tuple[dict[str, Any], int]] = {}
    for p in ports:
        for slot_zero, c_alias in enumerate(p["children_200g"]):
            by_child_alias[c_alias] = (p, slot_zero)

    if speed_gbps in (400, 100):
        # Unsplit parent cage mode (1x400G[200G,100G], speed 400000 or 100000)
        if token in by_child_alias:
            raise PortResolutionError(f"非拆分速率 {speed_gbps}G 不能使用拆分子口丝印 {token}")
        p = by_alias_400.get(token) or by_parent.get(token)
        if not p:
            raise PortResolutionError(f"未知的 NWS8420 原生端口或面板丝印: {token}")
        return {
            "panel_cage": p["alias"],
            "alias": p["alias"],
            "parent_interface": p["parent"],
            "sonic_port": p["parent"],
            "index": str(p["idx"]),
            "subport": "0",
            "lanes": ",".join(str(x) for x in p["lanes"]),
            "speed_mbps": str(speed_gbps * 1000),
            "breakout_mode": "1x400G[200G,100G]",
            "group": p["group"],
            "subgroup": p["subgroup"],
        }

    if speed_gbps == 200:
        # 2x200G breakout mode: must specify DGE<N>/1 or DGE<N>/2 or exact child Ethernet<M>
        if token in by_alias_400:
            cands = by_alias_400[token]["children_200g"]
            raise PortResolutionError(
                f"200G 拆分模式下 '{token}' 是物理笼位名而非逻辑子口，请明确选择 {cands[0]} 或 {cands[1]}"
            )
        if token in by_child_alias:
            p, slot = by_child_alias[token]
        else:
            # Check exact SONiC child Ethernet name
            matched = None
            for cand_p in ports:
                base_eth = int(cand_p["parent"].removeprefix("Ethernet"))
                if token == f"Ethernet{base_eth}":
                    matched = (cand_p, 0)
                    break
                if token == f"Ethernet{base_eth + 2}":
                    matched = (cand_p, 1)
                    break
            if not matched:
                raise PortResolutionError(f"未知的 2x200G 逻辑子口或丝印: {token}")
            p, slot = matched

        base_eth = int(p["parent"].removeprefix("Ethernet"))
        lanes_slice = p["lanes"][slot * 2 : slot * 2 + 2]
        return {
            "panel_cage": p["alias"],
            "alias": p["children_200g"][slot],
            "parent_interface": p["parent"],
            "sonic_port": f"Ethernet{base_eth + slot * 2}",
            "index": str(p["idx"]),
            "subport": str(slot + 1),
            "lanes": ",".join(str(x) for x in lanes_slice),
            "speed_mbps": "200000",
            "breakout_mode": "2x200G",
            "group": p["group"],
            "subgroup": p["subgroup"],
        }

    raise PortResolutionError(f"不支持的端口速率: {speed_gbps}G（仅支持 400G / 200G / 100G）")


def compute_subgroup_breakout_plan(
    resolved_ports: list[dict[str, Any]],
    ledger: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Enforce NWS8420 hardware rule: both cages in the same subgroup must share breakout mode."""
    ports = ledger or load_128port_ledger()
    by_sg: dict[int, list[dict[str, Any]]] = {}
    for p in ports:
        by_sg.setdefault(p["subgroup"], []).append(p)

    sg_modes: dict[int, str] = {}
    used_parents = {rp["parent_interface"] for rp in resolved_ports}
    for rp in resolved_ports:
        sg = rp["subgroup"]
        mode = rp["breakout_mode"]
        if sg in sg_modes and sg_modes[sg] != mode:
            cages = [x["alias"] for x in by_sg[sg]]
            raise PortResolutionError(
                f"Subgroup {sg} ({'/'.join(cages)}) 硬件拆分冲突：同一子组两物理笼口必须同为 {sg_modes[sg]} 或同为 {mode}"
            )
        sg_modes[sg] = mode

    plan_rows = []
    for sg in sorted(sg_modes):
        mode = sg_modes[sg]
        for cage in by_sg[sg]:
            plan_rows.append(
                {
                    "panel_cage": cage["alias"],
                    "parent_interface": cage["parent"],
                    "group": cage["group"],
                    "subgroup": sg,
                    "target_mode": mode,
                    "carries_active_link": cage["parent"] in used_parents,
                }
            )
    return plan_rows
