"""Stage 00 Y-Shaped Dual-Entry Onboarding (ZTP + Non-ZTP SSH Discovery) & Factory-Clean Sanitizer.

Verified against Huaqin NWS8420 (NS8420-128Q1A) running evex-nos 1.0.2~rc.1_B48:
  - Protects eth0 out-of-band management (MGMT_INTERFACE), user accounts, CoPP CPU queues/schedulers,
    system default QoS maps ('default'), and built-in buffer profiles ('pg_lossless_DOWN', 'queue_lossless').
  - Provides both dry-run audit and reversible one-click baseline sanitization with pre-sanitize backup.
"""

from __future__ import annotations

from datetime import datetime, timezone
import ipaddress
import json
from pathlib import Path
import shlex
import socket
import subprocess
from typing import Any

from .executor_inspector import (
    ARTIFACTS_DIR,
    get_artifacts_dir,
    DEFAULT_INVENTORY,
    ExecutionError,
    _ansible_copy,
    _ansible_shell,
    fetch_live_switch_snapshot,
    list_inventory_hosts,
)

import os
_DEFAULT_RUNTIME_DIR = Path(__file__).resolve().parents[1] / "runtime_state"
RUNTIME_DIR = _DEFAULT_RUNTIME_DIR
ZTP_REGISTRY_FILE = RUNTIME_DIR / "ztp_registry.json"
ZTP_BINDINGS_FILE = RUNTIME_DIR / "ztp_sn_bindings.json"


def get_runtime_dir() -> Path:
    env_d = os.environ.get("AIDC_RUNTIME_DIR", "").strip()
    if env_d:
        return Path(env_d)
    return RUNTIME_DIR


def get_ztp_registry_file() -> Path:
    if os.environ.get("AIDC_RUNTIME_DIR", "").strip() or RUNTIME_DIR != _DEFAULT_RUNTIME_DIR:
        return get_runtime_dir() / "ztp_registry.json"
    return ZTP_REGISTRY_FILE


def get_ztp_bindings_file() -> Path:
    if os.environ.get("AIDC_RUNTIME_DIR", "").strip() or RUNTIME_DIR != _DEFAULT_RUNTIME_DIR:
        return get_runtime_dir() / "ztp_sn_bindings.json"
    return ZTP_BINDINGS_FILE

# Tables that MUST NEVER be deleted or altered during factory-clean sanitization
PROTECTED_SYSTEM_TABLES = {
    "MGMT_INTERFACE",
    "MGMT_PORT",
    "MGMT_VRF_CONFIG",
    "DEVICE_METADATA",
    "USER_TABLE",
    "USERS",
    "PASSW_HARDENING",
    "AAA",
    "TACPLUS",
    "RADIUS",
    "NTP",
    "NTP_SERVER",
    "SYSLOG_CONFIG",
    "SYSLOG_CONFIG_FEATURE",
    "SYSLOG_SERVER",
    "SNMP",
    "SNMP_COMMUNITY",
    "TELEMETRY",
    "TELEMETRY_CLIENT",
    "FEATURE",
    "AUTO_TECHSUPPORT",
    "AUTO_TECHSUPPORT_FEATURE",
    "FLEX_COUNTER_TABLE",
    "BGP_DEVICE_GLOBAL",
    "CRM",
    "VERSIONS",
    "KDUMP",
    "LOGGER",
    "BANNER_MESSAGE",
    "TIME",
    "SYSTEM_DEFAULTS",
    "DOT1P_TO_TC_MAP",
    "TC_AND_COLOR_TO_DOT1P_MAP",
    "TC_AND_COLOR_TO_DSCP_MAP",
    "BREAKOUT_CFG",
    "PORT",
}

