"""Live-verified evex-nos 1.0.2 (NWS8420) project planner & dual-track ConfigDB + Ansible compiler."""

from __future__ import annotations

import csv
import hashlib
from io import StringIO
import ipaddress
import json
from typing import Any

from .hardware_ledger import (
    PortResolutionError,
    compute_subgroup_breakout_plan,
    load_128port_ledger,
    resolve_switch_port,
)

CLASSES = ("BE", "AF1", "AF2", "AF3", "AF4", "EF", "CS6", "CS7")
PROTECTED_MGMT_TABLES = {"MGMT_INTERFACE", "MGMT_PORT", "MGMT_VRF_CONFIG", "USERS", "AAA", "TACPLUS", "RADIUS"}


class ProjectValidationError(ValueError):
    """Raised when project topology, wiring, or protocol parameters fail validation."""


def canonical_sha256(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def build_quick_clos_project(spec: dict[str, Any]) -> dict[str, Any]:
    """One-click Clos topology & wiring generator that populates the interactive UI model."""
    project_name = str(spec.get("project_name") or "AIDC_RoCE_Delivery").strip()
    leaf_count = int(spec.get("leaf_count", 2))
    spine_count = int(spec.get("spine_count", 2))
    server_count = int(spec.get("server_count", 4))
    uplinks_per_pair = int(spec.get("uplinks_per_pair", 1))
    server_links_per_leaf = int(spec.get("server_links_per_leaf", 1))
    speed_gbps = int(spec.get("speed_gbps", 400))
    p2p_pool = ipaddress.IPv4Network(str(spec.get("interconnect_pool", "10.64.0.0/24")), strict=True)
    lo_pool = ipaddress.IPv4Network(str(spec.get("loopback_pool", "10.255.0.0/24")), strict=True)
    base_asn = int(spec.get("base_asn", 65001))
    default_vlan = int(spec.get("default_vlan", 100))
    use_lag_access = bool(spec.get("use_lag_access", False))
    enable_monitor_link = bool(spec.get("enable_monitor_link", False))

    ledger = load_128port_ledger()
    lo_hosts = [str(ip) for ip in lo_pool.hosts()]
    p2p_subnets = list(p2p_pool.subnets(new_prefix=31))

    devices: list[dict[str, Any]] = []
    port_cursors: dict[str, int] = {}

    for i in range(1, leaf_count + 1):
        dev_id = f"leaf_{i}"
        devices.append(
            {
                "device_id": dev_id,
                "role": "leaf",
                "hostname": f"aidc-leaf-{i:02d}",
                "asn": base_asn + i - 1,
                "loopback0": f"{lo_hosts[i - 1]}/32",
                "router_id": lo_hosts[i - 1],
                "mgmt_ip": str(spec.get("dev_mgmt_map", {}).get(dev_id, "")),
                "ansible_host": str(spec.get("dev_ansible_map", {}).get(dev_id, "")),
                "vrf": str(spec.get("vrf_name", "default") or "default"),
            }
        )
        port_cursors[dev_id] = 0

    for j in range(1, spine_count + 1):
        dev_id = f"spine_{j}"
        idx = leaf_count + j - 1
        devices.append(
            {
                "device_id": dev_id,
                "role": "spine",
                "hostname": f"aidc-spine-{j:02d}",
                "asn": base_asn + idx,
                "loopback0": f"{lo_hosts[idx]}/32",
                "router_id": lo_hosts[idx],
                "mgmt_ip": str(spec.get("dev_mgmt_map", {}).get(dev_id, "")),
                "ansible_host": str(spec.get("dev_ansible_map", {}).get(dev_id, "")),
                "vrf": str(spec.get("vrf_name", "default") or "default"),
            }
        )
        port_cursors[dev_id] = 0

    for s in range(1, server_count + 1):
        devices.append(
            {
                "device_id": f"server_{s}",
                "role": "server",
                "hostname": f"gpu-node-{s:02d}",
            }
        )

    start_port_idx = int(spec.get("start_dge_index", 1)) - 1
    for k in port_cursors:
        port_cursors[k] = max(0, start_port_idx * (2 if speed_gbps == 200 else 1))

    def _next_alias(dev: str) -> str:
        cur = port_cursors[dev]
        port_cursors[dev] = cur + 1
        if speed_gbps in (400, 100):
            return ledger[cur]["alias"]
        cage = ledger[cur // 2]
        return cage["children_200g"][cur % 2]

    links: list[dict[str, Any]] = []
    lnk_no = 1
    p2p_i = 0

    # 1. Leaf <-> Spine fabric links
    for lf in range(1, leaf_count + 1):
        for sp in range(1, spine_count + 1):
            for _ in range(uplinks_per_pair):
                sub = list(p2p_subnets[p2p_i])
                p2p_i += 1
                a_dev, z_dev = f"leaf_{lf}", f"spine_{sp}"
                links.append(
                    {
                        "link_id": f"LNK-{lnk_no:04d}",
                        "kind": "fabric_l3",
                        "speed_gbps": speed_gbps,
                        "a_device": a_dev,
                        "a_port": _next_alias(a_dev),
                        "a_ip": f"{sub[0]}/31",
                        "z_device": z_dev,
                        "z_port": _next_alias(z_dev),
                        "z_ip": f"{sub[1]}/31",
                        "vrf": str(spec.get("vrf_name", "default") or "default"),
                        "subinterface_vlan": int(spec.get("subinterface_vlan", 0) or 0),
                        "roce_enabled": True,
                        "monitor_group": 1 if enable_monitor_link else 0,
                    }
                )
                lnk_no += 1

    # 2. Server <-> Leaf access links
    pc_counter_by_leaf = {f"leaf_{i}": 1 for i in range(1, leaf_count + 1)}
    for s in range(1, server_count + 1):
        nic_no = 1
        for lf in range(1, leaf_count + 1):
            leaf_id = f"leaf_{lf}"
            pc_name = ""
            if use_lag_access:
                pc_idx = pc_counter_by_leaf[leaf_id]
                pc_counter_by_leaf[leaf_id] += 1
                pc_name = f"PortChannel{pc_idx}"
            for _ in range(server_links_per_leaf):
                links.append(
                    {
                        "link_id": f"LNK-{lnk_no:04d}",
                        "kind": "access_l2",
                        "speed_gbps": speed_gbps,
                        "a_device": f"server_{s}",
                        "a_port": f"NIC{nic_no}",
                        "a_ip": "",
                        "z_device": leaf_id,
                        "z_port": _next_alias(leaf_id),
                        "z_ip": "",
                        "vlan_id": default_vlan + (s - 1 if use_lag_access else 0),
                        "tagging_mode": "untagged",
                        "portchannel": pc_name,
                        "svi_ip": f"10.0.{20 + s - 1}.1/24" if use_lag_access else "",
                        "svi_vrf": str(spec.get("vrf_name", "default") or "default"),
                        "svi_proxy_arp": bool(use_lag_access),
                        "svi_arp_direct_route": bool(use_lag_access),
                        "storm_control_pps_zero": bool(use_lag_access),
                        "delay_up_s": 2 if use_lag_access else 0,
                        "roce_enabled": True,
                        "monitor_group": 1 if enable_monitor_link else 0,
                    }
                )
                nic_no += 1
                lnk_no += 1

    return {
        "project_name": project_name,
        "devices": devices,
        "links": links,
        "global_policy": default_roce_global_policy(spec.get("global_policy")),
    }


def default_roce_global_policy(overrides: dict[str, Any] | None = None) -> dict[str, Any]:
    """Default RoCEv2 & BGP policy calibrated to the live-verified 198.51.100.29 configuration."""
    pol = {
        "port_mtu": 9216,
        "bgp_keepalive_s": 1,
        "bgp_holdtime_s": 3,
        "bgp_max_paths": 255,
        "bgp_bfd_enabled": True,
        "bgp_bfd_tx_ms": 50,
        "bgp_bfd_rx_ms": 50,
        "bgp_bfd_multiplier": 3,
        "bgp_nhself": True,
        "bgp_solo_peer": True,
        "bgp_redistribute_connected_v4": True,
        "bgp_redistribute_connected_v6": True,
        "ecmp_enabled": True,
        "ecmp_hash_algorithm": "crc",
        "ecmp_hash_fields": "dest-ip,dest-port,ip-pro,src-ip,src-port,dest-queue-pair",
        "ecmp_hash_seed": "0x55555555",
        "ecmp_mode": "normal",
        "roce_profile_mode": "roce_hpc_full",  # roce_hpc_full | standard_l3
        "dscp_roce_data": 26,
        "dscp_roce_cnp": 48,
        "pfc_priority": 5,
        "cnp_queue": 6,
        "dwrr_weights": {"0": 1, "1": 2, "2": 3, "3": 15, "4": 30, "5": 90},
        "buffer_dynamic_th": 7,
        "buffer_min_th_bytes": 16384,
        "buffer_headroom_bytes": 11119104,
        "buffer_xon_offset_bytes": 2097152,
        "ecn_gmin_bytes": 1270000,
        "ecn_gmax_bytes": 10160000,
        "ecn_gdrop_pct": 20,
        "pfcwd_enabled": True,
        "pfcwd_action": "drop",
        "pfcwd_detection_ms": 500,
        "pfcwd_restoration_ms": 1000,
        "monitor_link_downlink_delay_s": 60,
    }
    if overrides:
        pol.update({k: v for k, v in overrides.items() if v is not None})
    return pol


def compile_project(project_doc: dict[str, Any]) -> dict[str, Any]:
    """Validate wiring & protocols, then emit live-verified ConfigDB patches + ordered Ansible tasks."""
    ledger = load_128port_ledger()
    project_name = str(project_doc.get("project_name") or "AIDC_Project").strip()
    pol = default_roce_global_policy(project_doc.get("global_policy"))

    devices_raw = project_doc.get("devices") or []
    links_raw = project_doc.get("links") or []
    if not devices_raw:
        raise ProjectValidationError("至少需要定义 1 台设备")

    devices: dict[str, dict[str, Any]] = {}
    switches: dict[str, dict[str, Any]] = {}
    seen_asns: set[int] = set()
    for d in devices_raw:
        dev_id = str(d.get("device_id") or "").strip()
        role = str(d.get("role") or "leaf").strip().lower()
        if not dev_id or dev_id in devices:
            raise ProjectValidationError(f"设备 ID 为空或重复: {dev_id!r}")
        if role not in ("leaf", "spine", "core", "server"):
            raise ProjectValidationError(f"设备 {dev_id} 角色不支持: {role}")
        devices[dev_id] = dict(d, device_id=dev_id, role=role)
        if role != "server":
            asn = int(d.get("asn") or 65001)
            if not (1 <= asn <= 4294967294) or asn in (23456, 65535):
                raise ProjectValidationError(f"交换机 {dev_id} ASN 非法或为保留号: {asn}")
            seen_asns.add(asn)
            switches[dev_id] = devices[dev_id]

    if not switches:
        raise ProjectValidationError("项目中至少需要 1 台 Leaf 或 Spine 交换机")

    # Resolve all switch ports and check for duplicate port usage
    used_switch_ports: dict[tuple[str, str], str] = {}
    resolved_by_switch: dict[str, list[dict[str, Any]]] = {sw: [] for sw in switches}
    normalized_links: list[dict[str, Any]] = []

    for idx, raw_lnk in enumerate(links_raw, start=1):
        lid = str(raw_lnk.get("link_id") or f"LNK-{idx:04d}").strip()
        kind = str(raw_lnk.get("kind") or "fabric_l3").strip()
        speed = int(raw_lnk.get("speed_gbps") or 400)
        a_dev = str(raw_lnk.get("a_device") or "").strip()
        z_dev = str(raw_lnk.get("z_device") or "").strip()
        if a_dev not in devices or z_dev not in devices:
            raise ProjectValidationError(f"链路 {lid} 引用了不存在的设备 ({a_dev} <-> {z_dev})")
        if a_dev == z_dev and raw_lnk.get("a_port") == raw_lnk.get("z_port"):
            raise ProjectValidationError(f"链路 {lid} 不能自环连接同一端口")

        n_lnk = dict(raw_lnk, link_id=lid, kind=kind, speed_gbps=speed)
        for side_prefix, dev_name in (("a", a_dev), ("z", z_dev)):
            raw_port = str(raw_lnk.get(f"{side_prefix}_port") or "").strip()
            if dev_name in switches:
                res = resolve_switch_port(raw_port, speed, ledger)
                key = (dev_name, res["sonic_port"])
                if key in used_switch_ports:
                    raise ProjectValidationError(
                        f"端口占用冲突：{dev_name} 的 {res['alias']} ({res['sonic_port']}) 同时被 {used_switch_ports[key]} 和 {lid} 使用"
                    )
                used_switch_ports[key] = lid
                resolved_by_switch[dev_name].append(res)
                n_lnk[f"{side_prefix}_resolved"] = res
                n_lnk[f"{side_prefix}_sonic_port"] = res["sonic_port"]
                n_lnk[f"{side_prefix}_alias"] = res["alias"]
            else:
                if not raw_port:
                    raise ProjectValidationError(f"链路 {lid} 服务器 {dev_name} 网卡槽位不能为空")
                n_lnk[f"{side_prefix}_sonic_port"] = raw_port
                n_lnk[f"{side_prefix}_alias"] = raw_port
        normalized_links.append(n_lnk)

    # Check NWS8420 Breakout Subgroup pairing across every switch
    breakout_plans: dict[str, list[dict[str, Any]]] = {}
    for sw_id, r_ports in resolved_by_switch.items():
        breakout_plans[sw_id] = compute_subgroup_breakout_plan(r_ports, ledger)

    # Build per-switch ConfigDB Patch JSON + Ordered CLI steps
    per_device_bundles: dict[str, dict[str, Any]] = {}
    mtu_str = str(int(pol["port_mtu"]))
    pfc_prio_str = str(int(pol["pfc_priority"]))
    cnp_q_str = str(int(pol["cnp_queue"]))

    for sw_id, sw in switches.items():
        cfg: dict[str, dict[str, Any]] = {}
        pre_cli: list[str] = []
        post_cli: list[str] = []

        # 1. Breakout plan (pre-CLI only for non-default 2x200G cages if needed)
        brk_table: dict[str, dict[str, str]] = {}
        for br in breakout_plans[sw_id]:
            brk_table[br["parent_interface"]] = {"brkout_mode": br["target_mode"]}
            if br["target_mode"] == "2x200G":
                pre_cli.append(f"sudo config interface breakout {br['parent_interface']} 2x200G -y")
        if brk_table:
            cfg["BREAKOUT_CFG"] = brk_table

        # 2. Loopback0 & VRF
        vrf_set: set[str] = set()
        sw_vrf = str(sw.get("vrf") or "default").strip()
        if sw_vrf != "default":
            vrf_set.add(sw_vrf)

        lo_cidr = str(sw.get("loopback0") or "").strip()
        if lo_cidr:
            lo_if = ipaddress.IPv4Interface(lo_cidr)
            lo_norm = f"{lo_if.ip}/32"
            cfg["LOOPBACK_INTERFACE"] = {
                "Loopback0": {"primary_addrV4": lo_norm},
                f"Loopback0|{lo_norm}": {},
            }
            router_id = str(sw.get("router_id") or lo_if.ip)
        else:
            router_id = str(sw.get("router_id") or "1.1.1.1")

        # 3. ECMP Hash (SWITCH|switch) — exact live-verified schema
        if pol.get("ecmp_enabled", True):
            mode_val = str(pol["ecmp_mode"]).strip()
            if "," not in mode_val:
                mode_val = f"{mode_val},0,0"
            cfg["SWITCH"] = {
                "switch": {
                    "ecmp_hash_algorithm": str(pol["ecmp_hash_algorithm"]),
                    "ecmp_hash_fields": str(pol["ecmp_hash_fields"]),
                    "ecmp_hash_seed": str(pol["ecmp_hash_seed"]),
                    "ecmp_mode": mode_val,
                }
            }

        port_table: dict[str, dict[str, str]] = {}
        interface_table: dict[str, dict[str, str]] = {}
        subif_table: dict[str, dict[str, str]] = {}
        vlan_table: dict[str, dict[str, str]] = {}
        vlan_member_table: dict[str, dict[str, str]] = {}
        vlan_if_table: dict[str, dict[str, str]] = {}
        pc_table: dict[str, dict[str, str]] = {}
        pc_member_table: dict[str, dict[str, str]] = {}
        storm_table: dict[str, dict[str, str]] = {}
        ml_groups: dict[str, dict[str, str]] = {}
        ml_members: dict[str, dict[str, str]] = {}

        bgp_globals: dict[str, dict[str, str]] = {}
        bgp_globals_af: dict[str, dict[str, str]] = {}
        bgp_neighbors: dict[str, dict[str, str]] = {}
        bgp_neighbor_af: dict[str, dict[str, str]] = {}
        route_redist: dict[str, dict[str, str]] = {}

        roce_ports: list[str] = []

        # Seed allocated PORT rows
        for rp in resolved_by_switch[sw_id]:
            p_name = rp["sonic_port"]
            port_table[p_name] = {
                "admin_status": "up",
                "alias": rp["alias"],
                "autoneg": "off",
                "fec": "rs",
                "index": rp["index"],
                "lanes": rp["lanes"],
                "mtu": mtu_str,
                "speed": rp["speed_mbps"],
                "subport": rp["subport"],
            }

        # Process links touching this switch
        for lnk in normalized_links:
            touches_sides = []
            if lnk["a_device"] == sw_id:
                touches_sides.append(("a", "z"))
            if lnk["z_device"] == sw_id:
                touches_sides.append(("z", "a"))

            for my_s, peer_s in touches_sides:
                my_port = lnk[f"{my_s}_sonic_port"]
                peer_dev = lnk[f"{peer_s}_device"]
                peer_port = lnk[f"{peer_s}_alias"]
                port_table[my_port]["description"] = f"{lnk['link_id']}:{peer_dev}:{peer_port}"

                delay_s = int(lnk.get("delay_up_s") or 0)
                if delay_s > 0:
                    port_table[my_port]["delay_up"] = str(delay_s)

                if lnk.get("roce_enabled", True) and pol["roce_profile_mode"] == "roce_hpc_full":
                    roce_ports.append(my_port)

                ml_gid = int(lnk.get("monitor_group") or 0)
                if ml_gid > 0:
                    if not (1 <= ml_gid <= 64):
                        raise ProjectValidationError(f"Monitor-Link Group ID {ml_gid} 超出真机合法范围 1..64")
                    gkey = f"Group{ml_gid}"
                    ml_groups[gkey] = {
                        "group_id": str(ml_gid),
                        "up_delay": str(int(pol["monitor_link_downlink_delay_s"])),
                    }
                    ml_role = "uplink" if lnk["kind"] == "fabric_l3" else "downlink"
                    ml_members[f"{gkey}|{my_port}"] = {"role": ml_role}

                if lnk["kind"] == "fabric_l3":
                    my_ip_raw = str(lnk.get(f"{my_s}_ip") or "").strip()
                    peer_ip_raw = str(lnk.get(f"{peer_s}_ip") or "").strip()
                    if not my_ip_raw:
                        raise ProjectValidationError(f"三层链路 {lnk['link_id']} 缺少 {sw_id} 端 IP 地址")
                    my_if = ipaddress.IPv4Interface(my_ip_raw)
                    lnk_vrf = str(lnk.get("vrf") or sw_vrf or "default").strip()
                    if lnk_vrf != "default":
                        vrf_set.add(lnk_vrf)

                    sub_vid = int(lnk.get("subinterface_vlan") or 0)
                    if sub_vid > 0:
                        if not (1 <= sub_vid <= 4094):
                            raise ProjectValidationError(f"子接口 VLAN {sub_vid} 越界")
                        sub_name = f"{my_port}.{sub_vid}"
                        sub_attr = {
                            "admin_status": "up",
                            "arp_aging_time": "0",
                            "nd_aging_time": "0",
                            "primary_addrV4": str(my_if),
                            "vlan": str(sub_vid),
                        }
                        if lnk_vrf != "default":
                            sub_attr["vrf_name"] = lnk_vrf
                        subif_table[sub_name] = sub_attr
                        subif_table[f"{sub_name}|{my_if}"] = {}
                    else:
                        if_attr: dict[str, str] = {
                            "mtu": mtu_str,
                            "primary_addrV4": str(my_if),
                        }
                        if lnk_vrf != "default":
                            if_attr["vrf_name"] = lnk_vrf
                        interface_table[my_port] = if_attr
                        interface_table[f"{my_port}|{my_if}"] = {}

                    # Populate eBGP instance & neighbor if peer has IP + ASN
                    peer_asn = int(lnk.get("peer_asn") or devices.get(peer_dev, {}).get("asn") or 0)
                    if peer_ip_raw and peer_asn > 0:
                        peer_if = ipaddress.IPv4Interface(peer_ip_raw)
                        bgp_globals.setdefault(
                            lnk_vrf,
                            {
                                "ebgp_requires_policy": "false",
                                "holdtime": str(int(pol["bgp_holdtime_s"])),
                                "keepalive": str(int(pol["bgp_keepalive_s"])),
                                "local_asn": str(int(sw["asn"])),
                                "router_id": router_id,
                            },
                        )
                        bgp_globals_af[f"{lnk_vrf}|ipv4-unicast"] = {
                            "max_ebgp_paths": str(int(pol["bgp_max_paths"])),
                            "max_ibgp_paths": str(int(pol["bgp_max_paths"])),
                        }
                        if pol.get("bgp_redistribute_connected_v4", True):
                            route_redist[f"{lnk_vrf}|connected|bgp|ipv4"] = {}
                        if pol.get("bgp_redistribute_connected_v6", True):
                            route_redist[f"{lnk_vrf}|connected|bgp|ipv6"] = {}

                        n_key = f"{lnk_vrf}|{peer_if.ip}"
                        nbr_obj: dict[str, str] = {
                            "asn": str(peer_asn),
                            "local_addr": str(my_if.ip),
                            "name": f"{peer_dev}_{peer_port}",
                            "peer_type": "external",
                        }
                        if pol.get("bgp_solo_peer", True):
                            nbr_obj["solo_peer"] = "true"
                        if pol.get("bgp_bfd_enabled", True):
                            nbr_obj.update(
                                {
                                    "bfd": "true",
                                    "detect-multiplier": str(int(pol["bgp_bfd_multiplier"])),
                                    "min-rx-interval": str(int(pol["bgp_bfd_rx_ms"])),
                                    "min-tx-interval": str(int(pol["bgp_bfd_tx_ms"])),
                                }
                            )
                        bgp_neighbors[n_key] = nbr_obj
                        af_obj = {"admin_status": "true"}
                        if pol.get("bgp_nhself", True):
                            af_obj["nhself"] = "true"
                        bgp_neighbor_af[f"{n_key}|ipv4-unicast"] = af_obj

                elif lnk["kind"] == "access_l2":
                    vid = int(lnk.get("vlan_id") or 100)
                    if not (1 <= vid <= 4094):
                        raise ProjectValidationError(f"链路 {lnk['link_id']} VLAN {vid} 越界 (1..4094)")
                    v_key = f"Vlan{vid}"
                    vlan_table.setdefault(v_key, {"vlanid": str(vid), "dhcp_snooping": "disable"})

                    tag_mode = str(lnk.get("tagging_mode") or "untagged").strip()
                    pc_name = str(lnk.get("portchannel") or "").strip()

                    if lnk.get("storm_control_pps_zero"):
                        for st_type in ("broadcast", "multicast", "unknown-unicast"):
                            storm_table[f"{my_port}|{st_type}"] = {"kbps": "0", "meter_type": "pps"}

                    if pc_name:
                        port_table[my_port]["link_mode"] = "access"
                        port_table[my_port]["pvid"] = "1"
                        pc_obj: dict[str, str] = {
                            "active": "true",
                            "admin_status": "up",
                            "fallback": "false",
                            "fast_rate": "false",
                            "link_mode": "trunk",
                            "min_links": "1",
                            "mode": "lacp",
                            "mtu": mtu_str,
                            "pvid": str(vid),
                            "system_priority": "65535",
                        }
                        if lnk.get("portchannel_mac"):
                            pc_obj["mac_address"] = str(lnk["portchannel_mac"]).strip()
                        pc_table[pc_name] = pc_obj
                        pc_member_table[f"{pc_name}|{my_port}"] = {"lacp_prio": "255"}
                        vlan_member_table[f"{v_key}|{pc_name}"] = {"tagging_mode": tag_mode}
                    else:
                        port_table[my_port]["link_mode"] = "trunk" if tag_mode == "tagged" else "access"
                        port_table[my_port]["pvid"] = str(vid)
                        vlan_member_table[f"{v_key}|{my_port}"] = {"tagging_mode": tag_mode}

                    svi_ip_raw = str(lnk.get("svi_ip") or "").strip()
                    if svi_ip_raw:
                        svi_if = ipaddress.IPv4Interface(svi_ip_raw)
                        svi_vrf = str(lnk.get("svi_vrf") or sw_vrf or "default").strip()
                        if svi_vrf != "default":
                            vrf_set.add(svi_vrf)
                        svi_attr: dict[str, str] = {
                            "arp_aging_time": "0",
                            "nd_aging_time": "0",
                            "primary_addrV4": str(svi_if),
                        }
                        if svi_vrf != "default":
                            svi_attr["vrf_name"] = svi_vrf
                        if lnk.get("svi_mac"):
                            svi_attr["mac_addr"] = str(lnk["svi_mac"]).strip()
                        if lnk.get("svi_proxy_arp"):
                            svi_attr["proxy_arp"] = "enabled"
                            post_cli.append(f"sudo config vlan proxy_arp {vid} enabled")
                        if lnk.get("svi_arp_direct_route"):
                            svi_attr["arp_direct_route"] = "enabled"
                            post_cli.append(f"sudo config interface arp direct-route {v_key} enabled")
                        vlan_if_table[v_key] = svi_attr
                        vlan_if_table[f"{v_key}|{svi_if}"] = {}

        # 4. RoCEv2 Lossless HPC tables (100% matching live-verified 198.51.100.29 ConfigDB)
        if roce_ports:
            pre_cli.insert(0, "sudo config pfcwd stop")
            dscp_entries = {str(i): CLASSES[i // 8] for i in range(64)}
            dscp_entries[str(int(pol["dscp_roce_data"]))] = "EF"
            dscp_entries[str(int(pol["dscp_roce_cnp"]))] = "CS6"

            tcq_entries = {tc: str(i) for i, tc in enumerate(CLASSES)}
            tcq_entries["EF"] = pfc_prio_str
            tcq_entries["CS6"] = cnp_q_str

            cfg["DSCP_TO_TC_MAP"] = {"aidc_roce_dscp": dscp_entries}
            cfg["TC_TO_QUEUE_MAP"] = {"aidc_roce_tcq": tcq_entries}

            sched_table: dict[str, dict[str, str]] = {}
            for q_idx, w_val in (pol.get("dwrr_weights") or {}).items():
                sched_table[f"aidc_sch_q{q_idx}"] = {"type": "DWRR", "weight": str(int(w_val))}
            sched_table[f"aidc_sch_q{cnp_q_str}"] = {"type": "STRICT"}
            sched_table["aidc_sch_q7"] = {"type": "STRICT"}
            cfg["SCHEDULER"] = sched_table

            cfg["BUFFER_PROFILE"] = {
                "aidc_buf_hpc": {
                    "dynamic_th": str(int(pol["buffer_dynamic_th"])),
                    "min_size": str(int(pol["buffer_min_th_bytes"])),
                    "size": str(int(pol["buffer_headroom_bytes"])),
                    "xon_offset": str(int(pol["buffer_xon_offset_bytes"])),
                }
            }
            cfg["WRED_PROFILE"] = {
                "aidc_ecn_hpc": {
                    "ecn": "ecn_all",
                    "wred_enable": "true",
                    "green_min_threshold": str(int(pol["ecn_gmin_bytes"])),
                    "green_max_threshold": str(int(pol["ecn_gmax_bytes"])),
                    "green_drop_probability": str(int(pol["ecn_gdrop_pct"])),
                    "yellow_min_threshold": "0",
                    "yellow_max_threshold": "0",
                    "yellow_drop_probability": "100",
                    "red_min_threshold": "0",
                    "red_max_threshold": "0",
                    "red_drop_probability": "100",
                    "weight": "0",
                }
            }

            pq_map: dict[str, dict[str, str]] = {}
            buf_pg: dict[str, dict[str, str]] = {}
            q_table: dict[str, dict[str, str]] = {}
            pfcwd_table: dict[str, dict[str, str]] = {}

            for rp_name in sorted(set(roce_ports)):
                pq_row = {
                    "default_tc": "BE",
                    "dot1p_to_tc_map": "default",
                    "dscp_to_tc_map": "aidc_roce_dscp",
                    "tc_to_queue_map": "aidc_roce_tcq",
                    "tc_and_color_to_dot1p_map": "default",
                    "tc_and_color_to_dscp_map": "default",
                    "trust_mode": "trust_dscp",
                    "pfc_enable": pfc_prio_str,
                }
                if pol.get("pfcwd_enabled", True):
                    pq_row["pfcwd_sw_enable"] = pfc_prio_str
                    pfcwd_table[rp_name] = {
                        "action": str(pol["pfcwd_action"]),
                        "detection_time": str(int(pol["pfcwd_detection_ms"])),
                        "restoration_time": str(int(pol["pfcwd_restoration_ms"])),
                    }
                    post_cli.append(
                        f"sudo config pfcwd start {rp_name} {int(pol['pfcwd_detection_ms'])} "
                        f"-a {pol['pfcwd_action']} -r {int(pol['pfcwd_restoration_ms'])}"
                    )
                pq_map[rp_name] = pq_row
                # BUFFER_PG goes directly into ConfigDB JSON to avoid the CLI RC=2 bug!
                buf_pg[f"{rp_name}|{pfc_prio_str}"] = {"profile": "aidc_buf_hpc"}
                q_table[f"{rp_name}|0"] = {"scheduler": "aidc_sch_q0"}
                q_table[f"{rp_name}|{pfc_prio_str}"] = {
                    "scheduler": f"aidc_sch_q{pfc_prio_str}",
                    "wred_profile": "aidc_ecn_hpc",
                }
                q_table[f"{rp_name}|{cnp_q_str}"] = {"scheduler": f"aidc_sch_q{cnp_q_str}"}

            cfg["PORT_QOS_MAP"] = pq_map
            cfg["BUFFER_PG"] = buf_pg
            cfg["QUEUE"] = q_table
            if pfcwd_table:
                cfg["PFC_WD"] = pfcwd_table

        if vrf_set:
            cfg["VRF"] = {v: {"v4": "true", "v6": "true"} for v in sorted(vrf_set)}
        if port_table:
            cfg["PORT"] = port_table
        if vlan_table:
            cfg["VLAN"] = vlan_table
        if pc_table:
            cfg["PORTCHANNEL"] = pc_table
        if pc_member_table:
            cfg["PORTCHANNEL_MEMBER"] = pc_member_table
        if vlan_member_table:
            cfg["VLAN_MEMBER"] = vlan_member_table
        if interface_table:
            cfg["INTERFACE"] = interface_table
        if subif_table:
            cfg["VLAN_SUB_INTERFACE"] = subif_table
        if vlan_if_table:
            cfg["VLAN_INTERFACE"] = vlan_if_table
        if storm_table:
            cfg["PORT_STORM_CONTROL"] = storm_table
        if ml_groups:
            cfg["MONITOR_LINK"] = ml_groups
            cfg["MONITOR_LINK_MEMBER"] = ml_members
        if bgp_globals:
            cfg["BGP_GLOBALS"] = bgp_globals
            cfg["BGP_GLOBALS_AF"] = bgp_globals_af
        if bgp_neighbors:
            cfg["BGP_NEIGHBOR"] = bgp_neighbors
            cfg["BGP_NEIGHBOR_AF"] = bgp_neighbor_af
        if route_redist:
            cfg["ROUTE_REDISTRIBUTE"] = route_redist

        # Enforce hard serialization & management safety gate
        _assert_live_sonic_safety_gates(sw_id, cfg)

        per_device_bundles[sw_id] = {
            "device": sw,
            "breakout_plan": breakout_plans[sw_id],
            "config_db_patch": cfg,
            "pre_cli": pre_cli,
            "post_cli": list(dict.fromkeys(post_cli)),
            "patch_sha256": canonical_sha256(cfg),
        }

    return {
        "project_name": project_name,
        "global_policy": pol,
        "devices": devices,
        "links": normalized_links,
        "per_device": per_device_bundles,
        "cabling_csv": _render_cabling_csv(normalized_links),
        "ansible_playbook_yaml": _render_ansible_playbook(project_name, per_device_bundles),
        "project_sha256": canonical_sha256(per_device_bundles),
    }


def _assert_live_sonic_safety_gates(sw_id: str, cfg: dict[str, Any]) -> None:
    """Enforce S1-S9 serialization rules & management isolation verified on 198.51.100.29."""
    forbidden_hit = set(cfg.keys()) & PROTECTED_MGMT_TABLES
    if forbidden_hit:
        raise ProjectValidationError(f"{sw_id} 触发带外管理面安全红线，禁止生成受保护表: {forbidden_hit}")
    for phantom in ("TC_TO_PG_MAP", "PFC_PRIORITY_TO_PRIORITY_GROUP_MAP", "MAP_PFC_PRIORITY_TO_QUEUE", "BUFFER_POOL"):
        if phantom in cfg:
            raise ProjectValidationError(f"{sw_id} 禁止在 traditional buffer 模型下生成未验证空表: {phantom}")

    for tbl, rows in cfg.items():
        if not isinstance(rows, dict):
            raise ProjectValidationError(f"{sw_id}/{tbl} 必须是字典")
        for row_key, fields in rows.items():
            if not isinstance(fields, dict):
                raise ProjectValidationError(f"{sw_id}/{tbl}|{row_key} 值必须是对象")
            for fk, fv in fields.items():
                if not isinstance(fv, str):
                    raise ProjectValidationError(
                        f"{sw_id}/{tbl}|{row_key}.{fk} 违反 S1 字符串序列化规则: 收到 {type(fv).__name__} ({fv!r})"
                    )


def _render_cabling_csv(links: list[dict[str, Any]]) -> str:
    sio = StringIO()
    w = csv.writer(sio)
    w.writerow(
        [
            "Link_ID",
            "Type",
            "Speed_Gbps",
            "A_Device",
            "A_Panel_Alias",
            "A_SONiC_Port",
            "A_IP",
            "Z_Device",
            "Z_Panel_Alias",
            "Z_SONiC_Port",
            "Z_IP",
            "VLAN_or_VRF",
            "PortChannel",
            "RoCE_Lossless",
        ]
    )
    for l in links:
        extra = l.get("vrf", "default") if l["kind"] == "fabric_l3" else f"VLAN {l.get('vlan_id', '')}"
        w.writerow(
            [
                l["link_id"],
                l["kind"],
                l["speed_gbps"],
                l["a_device"],
                l["a_alias"],
                l["a_sonic_port"],
                l.get("a_ip", ""),
                l["z_device"],
                l["z_alias"],
                l["z_sonic_port"],
                l.get("z_ip", ""),
                extra,
                l.get("portchannel", ""),
                "YES" if l.get("roce_enabled", True) else "NO",
            ]
        )
    return sio.getvalue()


def _render_ansible_playbook(project_name: str, per_device: dict[str, Any]) -> str:
    lines = [
        "---",
        f"# Auto-generated Live-Verified SONiC Delivery Playbook — Project: {project_name}",
        "# Safety: Out-of-band management (eth0 / MGMT_INTERFACE) is strictly untouched.",
        "- name: \"AIDC SONiC Staged Configuration Push (Pre-CLI -> ConfigDB Merge -> Post-CLI)\"",
        "  hosts: sonic_targets",
        "  gather_facts: false",
        "  tasks:",
        "    - name: \"1. Verify eth0 out-of-band management link is UP before touching業務\"",
        "      ansible.builtin.command: ip -4 addr show eth0",
        "      register: mgmt_pre",
        "      changed_when: false",
        "",
        "    - name: \"2. Create pre-deployment ConfigDB checkpoint & full JSON backup\"",
        "      ansible.builtin.shell: |",
        "        sudo config checkpoint AIDC_PRE_PUSH && sonic-cfggen -d --print-data > /tmp/aidc_pre_push_backup.json",
        "",
        "    - name: \"3. Upload device-specific ConfigDB incremental patch JSON\"",
        "      ansible.builtin.copy:",
        "        src: \"./patches/{{ inventory_hostname }}_config_db.patch.json\"",
        "        dest: \"/tmp/aidc_config_db.patch.json\"",
        "        mode: '0644'",
        "",
        "    - name: \"4. Run pre-merge CLI actions (stop PFCWD / approved Breakout)\"",
        "      ansible.builtin.command: \"{{ item }}\"",
        "      loop: \"{{ pre_cli_commands | default([]) }}\"",
        "",
        "    - name: \"5. Atomic incremental merge into Redis CONFIG_DB via sonic-cfggen\"",
        "      ansible.builtin.command: sudo sonic-cfggen -j /tmp/aidc_config_db.patch.json --write-to-db",
        "",
        "    - name: \"6. Run post-merge CLI actions (VLAN proxy_arp / start PFCWD)\"",
        "      ansible.builtin.command: \"{{ item }}\"",
        "      loop: \"{{ post_cli_commands | default([]) }}\"",
        "",
        "    - name: \"7. Re-verify eth0 out-of-band management IP remains intact\"",
        "      ansible.builtin.command: ip -4 addr show eth0",
        "      changed_when: false",
    ]
    return "\n".join(lines) + "\n"
