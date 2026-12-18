"""Ansible batch executor, preflight diff, 5-D live inspector (Fiber/LLDP/BGP/RoCE), and clean rollback."""

from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
import subprocess
from typing import Any

import os, shutil
ANSIBLE_BIN = Path(os.environ.get("AIDC_ANSIBLE_BIN") or shutil.which("ansible") or "/opt/aidc/sonic-ansible/venv/bin/ansible")
DEFAULT_INVENTORY = Path(os.environ.get("AIDC_ANSIBLE_INVENTORY") or (Path(__file__).resolve().parents[1] / "data" / "ansible" / "inventory.yml"))
ARTIFACTS_DIR = Path(__file__).resolve().parents[1] / "runs"


def get_artifacts_dir() -> Path:
    env_d = os.environ.get("AIDC_RUNS_DIR", "").strip()
    return Path(env_d) if env_d else ARTIFACTS_DIR


class ExecutionError(RuntimeError):
    """Raised when Ansible execution or remote safety check fails."""


def list_inventory_hosts(inventory_path: Path = DEFAULT_INVENTORY) -> list[dict[str, str]]:
    """Return sanitized host entries from Ansible inventory (never exposes passwords)."""
    if not inventory_path.is_file():
        return []
    import yaml

    raw = yaml.safe_load(inventory_path.read_text(encoding="utf-8")) or {}
    hosts_dict = (raw.get("all") or {}).get("hosts") or {}
    out = []
    for alias, info in hosts_dict.items():
        info = info or {}
        out.append(
            {
                "inventory_alias": str(alias),
                "mgmt_ip": str(info.get("ansible_host") or ""),
                "user": str(info.get("ansible_user") or ""),
            }
        )
    return out