# Pure business/lab tables that should be completely empty on a factory-clean switch
WIPE_ENTIRE_BUSINESS_TABLES_ORDERED = [
    # 1. Watchdogs & lossless PG bindings first
    "PFC_WD",
    "BUFFER_PG",
    "WRED_PROFILE",
    "PORT_STORM_CONTROL",
    # 2. Monitor-Link & Switch hash overrides
    "MONITOR_LINK_MEMBER",
    "MONITOR_LINK",
    "SWITCH",
    # 3. Routing protocols, BFD, ACL, Route-maps, Static routes
    "BFD_PEER_SINGLE_HOP",
    "BFD_PEER_MULTI_HOP",
    "ROUTE_REDISTRIBUTE",
    "BGP_NEIGHBOR_AF",
    "BGP_NEIGHBOR",
    "BGP_PEER_GROUP_AF",
    "BGP_PEER_GROUP",
    "BGP_GLOBALS_AF_NETWORK",
    "BGP_GLOBALS_AF",
    "BGP_GLOBALS",
    "OSPFV2_INTERFACE",
    "OSPFV2_ROUTER_AREA",
    "OSPFV2_ROUTER",
    "ROUTE_MAP_SET",
    "ROUTE_MAP_MATCH",
    "ROUTE_MAP",
    "STATIC_ROUTE",
    "ACL_RULE",
    "ACL_TABLE",
    # 4. Overlay / EVPN / Bridge domains (BRIDGE references VXLAN_TUNNEL -> delete BRIDGE first)
    "FDB",
    "BRIDGE_PORT",
    "BRIDGE_INTERFACE",
    "BRIDGE",
    "VXLAN_TUNNEL_MAP",
    "VXLAN_TUNNEL",
    # 5. L2/L3 interfaces, SVI, PortChannel, VLAN, Subinterfaces, Loopback, VRF
    "VLAN_INTERFACE",
    "VLAN_MEMBER",
    "PORT_VLAN_TABLE",
    "PORTCHANNEL_MEMBER",
    "PORTCHANNEL",
    "VLAN",
    "VLAN_SUB_INTERFACE",
    "INTERFACE",
    "LOOPBACK_INTERFACE",
    "VRF",
]

BUILTIN_BUFFER_PROFILES = {"pg_lossless_DOWN", "queue_lossless"}
CLEAN_PORT_QOS_ROW = {
    "default_tc": "BE",
    "dot1p_to_tc_map": "default",
    "dscp_to_tc_map": "default",
    "tc_and_color_to_dot1p_map": "default",
    "tc_and_color_to_dscp_map": "default",
    "tc_to_queue_map": "default",
    "trust_mode": "trust_dscp",
}
DIRTY_PORT_FIELDS = ("link_mode", "pvid", "delay_up", "description")


# ==============================================================================
# 1. Factory-Clean Check & Reversible One-Click Baseline Sanitizer
# ==============================================================================


def check_factory_clean(host_alias: str) -> dict[str, Any]:
    """Inspect live switch CONFIG_DB and list every non-factory residual table/entry."""
    snap = fetch_live_switch_snapshot(host_alias)
    if "inet " not in snap["eth0"]:
        raise ExecutionError(f"{host_alias} eth0 带外管理口异常，拒绝扫描: {snap['eth0']}")

    db = snap["config_db"]
    residual_items: list[dict[str, Any]] = []

    # A. Entire business tables (keep default Vlan1 row in VLAN / VLAN_MEMBER)
    for tbl in WIPE_ENTIRE_BUSINESS_TABLES_ORDERED:
        raw_rows = db.get(tbl) or {}
        if tbl == "VLAN":
            rows = {k: v for k, v in raw_rows.items() if k != "Vlan1"}
        else:
            rows = raw_rows
        if rows:
            residual_items.append(
                {
                    "category": "business_table",
                    "table": tbl,
                    "count": len(rows),
                    "sample_keys": sorted(rows.keys())[:6],
                }
            )

    # B. Mixed tables containing both factory CPU/default rows and user rows
    user_queues = [k for k in (db.get("QUEUE") or {}) if not k.startswith("CPU|")]
    if user_queues:
        residual_items.append(
            {"category": "mixed_table", "table": "QUEUE (非CPU队列)", "count": len(user_queues), "sample_keys": sorted(user_queues)[:6]}
        )

    user_scheds = [k for k in (db.get("SCHEDULER") or {}) if not k.startswith("cpu_")]
    if user_scheds:
        residual_items.append(
            {"category": "mixed_table", "table": "SCHEDULER (非CPU调度器)", "count": len(user_scheds), "sample_keys": sorted(user_scheds)[:6]}
        )

    user_bufs = [k for k in (db.get("BUFFER_PROFILE") or {}) if k not in BUILTIN_BUFFER_PROFILES]
    if user_bufs:
        residual_items.append(
            {"category": "mixed_table", "table": "BUFFER_PROFILE (自定义缓存模板)", "count": len(user_bufs), "sample_keys": sorted(user_bufs)[:6]}
        )

    for map_tbl in ("DSCP_TO_TC_MAP", "TC_TO_QUEUE_MAP"):
        user_maps = [k for k in (db.get(map_tbl) or {}) if k != "default"]
        if user_maps:
            residual_items.append(
                {"category": "mixed_table", "table": f"{map_tbl} (非default映射)", "count": len(user_maps), "sample_keys": sorted(user_maps)[:6]}
            )

    # C. Dirty PORT_QOS_MAP rows (excluding CPU)
    dirty_pq = []
    for pk, row in (db.get("PORT_QOS_MAP") or {}).items():
        if pk == "CPU":
            continue
        if any(row.get(k) != v for k, v in CLEAN_PORT_QOS_ROW.items()) or "pfc_enable" in row or "pfcwd_sw_enable" in row:
            dirty_pq.append(pk)
    if dirty_pq:
        residual_items.append(
            {"category": "port_reset", "table": "PORT_QOS_MAP (已绑PFC/自定义QoS端口)", "count": len(dirty_pq), "sample_keys": sorted(dirty_pq)[:6]}
        )

    # D. Dirty PORT attributes (link_mode / pvid / delay_up / description)
    dirty_ports = []
    for pk, row in (db.get("PORT") or {}).items():
        if any(f in row for f in DIRTY_PORT_FIELDS):
            dirty_ports.append(pk)
    if dirty_ports:
        residual_items.append(
            {"category": "port_reset", "table": "PORT (残留二层pvid/delay_up/描述)", "count": len(dirty_ports), "sample_keys": sorted(dirty_ports)[:6]}
        )

    # E. Non-default Breakout ports (advisory, reported separately)
    non_default_breakouts = {
        k: v.get("brkout_mode")
        for k, v in (db.get("BREAKOUT_CFG") or {}).items()
        if v.get("brkout_mode") != "1x400G[200G,100G]"
    }

    total_dirty = sum(item["count"] for item in residual_items)
    return {
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "inventory_alias": host_alias,
        "hostname": snap["hostname"],
        "nos_version": snap["nos_version"],
        "hwsku": snap["hwsku"],
        "eth0_protected": snap["eth0"],
        "is_factory_clean": total_dirty == 0,
        "total_residual_entries": total_dirty,
        "residual_breakdown": residual_items,
        "non_default_breakouts": non_default_breakouts,
    }