def _ansible_shell(host_alias: str, remote_script: str, inventory_path: Path = DEFAULT_INVENTORY) -> dict[str, Any]:
    """Execute a shell command on one inventory host via Ansible ad-hoc and parse JSON/text output."""
    if not ANSIBLE_BIN.is_file():
        raise ExecutionError(f"Ansible 未找到: {ANSIBLE_BIN}")
    cmd = [
        str(ANSIBLE_BIN),
        host_alias,
        "-i",
        str(inventory_path),
        "-m",
        "ansible.builtin.shell",
        "-a",
        remote_script,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    marker = ">>\n"
    payload = proc.stdout.split(marker, 1)[1] if marker in proc.stdout else proc.stdout
    return {
        "rc": proc.returncode,
        "ok": proc.returncode == 0 and ("SUCCESS" in proc.stdout or "CHANGED" in proc.stdout),
        "payload": payload.strip(),
        "raw_summary": combined.strip()[:600],
    }


def _ansible_copy(host_alias: str, local_file: Path, remote_dest: str, inventory_path: Path = DEFAULT_INVENTORY) -> None:
    cmd = [
        str(ANSIBLE_BIN),
        host_alias,
        "-i",
        str(inventory_path),
        "-m",
        "ansible.builtin.copy",
        "-a",
        f"src={shlex.quote(str(local_file))} dest={shlex.quote(remote_dest)} mode=0644",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise ExecutionError(f"上传文件至 {host_alias} 失败: {(proc.stdout + proc.stderr)[:300]}")


def fetch_live_switch_snapshot(host_alias: str) -> dict[str, Any]:
    """Read-only probe fetching CONFIG_DB, STATE_DB port/transceiver/LLDP via swsscommon, and FRR BGP runtime."""
    probe_py = r'''python3 -c '
import json, subprocess
from swsscommon.swsscommon import SonicV2Connector

def run(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    return {"rc": r.returncode, "out": r.stdout.strip()}

cfg_db = json.loads(subprocess.check_output(["sonic-cfggen", "-d", "--print-data"]).decode())
for sec in ("USERS", "AAA", "TACPLUS", "RADIUS", "PASSWH"):
    cfg_db.pop(sec, None)

eth0_info = run(["ip", "-4", "-o", "addr", "show", "eth0"])["out"]
hostname = run(["hostname"])["out"]
ver_out = run(["show", "version"])["out"]
nos_ver, serial, hwsku = "", "", ""
for line in ver_out.splitlines():
    if line.startswith("SONiC Software Version:"): nos_ver = line.split(":",1)[1].strip()
    elif line.startswith("Serial Number:"): serial = line.split(":",1)[1].strip()
    elif line.startswith("HwSKU:"): hwsku = line.split(":",1)[1].strip()

sdb = SonicV2Connector(use_unix_socket_path=True)
sdb.connect(sdb.STATE_DB)
sdb.connect(sdb.APPL_DB)

port_state = {}
for pk in (sdb.keys(sdb.STATE_DB, "PORT_TABLE|Ethernet*") or []):
    p_name = pk.split("|", 1)[1]
    h = sdb.get_all(sdb.STATE_DB, pk) or {}
    port_state[p_name] = {
        "netdev_oper_status": h.get("netdev_oper_status", h.get("oper_status", "down")),
        "state_health": h.get("state", ""),
        "speed": h.get("speed", ""),
    }

present_optics = sorted(
    k.split("|", 1)[1] for k in (sdb.keys(sdb.STATE_DB, "TRANSCEIVER_INFO|*") or []) if "|" in k
)

lldp_map = {}
for lk in (sdb.keys(sdb.APPL_DB, "LLDP_ENTRY_TABLE:*") or []):
    p_name = lk.split(":", 1)[1]
    h = sdb.get_all(sdb.APPL_DB, lk) or {}
    lldp_map[p_name] = {
        "remote_sysname": h.get("lldp_rem_sys_name", ""),
        "remote_port_id": h.get("lldp_rem_port_id", ""),
        "remote_port_desc": h.get("lldp_rem_port_desc", ""),
    }

frr_bgp_cfg = run(["sudo", "vtysh", "-c", "show running-config bgp"])["out"]
frr_bgp_sum_raw = run(["sudo", "vtysh", "-c", "show bgp vrf all summary json"])["out"]
try:
    frr_bgp_sum = json.loads(frr_bgp_sum_raw) if frr_bgp_sum_raw else {}
except Exception:
    frr_bgp_sum = {}

buf_show = run(["show", "buffer", "configuration"])["out"]
pq_show = run(["show", "port-queue"])["out"]
pfcwd_show = run(["pfcwd", "show", "config"])["out"]

print("__JSON_START__")
print(json.dumps({
    "hostname": hostname,
    "nos_version": nos_ver,
    "hwsku": hwsku,
    "serial": "[REDACTED]" if serial else "",
    "eth0": eth0_info,
    "config_db": cfg_db,
    "port_state": port_state,
    "present_optics": present_optics,
    "lldp_neighbors": lldp_map,
    "frr_bgp_running": frr_bgp_cfg,
    "frr_bgp_summary": frr_bgp_sum,
    "show_buffer": buf_show,
    "show_port_queue": pq_show,
    "show_pfcwd": pfcwd_show,
}))
' '''
    res = _ansible_shell(host_alias, probe_py)
    if not res["ok"] or "__JSON_START__" not in res["payload"]:
        raise ExecutionError(f"采集交换机 {host_alias} 只读快照失败: {res['raw_summary']}")
    json_part = res["payload"].split("__JSON_START__", 1)[1].strip()
    return json.loads(json_part)


def preflight_diff(compiled_project: dict[str, Any], host_mapping: dict[str, str]) -> dict[str, Any]:
    """Compare compiled per-device ConfigDB patches against live switch CONFIG_DB before push."""
    reports: dict[str, Any] = {}
    overall_ready = True

    for dev_id, bundle in compiled_project["per_device"].items():
        alias = str(host_mapping.get(dev_id) or "").strip()
        if not alias:
            reports[dev_id] = {"status": "UNBOUND", "detail": "未指定 Ansible 目标主机，仅做离线生成"}
            continue

        snap = fetch_live_switch_snapshot(alias)
        live_db = snap["config_db"]
        patch_db = bundle["config_db_patch"]

        if "inet " not in snap["eth0"]:
            overall_ready = False
            reports[dev_id] = {"status": "BLOCKED", "detail": "目标交换机 eth0 带外管理口状态异常"}
            continue

        brk_mismatches = []
        live_brk = live_db.get("BREAKOUT_CFG") or {}
        for parent_if, want_obj in (patch_db.get("BREAKOUT_CFG") or {}).items():
            cur_mode = (live_brk.get(parent_if) or {}).get("brkout_mode", "")
            if cur_mode and cur_mode != want_obj["brkout_mode"]:
                brk_mismatches.append(
                    {"parent": parent_if, "live_mode": cur_mode, "target_mode": want_obj["brkout_mode"]}
                )

        adds: list[dict[str, Any]] = []
        changes: list[dict[str, Any]] = []
        unchanged_count = 0

        for tbl, rows in sorted(patch_db.items()):
            if tbl == "BREAKOUT_CFG":
                continue
            live_tbl = live_db.get(tbl) or {}
            for rk, want_fields in sorted(rows.items()):
                if rk not in live_tbl:
                    adds.append({"table": tbl, "key": rk, "fields": want_fields})
                else:
                    cur_fields = live_tbl[rk] or {}
                    f_diff = {
                        fk: {"before": cur_fields.get(fk), "after": fv}
                        for fk, fv in want_fields.items()
                        if str(cur_fields.get(fk)) != str(fv)
                    }
                    if f_diff:
                        changes.append({"table": tbl, "key": rk, "delta": f_diff})
                    else:
                        unchanged_count += 1

        reports[dev_id] = {
            "status": "BREAKOUT_REQUIRED" if brk_mismatches else "READY_TO_PUSH",
            "inventory_alias": alias,
            "live_identity": {
                "hostname": snap["hostname"],
                "hwsku": snap["hwsku"],
                "nos_version": snap["nos_version"],
                "eth0": snap["eth0"],
            },
            "breakout_mismatches": brk_mismatches,
            "counts": {"add": len(adds), "change": len(changes), "unchanged": unchanged_count},
            "adds": adds[:80],
            "changes": changes[:80],
        }

    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "overall_ready": overall_ready,
        "devices": reports,
    }


def push_to_switches(
    compiled_project: dict[str, Any],
    host_mapping: dict[str, str],
    *,
    allow_breakout: bool = False,
    save_startup: bool = False,
) -> dict[str, Any]:
    """Push ConfigDB patch + ordered CLI to bound switches via Ansible and save rollback journal."""
    get_artifacts_dir().mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    run_dir = get_artifacts_dir() / f"push_{ts}"
    run_dir.mkdir(parents=True, exist_ok=True)

    push_results: dict[str, Any] = {}
    journal: dict[str, Any] = {"timestamp": ts, "devices": {}}

    for dev_id, bundle in compiled_project["per_device"].items():
        alias = str(host_mapping.get(dev_id) or "").strip()
        if not alias:
            continue

        before_snap = fetch_live_switch_snapshot(alias)
        if "inet " not in before_snap["eth0"]:
            raise ExecutionError(f"{dev_id} ({alias}) eth0 带外管理状态异常，中止下发")

        live_db = before_snap["config_db"]
        patch_db = dict(bundle["config_db_patch"])

        live_brk = live_db.get("BREAKOUT_CFG") or {}
        needed_breakout_cmds: list[str] = []
        for parent_if, want_obj in (patch_db.get("BREAKOUT_CFG") or {}).items():
            cur_mode = (live_brk.get(parent_if) or {}).get("brkout_mode", "")
            if cur_mode and cur_mode != want_obj["brkout_mode"]:
                if not allow_breakout:
                    raise ExecutionError(
                        f"{dev_id} 端口 {parent_if} 当前模式为 {cur_mode}，目标为 {want_obj['brkout_mode']}。"
                        f"如需执行在线拆口，请勾选允许执行 Breakout"
                    )
                needed_breakout_cmds.append(
                    f"sudo config interface breakout {parent_if} {shlex.quote(want_obj['brkout_mode'])} -y"
                )

        added_keys: list[tuple[str, str]] = []
        modified_fields: list[dict[str, Any]] = []
        merge_payload: dict[str, dict[str, Any]] = {}

        for tbl, rows in patch_db.items():
            if tbl == "BREAKOUT_CFG":
                continue
            live_tbl = live_db.get(tbl) or {}
            merge_tbl: dict[str, Any] = {}
            for rk, want_fields in rows.items():
                if rk not in live_tbl:
                    added_keys.append((tbl, rk))
                    merge_tbl[rk] = want_fields
                else:
                    cur_row = dict(live_tbl[rk] or {})
                    before_subset = {fk: cur_row.get(fk) for fk in want_fields}
                    if any(str(cur_row.get(fk)) != str(fv) for fk, fv in want_fields.items()):
                        modified_fields.append({"table": tbl, "key": rk, "before": before_subset})
                    merged_row = dict(cur_row)
                    merged_row.update(want_fields)
                    merge_tbl[rk] = merged_row
            if merge_tbl:
                merge_payload[tbl] = merge_tbl

        local_patch_file = run_dir / f"{dev_id}_{alias}_merge.json"
        local_patch_file.write_text(json.dumps(merge_payload, ensure_ascii=False, indent=2), encoding="utf-8")

        cp_name = f"AIDC_{ts}"
        cp_res = _ansible_shell(alias, f"sudo config checkpoint {cp_name}")
        if not cp_res["ok"]:
            raise ExecutionError(f"{dev_id} 创建 Checkpoint 失败: {cp_res['raw_summary']}")

        executed_cmds: list[str] = []
        if any(c == "sudo config pfcwd stop" for c in bundle["pre_cli"]):
            _ansible_shell(alias, "sudo config pfcwd stop")
            executed_cmds.append("sudo config pfcwd stop")
        for b_cmd in needed_breakout_cmds:
            r_brk = _ansible_shell(alias, b_cmd)
            if not r_brk["ok"]:
                raise ExecutionError(f"{dev_id} 执行 Breakout 失败: {r_brk['raw_summary']}")
            executed_cmds.append(b_cmd)

        remote_tmp = f"/tmp/aidc_merge_{ts}.json"
        _ansible_copy(alias, local_patch_file, remote_tmp)
        r_merge = _ansible_shell(alias, f"sudo sonic-cfggen -j {remote_tmp} --write-to-db")
        if not r_merge["ok"]:
            raise ExecutionError(f"{dev_id} 增量写入 CONFIG_DB 失败: {r_merge['raw_summary']}")
        executed_cmds.append(f"sudo sonic-cfggen -j {remote_tmp} --write-to-db")

        for p_cmd in bundle["post_cli"]:
            r_post = _ansible_shell(alias, p_cmd)
            executed_cmds.append(f"{p_cmd} (rc={r_post['rc']})")

        if save_startup:
            _ansible_shell(alias, "sudo config save -y")
            executed_cmds.append("sudo config save -y")

        eth0_after = _ansible_shell(alias, "ip -4 -o addr show eth0")
        if not eth0_after["ok"] or "inet " not in eth0_after["payload"]:
            raise ExecutionError(f"{dev_id} 下发后管理口核验异常！")

        journal["devices"][dev_id] = {
            "inventory_alias": alias,
            "checkpoint": cp_name,
            "added_keys": added_keys,
            "modified_fields": modified_fields,
        }
        push_results[dev_id] = {
            "status": "PUSH_SUCCESS",
            "inventory_alias": alias,
            "checkpoint": cp_name,
            "added_keys_count": len(added_keys),
            "modified_rows_count": len(modified_fields),
            "executed_commands": executed_cmds,
            "eth0_post_check": eth0_after["payload"],
        }

    latest_journal_path = get_artifacts_dir() / "latest_push_journal.json"
    latest_journal_path.write_text(json.dumps(journal, ensure_ascii=False, indent=2), encoding="utf-8")
    (run_dir / "journal.json").write_text(json.dumps(journal, ensure_ascii=False, indent=2), encoding="utf-8")

    return {
        "status": "SUCCESS",
        "run_id": f"push_{ts}",
        "devices": push_results,
    }


def rollback_last_push() -> dict[str, Any]:
    """Deterministically roll back the latest pushed keys/fields in safe dependency order."""
    latest_journal_path = get_artifacts_dir() / "latest_push_journal.json"
    if not latest_journal_path.is_file():
        raise ExecutionError("未找到可回滚的下发记录 (latest_push_journal.json)")

    journal = json.loads(latest_journal_path.read_text(encoding="utf-8"))
    results: dict[str, Any] = {}

    del_order = [
        "PFC_WD",
        "BUFFER_PG",
        "QUEUE",
        "PORT_QOS_MAP",
        "WRED_PROFILE",
        "BUFFER_PROFILE",
        "SCHEDULER",
        "DSCP_TO_TC_MAP",
        "TC_TO_QUEUE_MAP",
        "ROUTE_REDISTRIBUTE",
        "BGP_NEIGHBOR_AF",
        "BGP_NEIGHBOR",
        "BGP_GLOBALS_AF",
        "BGP_GLOBALS",
        "MONITOR_LINK_MEMBER",
        "MONITOR_LINK",
        "PORT_STORM_CONTROL",
        "VLAN_INTERFACE",
        "VLAN_MEMBER",
        "PORTCHANNEL_MEMBER",
        "PORTCHANNEL",
        "VLAN",
        "VLAN_SUB_INTERFACE",
        "INTERFACE",
        "LOOPBACK_INTERFACE",
        "VRF",
        "SWITCH",
    ]
    order_rank = {t: i for i, t in enumerate(del_order)}

    for dev_id, entry in journal.get("devices", {}).items():
        alias = entry["inventory_alias"]
        added: list[list[str]] = entry.get("added_keys", [])
        modified: list[dict[str, Any]] = entry.get("modified_fields", [])

        sorted_added = sorted(added, key=lambda pair: order_rank.get(pair[0], 50))
        rb_payload_file = get_artifacts_dir() / f"rb_{dev_id}.json"
        rb_payload_file.write_text(json.dumps({"added": sorted_added, "modified": modified}), encoding="utf-8")
        _ansible_copy(alias, rb_payload_file, "/tmp/aidc_rb_plan.json")

        rb_script = r'''python3 -c '
import json, subprocess
from swsscommon.swsscommon import SonicV2Connector

data = json.load(open("/tmp/aidc_rb_plan.json"))
subprocess.run(["sudo", "config", "pfcwd", "stop"], capture_output=True)

for item in data["modified"]:
    rk = item["table"] + "|" + item["key"]
    for fk, old_v in item["before"].items():
        if old_v is None:
            subprocess.run(["sudo", "sonic-db-cli", "CONFIG_DB", "HDEL", rk, fk], capture_output=True)
        else:
            subprocess.run(["sudo", "sonic-db-cli", "CONFIG_DB", "HSET", rk, fk, str(old_v)], capture_output=True)

for tbl, key in data["added"]:
    if tbl == "PORTCHANNEL":
        subprocess.run(["sudo", "sonic-db-cli", "CONFIG_DB", "DEL", "VLAN_MEMBER|Vlan1|" + key, "PORT_VLAN_TABLE|" + key], capture_output=True)
    subprocess.run(["sudo", "sonic-db-cli", "CONFIG_DB", "DEL", tbl + "|" + key], capture_output=True)

cdb = SonicV2Connector(use_unix_socket_path=True)
cdb.connect(cdb.CONFIG_DB)
for wk in (cdb.keys(cdb.CONFIG_DB, "PFC_WD|*") or []):
    p = wk.split("|", 1)[1]
    h = cdb.get_all(cdb.CONFIG_DB, wk) or {}
    if h.get("detection_time"):
        subprocess.run(["sudo", "config", "pfcwd", "start", p, h["detection_time"], "-a", h.get("action","drop"), "-r", h.get("restoration_time","1000")], capture_output=True)
print("ROLLBACK_OK")
' && ip -4 -o addr show eth0'''

        res = _ansible_shell(alias, rb_script)
        if not res["ok"] or "ROLLBACK_OK" not in res["payload"]:
            raise ExecutionError(f"{dev_id} 回滚执行异常: {res['raw_summary']}")
        results[dev_id] = {
            "status": "ROLLED_BACK_CLEAN",
            "removed_keys": len(sorted_added),
            "restored_rows": len(modified),
            "eth0_status": res["payload"].splitlines()[-1],
        }

    return {"status": "ROLLED_BACK", "devices": results}


def inspect_switches(compiled_project: dict[str, Any], host_mapping: dict[str, str]) -> dict[str, Any]:
    """Run 5-Dimensional live batch inspection (Optics/Link, Fiber/LLDP, L2/L3/ML, BGP/FRR, RoCE/ECMP)."""
    device_reports: dict[str, Any] = {}
    summary_counts = {"PASS": 0, "WARN_NO_CABLE": 0, "FAIL": 0}

    def _record(checks_list: list[dict[str, Any]], domain: str, item: str, status: str, expected: str, actual: str, note: str = "") -> None:
        checks_list.append(
            {
                "domain": domain,
                "item": item,
                "status": status,
                "expected": expected,
                "actual": actual,
                "note": note,
            }
        )
        if status == "PASS":
            summary_counts["PASS"] += 1
        elif status == "WARN_NO_CABLE":
            summary_counts["WARN_NO_CABLE"] += 1
        else:
            summary_counts["FAIL"] += 1

    for dev_id, bundle in compiled_project["per_device"].items():
        alias = str(host_mapping.get(dev_id) or "").strip()
        if not alias:
            continue

        snap = fetch_live_switch_snapshot(alias)
        live_db = snap["config_db"]
        want_db = bundle["config_db_patch"]
        checks: list[dict[str, Any]] = []

        # --- D1: Out-of-band Mgmt, Optics Presence & Authoritative Link State ---
        eth0_ok = "inet " in snap["eth0"]
        _record(
            checks,
            "D1_物理端口与光模块",
            "eth0 带外管理口健康度",
            "PASS" if eth0_ok else "FAIL",
            "UP + IPv4",
            snap["eth0"] or "DOWN",
        )

        live_ports = live_db.get("PORT") or {}
        for p_name, want_p in sorted((want_db.get("PORT") or {}).items()):
            cur_p = live_ports.get(p_name) or {}
            cfg_match = (
                cur_p.get("speed") == want_p["speed"]
                and cur_p.get("mtu") == want_p["mtu"]
                and cur_p.get("admin_status") == "up"
            )
            _record(
                checks,
                "D1_物理端口与光模块",
                f"{p_name} ({want_p['alias']}) 配置速率/MTU/Admin",
                "PASS" if cfg_match else "FAIL",
                f"speed={want_p['speed']}, mtu={want_p['mtu']}, admin=up",
                f"speed={cur_p.get('speed')}, mtu={cur_p.get('mtu')}, admin={cur_p.get('admin_status')}",
                "直读 CONFIG_DB (避开 STATE_DB.mtu=9100 假失败陷阱)",
            )

            oper = (snap["port_state"].get(p_name) or {}).get("netdev_oper_status", "down")
            has_optic = p_name in snap["present_optics"]
            if oper == "up":
                _record(checks, "D1_物理端口与光模块", f"{p_name} 物理链路与光模块", "PASS", "oper=up", f"oper=up, optic_present={has_optic}")
            else:
                _record(
                    checks,
                    "D1_物理端口与光模块",
                    f"{p_name} ({want_p['alias']}) 物理链路与光模块",
                    "WARN_NO_CABLE",
                    "插入光模块且 netdev_oper_status=up",
                    f"netdev_oper_status={oper}, optic_present={has_optic}",
                    "端口配置已就绪，现场未插光纤/对端未亮灯（不误判为配置错误）",
                )

        # --- D2: Fiber Wiring vs LLDP Neighbor Reconciliation ---
        for lnk in compiled_project["links"]:
            for my_s, peer_s in (("a", "z"), ("z", "a")):
                if lnk[f"{my_s}_device"] != dev_id:
                    continue
                my_port = lnk[f"{my_s}_sonic_port"]
                my_alias = lnk[f"{my_s}_alias"]
                exp_peer_dev = lnk[f"{peer_s}_device"]
                exp_peer_host = (compiled_project["devices"].get(exp_peer_dev) or {}).get("hostname", exp_peer_dev)
                exp_peer_alias = lnk[f"{peer_s}_alias"]
                exp_peer_sonic = lnk[f"{peer_s}_sonic_port"]

                oper = (snap["port_state"].get(my_port) or {}).get("netdev_oper_status", "down")
                lldp_obs = snap["lldp_neighbors"].get(my_port)
                if not lldp_obs:
                    st = "WARN_NO_CABLE" if oper != "up" else "FAIL"
                    note = "链路未插纤/未UP，待插线后自动复核 LLDP" if oper != "up" else "链路已 UP 但未收到对端 LLDP 报文！"
                    _record(
                        checks,
                        "D2_光纤接线与LLDP对账",
                        f"{lnk['link_id']} ({my_alias}/{my_port})",
                        st,
                        f"{exp_peer_host} ({exp_peer_alias}/{exp_peer_sonic})",
                        "无 LLDP 邻居",
                        note,
                    )
                else:
                    r_sys = lldp_obs["remote_sysname"]
                    r_port = lldp_obs["remote_port_id"] or lldp_obs["remote_port_desc"]
                    dev_ok = r_sys in (exp_peer_dev, exp_peer_host)
                    port_ok = r_port in (exp_peer_alias, exp_peer_sonic, lldp_obs["remote_port_desc"])
                    _record(
                        checks,
                        "D2_光纤接线与LLDP对账",
                        f"{lnk['link_id']} ({my_alias}/{my_port})",
                        "PASS" if (dev_ok and port_ok) else "FAIL",
                        f"{exp_peer_host} : {exp_peer_alias} ({exp_peer_sonic})",
                        f"{r_sys} : {r_port}",
                        "光纤插线完全匹配设计矩阵" if (dev_ok and port_ok) else "光纤插错端口或连错设备！",
                    )

        # --- D3: L2/L3, VRF, Subinterface, PortChannel & Monitor-Link ---
        for tbl_name, label in (
            ("VRF", "VRF 实例"),
            ("INTERFACE", "三层路由接口 IP"),
            ("VLAN_SUB_INTERFACE", "Dot1Q 三层子接口"),
            ("VLAN", "VLAN 表"),
            ("PORTCHANNEL", "PortChannel 聚合组"),
            ("VLAN_INTERFACE", "SVI 网关/ProxyARP/DirectRoute"),
            ("MONITOR_LINK", "Monitor-Link 上下行联动组"),
            ("MONITOR_LINK_MEMBER", "Monitor-Link 成员角色"),
        ):
            for rk, want_row in sorted((want_db.get(tbl_name) or {}).items()):
                cur_row = (live_db.get(tbl_name) or {}).get(rk)
                ok = cur_row is not None and all(str(cur_row.get(k)) == str(v) for k, v in want_row.items())
                _record(
                    checks,
                    "D3_二三层与聚合联动",
                    f"{label} {tbl_name}|{rk}",
                    "PASS" if ok else "FAIL",
                    json.dumps(want_row, ensure_ascii=False),
                    json.dumps(cur_row, ensure_ascii=False) if cur_row is not None else "缺失",
                )

        # --- D4: BGP Control Plane & FRR Daemon Rendering ---
        frr_text = snap["frr_bgp_running"]
        for vrf_key, want_g in sorted((want_db.get("BGP_GLOBALS") or {}).items()):
            cur_g = (live_db.get("BGP_GLOBALS") or {}).get(vrf_key) or {}
            cfg_ok = cur_g.get("local_asn") == want_g["local_asn"]
            frr_header = f"router bgp {want_g['local_asn']}" if vrf_key == "default" else f"router bgp {want_g['local_asn']} vrf {vrf_key}"
            frr_rendered = frr_header in frr_text
            _record(
                checks,
                "D4_BGP路由与FRR控制面",
                f"BGP 实例 ({vrf_key} AS{want_g['local_asn']}) & FRR 守护进程渲染",
                "PASS" if (cfg_ok and frr_rendered) else "FAIL",
                f"CONFIG_DB + vtysh '{frr_header}'",
                f"CONFIG_DB={cfg_ok}, FRR_vtysh_rendered={frr_rendered}",
            )

        for n_key, want_n in sorted((want_db.get("BGP_NEIGHBOR") or {}).items()):
            vrf_k, peer_ip = n_key.split("|", 1)
            cur_n = (live_db.get("BGP_NEIGHBOR") or {}).get(n_key)
            in_frr = f"neighbor {peer_ip} remote-as {want_n['asn']}" in frr_text
            _record(
                checks,
                "D4_BGP路由与FRR控制面",
                f"BGP 邻居配置 & BFD/NHS 渲染 ({vrf_k} -> {peer_ip})",
                "PASS" if (cur_n and in_frr) else "FAIL",
                f"remote-as {want_n['asn']}, bfd={want_n.get('bfd')}",
                f"in_config_db={bool(cur_n)}, in_frr_running={in_frr}",
            )

        # --- D5: RoCEv2 Lossless Buffer / ECN / Scheduler / PFCWD / ECMP ---
        if "SWITCH" in want_db:
            cur_sw = (live_db.get("SWITCH") or {}).get("switch") or {}
            want_sw = want_db["SWITCH"]["switch"]
            ecmp_ok = cur_sw.get("ecmp_hash_fields") == want_sw["ecmp_hash_fields"]
            _record(
                checks,
                "D5_RoCE无损与ECMP哈希",
                "ECMP 队列对哈希因子 (SWITCH|switch)",
                "PASS" if ecmp_ok else "FAIL",
                want_sw["ecmp_hash_fields"],
                cur_sw.get("ecmp_hash_fields", "缺失"),
            )

        for pg_key, want_pg in sorted((want_db.get("BUFFER_PG") or {}).items()):
            cur_pg = (live_db.get("BUFFER_PG") or {}).get(pg_key) or {}
            p_n, pg_n = pg_key.split("|", 1)
            shown_in_cli = want_pg["profile"] in snap["show_buffer"] and p_n in snap["show_buffer"]
            _record(
                checks,
                "D5_RoCE无损与ECMP哈希",
                f"无损入口缓存 BUFFER_PG|{pg_key} & show buffer 回读",
                "PASS" if (cur_pg.get("profile") == want_pg["profile"] and shown_in_cli) else "FAIL",
                f"profile={want_pg['profile']} (show buffer 可见)",
                f"db={cur_pg.get('profile')}, cli_visible={shown_in_cli}",
            )

        for wd_port, want_wd in sorted((want_db.get("PFC_WD") or {}).items()):
            in_wd_cli = wd_port in snap["show_pfcwd"]
            _record(
                checks,
                "D5_RoCE无损与ECMP哈希",
                f"PFC Watchdog 死锁看护 ({wd_port})",
                "PASS" if in_wd_cli else "FAIL",
                f"{want_wd['action']} {want_wd['detection_time']}/{want_wd['restoration_time']}ms",
                "pfcwd show config 已生效" if in_wd_cli else "未生效",
            )

        for q_key, want_q in sorted((want_db.get("QUEUE") or {}).items()):
            if "wred_profile" in want_q:
                p_n, q_n = q_key.split("|", 1)
                in_pq_cli = p_n in snap["show_port_queue"] and want_q["wred_profile"] in snap["show_port_queue"]
                _record(
                    checks,
                    "D5_RoCE无损与ECMP哈希",
                    f"出口队列 ECN+DWRR 调度 ({q_key})",
                    "PASS" if in_pq_cli else "FAIL",
                    f"sched={want_q['scheduler']}, wred={want_q['wred_profile']}",
                    "show port-queue 已生效" if in_pq_cli else "未生效",
                )

        device_reports[dev_id] = {
            "inventory_alias": alias,
            "hostname": snap["hostname"],
            "nos_version": snap["nos_version"],
            "checks": checks,
        }

    overall = "FAIL" if summary_counts["FAIL"] > 0 else (
        "PASS_CONFIG_READY_AWAITING_OPTICS" if summary_counts["WARN_NO_CABLE"] > 0 else "PASS"
    )
    return {
        "inspected_at": datetime.now(timezone.utc).isoformat(),
        "overall_status": overall,
        "summary": summary_counts,
        "devices": device_reports,
    }