def sanitize_to_baseline(host_alias: str, *, dry_run: bool = False) -> dict[str, Any]:
    """Wash residual business/lab configs to a clean factory baseline while strictly preserving eth0 & system CoPP."""
    audit = check_factory_clean(host_alias)
    if dry_run or audit["is_factory_clean"]:
        return {
            "mode": "DRY_RUN" if dry_run else "ALREADY_CLEAN",
            "audit_before": audit,
        }

    get_artifacts_dir().mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    san_dir = get_artifacts_dir() / f"sanitize_{ts}"
    san_dir.mkdir(parents=True, exist_ok=True)

    # 1. Save full raw backup on switch AND fetch non-sensitive snapshot locally before touching anything
    cp_name = f"AIDC_PRE_SANITIZE_{ts}"
    remote_bak = f"/etc/sonic/checkpoints/{cp_name}_full_raw.json"
    bak_res = _ansible_shell(
        host_alias,
        f"sudo config checkpoint {cp_name} && sudo sh -c 'sonic-cfggen -d --print-data > {remote_bak}' && ls -lh {remote_bak}",
    )
    if not bak_res["ok"]:
        raise ExecutionError(f"{host_alias} 洗白前创建全量安全备份失败，已中止: {bak_res['raw_summary']}")

    plan_file = san_dir / "sanitize_plan.json"
    plan_payload = {
        "wipe_tables": WIPE_ENTIRE_BUSINESS_TABLES_ORDERED,
        "builtin_buffers": sorted(BUILTIN_BUFFER_PROFILES),
        "clean_port_qos": CLEAN_PORT_QOS_ROW,
        "dirty_port_fields": list(DIRTY_PORT_FIELDS),
        "protected_tables": sorted(PROTECTED_SYSTEM_TABLES),
    }
    plan_file.write_text(json.dumps(plan_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    _ansible_copy(host_alias, plan_file, "/tmp/aidc_sanitize_plan.json")

    remote_cleaner = r'''python3 -c '
import json, subprocess
from swsscommon.swsscommon import SonicV2Connector

plan = json.load(open("/tmp/aidc_sanitize_plan.json"))
protected = set(plan["protected_tables"])

# Stop PFC watchdog first so queue/PG removal never hits active watchdog lock
subprocess.run(["sudo", "config", "pfcwd", "stop"], capture_output=True)

db = SonicV2Connector(use_unix_socket_path=True)
db.connect(db.CONFIG_DB)

deleted_count = 0

def del_keys(pattern, keep_fn=None):
    global deleted_count
    keys = db.keys(db.CONFIG_DB, pattern) or []
    batch = []
    for full_k in keys:
        tbl, rk = full_k.split("|", 1)
        if tbl in protected:
            continue
        if keep_fn and keep_fn(rk):
            continue
        batch.append(full_k)
    for i in range(0, len(batch), 64):
        chunk = batch[i:i+64]
        subprocess.run(["sudo", "sonic-db-cli", "CONFIG_DB", "DEL", *chunk], capture_output=True)
        deleted_count += len(chunk)

# 1. Reset PORT_QOS_MAP on Ethernet* before deleting QoS profiles/maps (never touch CPU)
for full_k in (db.keys(db.CONFIG_DB, "PORT_QOS_MAP|*") or []):
    _, pk = full_k.split("|", 1)
    if pk == "CPU":
        continue
    cur = db.get_all(db.CONFIG_DB, full_k) or {}
    for extra_f in ("pfc_enable", "pfcwd_sw_enable", "pfc_wd_action"):
        if extra_f in cur:
            subprocess.run(["sudo", "sonic-db-cli", "CONFIG_DB", "HDEL", full_k, extra_f], capture_output=True)
    for fk, fv in plan["clean_port_qos"].items():
        if cur.get(fk) != fv:
            subprocess.run(["sudo", "sonic-db-cli", "CONFIG_DB", "HSET", full_k, fk, fv], capture_output=True)

# 2. Clean mixed QoS tables while preserving CPU & default rows
del_keys("QUEUE|*", keep_fn=lambda rk: rk.startswith("CPU|"))
del_keys("SCHEDULER|*", keep_fn=lambda rk: rk.startswith("cpu_"))
del_keys("BUFFER_PROFILE|*", keep_fn=lambda rk: rk in set(plan["builtin_buffers"]))
del_keys("DSCP_TO_TC_MAP|*", keep_fn=lambda rk: rk == "default")
del_keys("TC_TO_QUEUE_MAP|*", keep_fn=lambda rk: rk == "default")

# 3. Delete pure business tables in strict reverse dependency order (keep default Vlan1)
for tbl in plan["wipe_tables"]:
    if tbl not in protected:
        if tbl == "VLAN":
            del_keys("VLAN|*", keep_fn=lambda rk: rk == "Vlan1")
        else:
            del_keys(tbl + "|*")

# 4. Clean residual L2/delay fields on PORT|Ethernet* without touching speed/lanes/fec/admin/mtu
for full_k in (db.keys(db.CONFIG_DB, "PORT|Ethernet*") or []):
    cur = db.get_all(db.CONFIG_DB, full_k) or {}
    rm_fields = [f for f in plan["dirty_port_fields"] if f in cur]
    if rm_fields:
        subprocess.run(["sudo", "sonic-db-cli", "CONFIG_DB", "HDEL", full_k, *rm_fields], capture_output=True)

# 5. Also clean running FRR BGP/OSPF residuals so daemon state matches empty CONFIG_DB
frr_cfg = subprocess.run(["sudo", "vtysh", "-c", "show running-config"], capture_output=True, text=True).stdout
vty_cmds = ["configure terminal"]
for line in frr_cfg.splitlines():
    if line.startswith("router bgp ") or line.startswith("router ospf") or line.startswith("route-map ") or line.startswith("ip route "):
        vty_cmds.append("no " + line.strip())
if len(vty_cmds) > 1:
    args = ["sudo", "vtysh"]
    for vc in vty_cmds:
        args.extend(["-c", vc])
    subprocess.run(args, capture_output=True)

print("SANITIZE_DONE deleted=" + str(deleted_count))
' && ip -4 -o addr show eth0'''

    res = _ansible_shell(host_alias, remote_cleaner)
    if not res["ok"] or "SANITIZE_DONE" not in res["payload"]:
        raise ExecutionError(f"{host_alias} 洗白执行失败: {res['raw_summary']}")

    audit_after = check_factory_clean(host_alias)
    record = {
        "timestamp": ts,
        "inventory_alias": host_alias,
        "checkpoint": cp_name,
        "remote_full_backup": remote_bak,
        "audit_before": audit,
        "audit_after": audit_after,
    }
    (get_artifacts_dir() / "latest_sanitize_journal.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (san_dir / "sanitize_record.json").write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"mode": "SANITIZED", **record}


def restore_pre_sanitize_backup() -> dict[str, Any]:
    """Restore switch CONFIG_DB back to the exact pre-sanitize backup if engineer wants to undo washing."""
    jpath = get_artifacts_dir() / "latest_sanitize_journal.json"
    if not jpath.is_file():
        raise ExecutionError("未找到洗白备份记录 (latest_sanitize_journal.json)")
    rec = json.loads(jpath.read_text(encoding="utf-8"))
    alias = rec["inventory_alias"]
    remote_bak = rec["remote_full_backup"]

    # Incremental write-to-db restores all deleted business keys without touching running eth0 link
    res = _ansible_shell(
        alias,
        f"test -f {shlex.quote(remote_bak)} && sudo sonic-cfggen -j {shlex.quote(remote_bak)} --write-to-db && ip -4 -o addr show eth0",
    )
    if not res["ok"]:
        raise ExecutionError(f"恢复洗白前备份失败: {res['raw_summary']}")
    return {
        "status": "RESTORED_PRE_SANITIZE",
        "inventory_alias": alias,
        "restored_from": remote_bak,
        "audit_now": check_factory_clean(alias),
    }


# ==============================================================================
# 2. Stage 00 Dual-Entry Onboarding: ZTP Server Endpoints + Non-ZTP IP Scan
# ==============================================================================


def load_ztp_registry() -> list[dict[str, Any]]:
    get_runtime_dir().mkdir(parents=True, exist_ok=True)
    if get_ztp_registry_file().is_file():
        return json.loads(get_ztp_registry_file().read_text(encoding="utf-8"))
    return []


def load_ztp_sn_bindings() -> dict[str, dict[str, str]]:
    get_runtime_dir().mkdir(parents=True, exist_ok=True)
    if get_ztp_bindings_file().is_file():
        return json.loads(get_ztp_bindings_file().read_text(encoding="utf-8"))
    return {}


def save_ztp_sn_bindings(bindings: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    get_runtime_dir().mkdir(parents=True, exist_ok=True)
    get_ztp_bindings_file().write_text(json.dumps(bindings, ensure_ascii=False, indent=2), encoding="utf-8")
    return bindings


def build_sonic_ztp_json(controller_base_url: str, target_firmware_url: str = "") -> dict[str, Any]:
    """Generate Broadcom/Huaqin sonic-ztp 1.0.0 compliant ztp.json payload."""
    base = controller_base_url.rstrip("/")
    sections: dict[str, Any] = {}
    if target_firmware_url.strip():
        sections["01-firmware-align"] = {
            "firmware": {
                "install": {
                    "url": {"source": target_firmware_url.strip()},
                    "set-next-boot": True,
                }
            },
            "reboot-on-success": True,
        }
    sections["02-aidc-day0-onboarding"] = {
        "plugin": {
            "url": {"source": f"{base}/ztp/provision.sh"},
        },
        "description": "AIDC Day-0 SSH key injection, static eth0 assignment by SN, and controller callback",
    }
    return {"ztp": sections}


def build_sonic_ztp_provision_script(controller_base_url: str) -> str:
    """Generate Day-0 shell plugin executed by sonic-ztp on fresh switches."""
    base = controller_base_url.rstrip("/")
    ssh_pub = ""
    for cand in (Path.home() / ".ssh" / "id_ed25519.pub", Path.home() / ".ssh" / "id_rsa.pub"):
        if cand.is_file():
            ssh_pub = cand.read_text(encoding="utf-8").strip()
            break

    return f"""#!/bin/bash
set -e
CONTROLLER="{base}"
SERIAL=$(sudo decode-syseeprom -s 2>/dev/null || show version | awk -F': ' '/Serial Number/{{print $2}}' | tr -d ' \\r\\n')
MAC=$(ip link show eth0 | awk '/ether/{{print $2}}')
MGMT_IP=$(ip -4 -o addr show eth0 | awk '{{print $4}}')
HOSTNAME=$(hostname)
HWSKU=$(show version | awk -F': ' '/HwSKU/{{print $2}}' | tr -d ' \\r\\n')
NOS_VER=$(show version | awk -F': ' '/SONiC Software Version/{{print $2}}' | tr -d '\\r\\n')

# 1. Inject controller SSH public key for passwordless Ansible management
if [ -n "{ssh_pub}" ]; then
  mkdir -p /home/admin/.ssh
  grep -qxF "{ssh_pub}" /home/admin/.ssh/authorized_keys 2>/dev/null || echo "{ssh_pub}" >> /home/admin/.ssh/authorized_keys
  chown -R admin:admin /home/admin/.ssh
  chmod 700 /home/admin/.ssh && chmod 600 /home/admin/.ssh/authorized_keys
fi

# 2. Check-in with AIDC Delivery Platform Stage 00 Registry & fetch optional SN->static IP binding
RESP=$(curl -sS -X POST "$CONTROLLER/api/ztp/callback" \\
  -H "Content-Type: application/json" \\
  -d "{{\\"serial\\":\\"$SERIAL\\",\\"mac\\":\\"$MAC\\",\\"mgmt_ip\\":\\"$MGMT_IP\\",\\"hostname\\":\\"$HOSTNAME\\",\\"hwsku\\":\\"$HWSKU\\",\\"nos_version\\":\\"$NOS_VER\\"}}" || echo '{{}}')

echo "AIDC Stage-00 ZTP check-in response: $RESP"
exit 0
"""


def register_ztp_callback(payload: dict[str, Any]) -> dict[str, Any]:
    """Record a ZTP switch check-in and return any pre-planned static IP / hostname binding for its SN."""
    get_runtime_dir().mkdir(parents=True, exist_ok=True)
    reg = load_ztp_registry()
    bindings = load_ztp_sn_bindings()
    sn = str(payload.get("serial") or "").strip() or f"UNKNOWN-{len(reg)+1}"
    entry = {
        "onboarding_mode": "ZTP_AUTO",
        "serial": sn,
        "mac": str(payload.get("mac") or ""),
        "mgmt_ip": str(payload.get("mgmt_ip") or ""),
        "hostname": str(payload.get("hostname") or ""),
        "hwsku": str(payload.get("hwsku") or ""),
        "nos_version": str(payload.get("nos_version") or ""),
        "checked_in_at": datetime.now(timezone.utc).isoformat(),
        "planned_binding": bindings.get(sn) or {},
    }
    reg = [r for r in reg if r.get("serial") != sn]
    reg.append(entry)
    get_ztp_registry_file().write_text(json.dumps(reg, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"status": "REGISTERED", "assigned": bindings.get(sn) or {}, "entry": entry}


def generate_ztp_dnsmasq_template(
    listen_interface: str = "eth_oob",
    dhcp_range_start: str = "192.168.200.50",
    dhcp_range_end: str = "192.168.200.150",
    netmask: str = "255.255.255.0",
    controller_ip: str = "192.168.200.1",
    controller_port: int = 8788,
) -> str:
    """Generate isolated OOB management network dnsmasq config with SONiC DHCP Option 67 & 239."""
    ztp_url = f"http://{controller_ip}:{controller_port}/ztp/ztp.json"
    return "\n".join(
        [
            "# AIDC Stage-00 Isolated ZTP DHCP Configuration (dnsmasq)",
            "# SAFETY WARNING: Run ONLY on dedicated/isolated OOB management VLAN, NEVER on corporate office LAN!",
            f"interface={listen_interface}",
            "bind-interfaces",
            "port=0",
            f"dhcp-range={dhcp_range_start},{dhcp_range_end},{netmask},12h",
            f"dhcp-option=option:router,{controller_ip}",
            f"# SONiC ZTP standard DHCP Option 239 & Option 67 bootfile-name",
            f"dhcp-option=239,{ztp_url}",
            f"dhcp-option=67,{ztp_url}",
            "log-dhcp",
            "",
        ]
    )


def expand_ip_targets(ip_spec: str) -> list[str]:
    """Parse '198.51.100.29', '198.51.100.28-30', or '198.51.100.28/30' (max 64 hosts per scan)."""
    ips: list[str] = []
    for part in str(ip_spec or "").split(","):
        tok = part.strip()
        if not tok:
            continue
        if "/" in tok:
            net = ipaddress.IPv4Network(tok, strict=False)
            ips.extend(str(h) for h in list(net.hosts())[:64])
        elif "-" in tok and tok.count(".") == 3:
            prefix, last_range = tok.rsplit(".", 1)
            s_str, e_str = last_range.split("-", 1)
            for last_oct in range(int(s_str), int(e_str) + 1):
                ips.append(f"{prefix}.{last_oct}")
        else:
            ipaddress.IPv4Address(tok)
            ips.append(tok)
    if len(ips) > 64:
        raise ValueError("单次扫描最多支持 64 个管理 IP")
    return list(dict.fromkeys(ips))


def scan_non_ztp_switches(ip_spec: str) -> dict[str, Any]:
    """Entry B (Non-ZTP): Probe management IPs on TCP/22, match against Ansible inventory, and check factory-clean status."""
    targets = expand_ip_targets(ip_spec)
    inv_hosts = list_inventory_hosts(DEFAULT_INVENTORY)
    by_ip = {h["mgmt_ip"]: h["inventory_alias"] for h in inv_hosts}

    discovered: list[dict[str, Any]] = []
    for ip in targets:
        ssh_open = False
        try:
            with socket.create_connection((ip, 22), timeout=1.5):
                ssh_open = True
        except OSError:
            ssh_open = False

        alias = by_ip.get(ip, "")
        row: dict[str, Any] = {
            "mgmt_ip": ip,
            "ssh_port_22": "OPEN" if ssh_open else "UNREACHABLE",
            "inventory_alias": alias,
            "onboarding_mode": "NON_ZTP_SCAN",
        }
        if ssh_open and alias:
            clean_rep = check_factory_clean(alias)
            row.update(
                {
                    "hostname": clean_rep["hostname"],
                    "nos_version": clean_rep["nos_version"],
                    "hwsku": clean_rep["hwsku"],
                    "is_factory_clean": clean_rep["is_factory_clean"],
                    "total_residual_entries": clean_rep["total_residual_entries"],
                    "residual_summary": [f"{x['table']}({x['count']})" for x in clean_rep["residual_breakdown"]],
                }
            )
        discovered.append(row)

    return {
        "scanned_at": datetime.now(timezone.utc).isoformat(),
        "target_count": len(targets),
        "reachable_count": sum(1 for r in discovered if r["ssh_port_22"] == "OPEN"),
        "devices": discovered,
    }
