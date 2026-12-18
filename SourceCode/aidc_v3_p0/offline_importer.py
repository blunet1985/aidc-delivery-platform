"""V3.0 P0-A Offline Bundle & Engineering Intent Read-Only Importer & Auditor (contract_version: 3.0-p0.1).

Strictly offline and read-only:
  - Consumes sample/bundle.json and declared artifacts without modifying input files.
  - Never calls any default topology planner or re-assigns ports.
  - Never connects to switches, Ansible, ZTP, or NetBox.
  - Never guesses live physical bindings or live breakout modes when unverified.
  - Derives all topology, workbook, L2/L3/BGP, and QoS expectations from general contract rules.
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import tempfile
from typing import Any
import uuid
import xml.etree.ElementTree as ET
import zipfile

EXPECTED_SHEET_HEADERS: dict[str, list[str]] = {
    "设备": ["设备 ID", "角色", "ASN", "QoS 策略", "服务器接入口", "交换机互联口"],
    "物理接线": ["链路 ID", "A 端设备 · 端口", "Z 端设备 · 端口", "速率"],
    "IP与BGP": ["链路 ID", "A 端设备", "A 端口", "Z 端设备", "Z 端口", "A 地址 /31", "Z 地址 /31", "邻居状态"],
    "接入VLAN": ["服务器 ID", "接入链路数", "VLAN ID"],
    "QoS": ["策略名", "PFC 优先级", "分类映射"],
    "ECN-WRED": [
        "策略 / 绑定",
        "策略对象名",
        "ECN 模式",
        "WRED 开启",
        "权重",
        "绿下限 (B)",
        "绿上限 (B)",
        "绿丢弃概率 (%)",
        "黄下限 (B)",
        "黄上限 (B)",
        "黄丢弃概率 (%)",
        "红下限 (B)",
        "红上限 (B)",
        "红丢弃概率 (%)",
    ],
    "Scheduler": ["策略 / 绑定", "调度器名", "调度类型", "权重"],
    "Buffer-PG": ["策略 / 绑定", "缓存配置名", "动态阈值", "最小保障 (B)", "Headroom (B)", "XON 偏移 (B)"],
    "PFC-WD": ["策略 / 绑定", "动作", "检测 (ms)", "恢复 (ms)"],
}

EXPECTED_BUSINESS_SHEETS = tuple(EXPECTED_SHEET_HEADERS.keys())

ALWAYS_PROTECTED_TABLES = {
    "MGMT_INTERFACE",
    "MGMT_PORT",
    "MGMT_VRF_CONFIG",
    "USERS",
    "USER_TABLE",
    "PASSW_HARDENING",
    "AAA",
    "TACPLUS",
    "RADIUS",
}

MANAGED_CANDIDATE_TABLES = {
    "PORT",
    "VLAN",
    "VLAN_MEMBER",
    "INTERFACE",
    "BGP_GLOBALS",
    "BGP_GLOBALS_AF",
    "BGP_NEIGHBOR",
    "BGP_NEIGHBOR_AF",
    "PORT_QOS_MAP",
    "DSCP_TO_TC_MAP",
    "TC_TO_QUEUE_MAP",
    "WRED_PROFILE",
    "QUEUE",
    "SCHEDULER",
    "BUFFER_PROFILE",
    "BUFFER_PG",
    "PFC_WD",
}

ALLOWED_CANDIDATE_TABLES = MANAGED_CANDIDATE_TABLES | ALWAYS_PROTECTED_TABLES | {"DEVICE_METADATA"}

STANDARD_DSCP_TO_TC_AIDCDSCP8: dict[str, str] = {
    str(dscp): ("BE", "AF1", "AF2", "AF3", "AF4", "EF", "CS6", "CS7")[dscp // 8]
    for dscp in range(64)
}
STANDARD_TC_TO_QUEUE_AIDCTCQ8: dict[str, str] = {
    "BE": "0",
    "AF1": "1",
    "AF2": "2",
    "AF3": "3",
    "AF4": "4",
    "EF": "5",
    "CS6": "6",
    "CS7": "7",
}


class P0ImportError(Exception):
    """Raised when an offline V3.0 bundle or engineering artifact fails structural/semantic validation."""

    def __init__(
        self,
        message: str,
        *,
        file_ref: str = "",
        object_path: str = "",
        code: str = "INVALID_INPUT",
        reference_mode_diffs: list[dict[str, Any]] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.file_ref = _to_posix_rel(file_ref)
        self.object_path = object_path
        self.code = code
        self.reference_mode_diffs = list(reference_mode_diffs or [])


def _to_posix_rel(path_val: str | Path) -> str:
    raw = str(path_val or "").replace("\\", "/").strip()
    if not raw:
        return ""
    return raw


def _new_run_id() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return f"p0a-{ts}-{uuid.uuid4().hex[:12]}"


def _atomic_write_json(out_path: Path, payload: dict[str, Any]) -> None:
    out_path.parent.mkdir(parents=True, exist_ok=True)
    data_bytes = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".import_report_", suffix=".tmp", dir=str(out_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data_bytes)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, out_path)
    except Exception:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _guard_output_not_in_sample(sdir: Path, out_p: Path | None) -> None:
    if out_p is None:
        return
    if sdir.exists():
        try:
            out_p.resolve().relative_to(sdir.resolve())
            raise P0ImportError(
                f"禁止将报告输出写回输入样例目录内部: {out_p.name}",
                file_ref="bundle.json",
                code="OUTPUT_INSIDE_INPUT_DIR",
            )
        except ValueError:
            return


def canonical_json_bytes(obj: Any) -> bytes:
    """V1.3 / V3.0 semantic digest rule: UTF-8, sorted keys, keep non-ASCII, compact separators."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")


def canonical_sha256(obj: Any) -> str:
    return hashlib.sha256(canonical_json_bytes(obj)).hexdigest()


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _expect_dict(val: Any, file_ref: str, object_path: str, code: str = "INVALID_OBJECT_TYPE") -> dict[str, Any]:
    if not isinstance(val, dict):
        raise P0ImportError(
            f"对象类型错误 [{object_path}]: 期望 dict/object，实际为 {type(val).__name__}",
            file_ref=file_ref,
            object_path=object_path,
            code=code,
        )
    return val


def _expect_list(val: Any, file_ref: str, object_path: str, code: str = "INVALID_OBJECT_TYPE") -> list[Any]:
    if not isinstance(val, list):
        raise P0ImportError(
            f"数组类型错误 [{object_path}]: 期望 list/array，实际为 {type(val).__name__}",
            file_ref=file_ref,
            object_path=object_path,
            code=code,
        )
    return val


def _expect_int(val: Any, file_ref: str, object_path: str, code: str = "INVALID_INTEGER_VALUE") -> int:
    if isinstance(val, bool):
        raise P0ImportError(f"整数类型错误 [{object_path}]: 收到布尔值 {val!r}", file_ref=file_ref, object_path=object_path, code=code)
    if isinstance(val, int):
        return val
    if isinstance(val, str) and re.fullmatch(r"-?\d+", val.strip()):
        return int(val.strip())
    raise P0ImportError(
        f"无法解析整数 [{object_path}]: {val!r}",
        file_ref=file_ref,
        object_path=object_path,
        code=code,
    )


def _parse_ipv4_interface(raw_val: Any, file_ref: str, object_path: str) -> ipaddress.IPv4Interface:
    if not isinstance(raw_val, str) or "/" not in raw_val.strip():
        raise P0ImportError(
            f"非法 IPv4 接口地址格式 [{object_path}]: {raw_val!r}",
            file_ref=file_ref,
            object_path=object_path,
            code="INVALID_IP_ADDRESS",
        )
    try:
        return ipaddress.IPv4Interface(raw_val.strip())
    except (ipaddress.AddressValueError, ipaddress.NetmaskValueError, ValueError) as exc:
        raise P0ImportError(
            f"非法 IPv4 地址或掩码 [{object_path}]: {raw_val!r} ({exc})",
            file_ref=file_ref,
            object_path=object_path,
            code="INVALID_IP_ADDRESS",
        ) from exc


def _parse_ipv4_network(raw_val: Any, file_ref: str, object_path: str) -> ipaddress.IPv4Network:
    if not isinstance(raw_val, str) or not raw_val.strip():
        raise P0ImportError(
            f"非法 IPv4 网段格式 [{object_path}]: {raw_val!r}",
            file_ref=file_ref,
            object_path=object_path,
            code="INVALID_IP_NETWORK",
        )
    try:
        return ipaddress.IPv4Network(raw_val.strip(), strict=False)
    except (ipaddress.AddressValueError, ipaddress.NetmaskValueError, ValueError) as exc:
        raise P0ImportError(
            f"非法 IPv4 网段 [{object_path}]: {raw_val!r} ({exc})",
            file_ref=file_ref,
            object_path=object_path,
            code="INVALID_IP_NETWORK",
        ) from exc


def _load_strict_json(path: Path, rel_label: str) -> Any:
    if not path.is_file():
        raise P0ImportError(f"缺失必要文件: {rel_label}", file_ref=rel_label, code="MISSING_FILE")

    def _no_dup_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise P0ImportError(f"JSON 存在重复键 {k!r}", file_ref=rel_label, code="DUPLICATE_JSON_KEY")
            out[k] = v
        return out

    def _no_nan_const(val: str) -> Any:
        raise P0ImportError(f"JSON 存在非法数值常量 {val!r}", file_ref=rel_label, code="INVALID_JSON_NUMBER")

    try:
        raw = path.read_text(encoding="utf-8")
        return json.loads(raw, object_pairs_hook=_no_dup_pairs, parse_constant=_no_nan_const)
    except P0ImportError:
        raise
    except Exception as exc:
        raise P0ImportError(f"JSON 解析失败 [{rel_label}]: {exc}", file_ref=rel_label, code="MALFORMED_JSON") from exc


def validate_json_schema(data: Any, schema: dict[str, Any], path_str: str = "$") -> list[str]:
    """Complete validator for all JSON Schema Draft 2020-12 keywords used in engineering_intent.schema.json."""
    errors: list[str] = []

    if "oneOf" in schema:
        sub_schemas = schema["oneOf"]
        matched = 0
        sub_err_samples: list[str] = []
        for idx, sub in enumerate(sub_schemas):
            sub_errs = validate_json_schema(data, sub, path_str)
            if not sub_errs:
                matched += 1
            else:
                sub_err_samples.append(f"分支{idx}: {sub_errs[0]}")
        if matched != 1:
            errors.append(f"{path_str}: oneOf 匹配分支数为 {matched} (期望恰好 1; {'; '.join(sub_err_samples[:3])})")
            return errors

    if "const" in schema and data != schema["const"]:
        errors.append(f"{path_str}: 值 {data!r} 不等于常量 {schema['const']!r}")
        return errors

    if "enum" in schema:
        enum_ok = any(data == ev and type(data) is type(ev) for ev in schema["enum"])
        if not enum_ok:
            errors.append(f"{path_str}: 值 {data!r} 不在允许枚举 {schema['enum']!r} 内")
            return errors

    stype = schema.get("type")
    if stype is not None:
        allowed_types = [stype] if isinstance(stype, str) else list(stype)

        def _matches_type(val: Any, tname: str) -> bool:
            if tname == "object":
                return isinstance(val, dict)
            if tname == "array":
                return isinstance(val, list)
            if tname == "string":
                return isinstance(val, str)
            if tname == "integer":
                return isinstance(val, int) and not isinstance(val, bool)
            if tname == "number":
                return isinstance(val, (int, float)) and not isinstance(val, bool)
            if tname == "boolean":
                return isinstance(val, bool)
            if tname == "null":
                return val is None
            return True

        if not any(_matches_type(data, t) for t in allowed_types):
            return [f"{path_str}: 类型不匹配，期望 {stype!r}，实际为 {type(data).__name__}"]

    if isinstance(data, dict):
        if "minProperties" in schema and len(data) < schema["minProperties"]:
            errors.append(f"{path_str}: 属性数量 {len(data)} 小于 minProperties={schema['minProperties']}")
        for req in schema.get("required") or []:
            if req not in data:
                errors.append(f"{path_str}: 缺少必填字段 {req!r}")
        prop_names_schema = schema.get("propertyNames")
        if isinstance(prop_names_schema, dict):
            for k in data.keys():
                errors.extend(validate_json_schema(k, prop_names_schema, f"{path_str}.<key:{k}>"))
        props = schema.get("properties") or {}
        add_props = schema.get("additionalProperties", True)
        for k, v in data.items():
            if k in props:
                errors.extend(validate_json_schema(v, props[k], f"{path_str}.{k}"))
            elif add_props is False:
                errors.append(f"{path_str}: 存在未声明附加字段 {k!r}")
            elif isinstance(add_props, dict):
                errors.extend(validate_json_schema(v, add_props, f"{path_str}.{k}"))

    elif isinstance(data, list):
        if "minItems" in schema and len(data) < schema["minItems"]:
            errors.append(f"{path_str}: 数组长度 {len(data)} 小于 minItems={schema['minItems']}")
        if schema.get("uniqueItems") is True:
            seen_canonical: set[bytes] = set()
            for idx, item in enumerate(data):
                cb = canonical_json_bytes(item)
                if cb in seen_canonical:
                    errors.append(f"{path_str}[{idx}]: 数组元素重复，违反 uniqueItems")
                seen_canonical.add(cb)
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for idx, item in enumerate(data):
                errors.extend(validate_json_schema(item, item_schema, f"{path_str}[{idx}]"))

    elif isinstance(data, str):
        if "minLength" in schema and len(data) < schema["minLength"]:
            errors.append(f"{path_str}: 字符串长度 {len(data)} 小于 minLength={schema['minLength']}")
        if "pattern" in schema and not re.search(schema["pattern"], data):
            errors.append(f"{path_str}: 字符串 {data!r} 不匹配正则 {schema['pattern']!r}")

    elif isinstance(data, (int, float)) and not isinstance(data, bool):
        if "minimum" in schema and data < schema["minimum"]:
            errors.append(f"{path_str}: 数值 {data} 小于 minimum={schema['minimum']}")
        if "maximum" in schema and data > schema["maximum"]:
            errors.append(f"{path_str}: 数值 {data} 大于 maximum={schema['maximum']}")

    return errors


def _safe_resolve_under_dir(base_dir: Path, rel_path: str) -> Path:
    if not isinstance(rel_path, str) or not rel_path.strip() or rel_path.startswith("/") or "\\" in rel_path:
        raise P0ImportError(f"非法相对路径: {rel_path!r}", file_ref=str(rel_path), code="PATH_TRAVERSAL")
    parts = Path(rel_path).parts
    if not parts or any(p in ("..", ".") for p in parts):
        raise P0ImportError(f"检测到目录越界或非规范相对路径: {rel_path!r}", file_ref=rel_path, code="PATH_TRAVERSAL")
    root_real = base_dir.resolve()
    target = (base_dir / rel_path).resolve()
    try:
        target.relative_to(root_real)
    except ValueError as exc:
        raise P0ImportError(f"路径超出包根目录范围: {rel_path!r}", file_ref=rel_path, code="PATH_TRAVERSAL") from exc
    return target


def _col_letters_to_idx(cell_ref: str) -> int:
    m = re.match(r"^([A-Z]+)", cell_ref or "")
    if not m:
        return 0
    idx = 0
    for ch in m.group(1):
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def _read_xlsx_workbook_sheets(xlsx_path: Path) -> dict[str, list[list[str]]]:
    """Read XLSX sheets via stdlib zipfile + ElementTree (read-only, no external dependencies)."""
    try:
        with zipfile.ZipFile(xlsx_path, "r") as zf:
            ns = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
            shared: list[str] = []
            if "xl/sharedStrings.xml" in zf.namelist():
                sst = ET.fromstring(zf.read("xl/sharedStrings.xml"))
                for si in sst.findall("m:si", ns):
                    shared.append("".join(t.text or "" for t in si.findall(".//m:t", ns)))

            wb = ET.fromstring(zf.read("xl/workbook.xml"))
            rels = ET.fromstring(zf.read("xl/_rels/workbook.xml.rels"))
            rid_to_target = {rel.attrib["Id"]: rel.attrib["Target"] for rel in rels}

            sheets_out: dict[str, list[list[str]]] = {}
            rel_attr = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
            for sh in wb.findall(".//m:sheet", ns):
                name = sh.attrib["name"]
                rid = sh.attrib[rel_attr]
                raw_t = rid_to_target[rid].lstrip("/")
                target = raw_t if raw_t.startswith("xl/") else f"xl/{raw_t}"
                root = ET.fromstring(zf.read(target))
                rows: list[list[str]] = []
                for r in root.findall(".//m:sheetData/m:row", ns):
                    cells = r.findall("m:c", ns)
                    if not cells:
                        continue
                    max_col = max(_col_letters_to_idx(c.attrib.get("r", "A1")) for c in cells)
                    row_vals = [""] * (max_col + 1)
                    for idx, c in enumerate(cells):
                        col_i = _col_letters_to_idx(c.attrib.get("r", "")) if "r" in c.attrib else idx
                        t = c.attrib.get("t")
                        v_el = c.find("m:v", ns)
                        is_el = c.find("m:is", ns)
                        if t == "s" and v_el is not None and v_el.text is not None:
                            val = shared[int(v_el.text)]
                        elif t == "inlineStr" and is_el is not None:
                            val = "".join(x.text or "" for x in is_el.findall(".//m:t", ns))
                        elif v_el is not None and v_el.text is not None:
                            val = v_el.text
                        else:
                            val = ""
                        row_vals[col_i] = val
                    rows.append(row_vals)
                sheets_out[name] = rows
            return sheets_out
    except Exception as exc:
        raise P0ImportError(
            f"Engineering_Plan.xlsx 读取或结构校验失败: {exc}",
            file_ref="Engineering_Plan.xlsx",
            code="INVALID_XLSX",
        ) from exc


def _parse_workbook_endpoint_cell(cell_text: str, lid: str, side_lbl: str) -> dict[str, str]:
    """Parse workbook physical link endpoint cell without re-planning:
      - Switch endpoint: '<device_id> · <panel> / <sonic_interface>'
      - Server endpoint: '<server_id> · NIC <slot>' or '<server_id> · <nic>'
    """
    parts = [x.strip() for x in str(cell_text or "").split("·")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise P0ImportError(
            f"物理接线表 {lid} {side_lbl} 端点格式非法: {cell_text!r}",
            file_ref="Engineering_Plan.xlsx",
            object_path=f"物理接线.{lid}.{side_lbl}",
            code="WORKBOOK_INVALID_ENDPOINT",
        )
    node_id, port_desc = parts[0], parts[1]
    if "/" in port_desc:
        p_parts = [x.strip() for x in port_desc.split("/")]
        if len(p_parts) != 2 or not p_parts[0] or not p_parts[1]:
            raise P0ImportError(
                f"物理接线表 {lid} {side_lbl} 交换机端口格式非法: {cell_text!r}",
                file_ref="Engineering_Plan.xlsx",
                object_path=f"物理接线.{lid}.{side_lbl}",
                code="WORKBOOK_INVALID_ENDPOINT",
            )
        return {"device": node_id, "panel": p_parts[0], "interface": p_parts[1], "is_switch": "1"}

    m_nic = re.fullmatch(r"NIC\s*(\d+)", port_desc, flags=re.IGNORECASE)
    nic_norm = f"NIC{m_nic.group(1)}" if m_nic else port_desc.replace(" ", "")
    return {"device": node_id, "interface": nic_norm, "is_switch": "0"}


def _verify_fabric_shape_and_pool(intent_obj: dict[str, Any]) -> ipaddress.IPv4Network | None:
    """Validate fabric organization parameters (arch, pods, leaf, spine, core, epcount, epLinks, uplinks, pool)."""
    fabric = _expect_dict(intent_obj.get("fabric"), "engineering_intent.json", "fabric")
    devices = _expect_dict(intent_obj.get("devices"), "engineering_intent.json", "devices")
    servers = _expect_dict(intent_obj.get("servers"), "engineering_intent.json", "servers")
    links = _expect_dict(intent_obj.get("links"), "engineering_intent.json", "links")

    arch = str(fabric.get("arch") or "2tier")
    if arch not in ("2tier", "3tier"):
        raise P0ImportError(
            f"不支持的 fabric.arch: {arch!r}",
            file_ref="engineering_intent.json",
            object_path="fabric.arch",
            code="INVALID_FABRIC_ARCH",
        )

    leaf_devs = [d for d, cfg in devices.items() if isinstance(cfg, dict) and cfg.get("role") == "leaf"]
    spine_devs = [d for d, cfg in devices.items() if isinstance(cfg, dict) and cfg.get("role") == "spine"]
    core_devs = [d for d, cfg in devices.items() if isinstance(cfg, dict) and cfg.get("role") == "core"]

    if arch == "2tier" and core_devs:
        raise P0ImportError(
            f"fabric.arch='2tier' 下不应生成实体 Core 设备节点，实际发现: {sorted(core_devs)}",
            file_ref="engineering_intent.json",
            object_path="devices",
            code="UNEXPECTED_CORE_DEVICE",
        )

    pods = _expect_int(fabric.get("pods", 1), "engineering_intent.json", "fabric.pods")
    if pods < 1:
        raise P0ImportError("fabric.pods 必须 >= 1", file_ref="engineering_intent.json", object_path="fabric.pods", code="FABRIC_SHAPE_MISMATCH")

    if "leaf" in fabric:
        leaf_per_pod = _expect_int(fabric["leaf"], "engineering_intent.json", "fabric.leaf")
        exp_leaves = pods * leaf_per_pod
        if len(leaf_devs) != exp_leaves:
            raise P0ImportError(
                f"fabric 拓扑规模冲突: pods({pods}) * leaf({leaf_per_pod}) = {exp_leaves} 台 Leaf，但 devices 中实际有 {len(leaf_devs)} 台",
                file_ref="engineering_intent.json",
                object_path="fabric.leaf",
                code="FABRIC_SHAPE_MISMATCH",
            )
        # Verify pod grouping for pod-prefixed leaf IDs
        for p_idx in range(1, pods + 1):
            pod_prefix = f"pod_{p_idx}_"
            pod_leaves = [d for d in leaf_devs if d.startswith(pod_prefix)]
            if any(d.startswith("pod_") for d in leaf_devs) and len(pod_leaves) != leaf_per_pod:
                raise P0ImportError(
                    f"Pod {p_idx} 的 Leaf 数量 {len(pod_leaves)} 与 fabric.leaf={leaf_per_pod} 不一致",
                    file_ref="engineering_intent.json",
                    object_path="fabric.leaf",
                    code="FABRIC_SHAPE_MISMATCH",
                )

    if "spine" in fabric:
        spine_cfg = _expect_int(fabric["spine"], "engineering_intent.json", "fabric.spine")
        exp_spines = spine_cfg if arch == "2tier" else pods * spine_cfg
        if len(spine_devs) != exp_spines:
            raise P0ImportError(
                f"fabric 拓扑规模冲突: 期望 {exp_spines} 台 Spine，但 devices 中实际有 {len(spine_devs)} 台",
                file_ref="engineering_intent.json",
                object_path="fabric.spine",
                code="FABRIC_SHAPE_MISMATCH",
            )

    if arch == "3tier" and "core" in fabric:
        core_cfg = _expect_int(fabric["core"], "engineering_intent.json", "fabric.core")
        if core_cfg < 1 or len(core_devs) != core_cfg:
            raise P0ImportError(
                f"3tier 架构 Core 数量冲突: fabric.core={core_cfg} vs 实际 {len(core_devs)}",
                file_ref="engineering_intent.json",
                object_path="fabric.core",
                code="FABRIC_SHAPE_MISMATCH",
            )

    if "epcount" in fabric:
        ep_per_pod = _expect_int(fabric["epcount"], "engineering_intent.json", "fabric.epcount")
        exp_servers = pods * ep_per_pod
        if len(servers) != exp_servers:
            raise P0ImportError(
                f"服务器数量与 fabric 规模冲突: pods({pods}) * epcount({ep_per_pod}) = {exp_servers}，实际 servers={len(servers)}",
                file_ref="engineering_intent.json",
                object_path="fabric.epcount",
                code="FABRIC_SHAPE_MISMATCH",
            )

    access_link_cnt = sum(1 for v in links.values() if isinstance(v, dict) and v.get("kind") == "access")
    fabric_link_cnt = sum(1 for v in links.values() if isinstance(v, dict) and v.get("kind") == "fabric")

    if "epLinks" in fabric and "leaf" in fabric:
        ep_links = _expect_int(fabric["epLinks"], "engineering_intent.json", "fabric.epLinks")
        leaf_per_pod = _expect_int(fabric["leaf"], "engineering_intent.json", "fabric.leaf")
        exp_access_total = len(servers) * leaf_per_pod * ep_links
        if access_link_cnt != exp_access_total:
            raise P0ImportError(
                f"接入链路总数 {access_link_cnt} 与 servers({len(servers)}) * leaf({leaf_per_pod}) * epLinks({ep_links}) = {exp_access_total} 不一致",
                file_ref="engineering_intent.json",
                object_path="fabric.epLinks",
                code="FABRIC_SHAPE_MISMATCH",
            )

    if "uplinks" in fabric and arch == "2tier":
        uplinks = _expect_int(fabric["uplinks"], "engineering_intent.json", "fabric.uplinks")
        exp_fabric_total = len(leaf_devs) * len(spine_devs) * uplinks
        if fabric_link_cnt != exp_fabric_total:
            raise P0ImportError(
                f"互联链路总数 {fabric_link_cnt} 与 leaf({len(leaf_devs)}) * spine({len(spine_devs)}) * uplinks({uplinks}) = {exp_fabric_total} 不一致",
                file_ref="engineering_intent.json",
                object_path="fabric.uplinks",
                code="FABRIC_SHAPE_MISMATCH",
            )

    opts = _expect_dict(fabric.get("options") or {}, "engineering_intent.json", "fabric.options")
    pool_net = _parse_ipv4_network(opts["pool"], "engineering_intent.json", "fabric.options.pool") if "pool" in opts else None
    return pool_net


def _verify_workbook_to_intent_projection(
    xlsx_path: Path,
    eng_json: Any,
    intent_obj: dict[str, Any],
) -> None:
    """R1 Fix: Full cell-level AND semantic projection verification across:
       Engineering_Plan.xlsx <-> engineering.json <-> engineering_intent.json (all 9 business sheets + _source + overrides).
    """
    eng_dict = _expect_dict(eng_json, "engineering.json", "$", code="INVALID_ENGINEERING_JSON")
    wb_sheets = _read_xlsx_workbook_sheets(xlsx_path)

    # 1. Verify headers & cell-by-cell identity between Engineering_Plan.xlsx and engineering.json
    sheet_row_maps: dict[str, dict[str, dict[str, str]]] = {}
    for sh_name, exp_headers in EXPECTED_SHEET_HEADERS.items():
        if sh_name not in eng_dict:
            raise P0ImportError(f"engineering.json 缺少业务表 {sh_name!r}", file_ref="engineering.json", object_path=sh_name, code="MISSING_ENGINEERING_SHEET")
        if sh_name not in wb_sheets or not wb_sheets[sh_name]:
            raise P0ImportError(f"Engineering_Plan.xlsx 缺少业务工作表 {sh_name!r}", file_ref="Engineering_Plan.xlsx", object_path=sh_name, code="MISSING_XLSX_SHEET")

        actual_hdr = (wb_sheets[sh_name][0] + [""] * max(0, len(exp_headers) - len(wb_sheets[sh_name][0])))[: len(exp_headers)]
        if actual_hdr != exp_headers:
            raise P0ImportError(
                f"Engineering_Plan.xlsx 工作表 {sh_name!r} 表头不匹配: 期望 {exp_headers}，实际 {actual_hdr}",
                file_ref="Engineering_Plan.xlsx",
                object_path=f"{sh_name}.header",
                code="WORKBOOK_HEADER_MISMATCH",
            )

        xlsx_data_rows = wb_sheets[sh_name][1:]
        json_rows = _expect_list(eng_dict[sh_name], "engineering.json", sh_name, code="INVALID_ENGINEERING_JSON")
        if len(xlsx_data_rows) != len(json_rows):
            raise P0ImportError(
                f"工作表 {sh_name!r} 行数不一致: xlsx={len(xlsx_data_rows)} vs engineering.json={len(json_rows)}",
                file_ref="Engineering_Plan.xlsx",
                object_path=sh_name,
                code="WORKBOOK_ROW_COUNT_MISMATCH",
            )

        key_map: dict[str, dict[str, str]] = {}
        for r_idx, (xr, jr) in enumerate(zip(xlsx_data_rows, json_rows), start=1):
            jr_list = _expect_list(jr, "engineering.json", f"{sh_name}[{r_idx - 1}]", code="INVALID_ENGINEERING_JSON")
            if len(jr_list) != len(exp_headers):
                raise P0ImportError(
                    f"engineering.json 表 {sh_name!r} 第 {r_idx} 行列数异常: 期望 {len(exp_headers)}，实际 {len(jr_list)}",
                    file_ref="engineering.json",
                    object_path=f"{sh_name}[{r_idx - 1}]",
                    code="WORKBOOK_COLUMN_COUNT_MISMATCH",
                )
            norm_j = ["" if x is None else str(x) for x in jr_list]
            if len(xr) > len(exp_headers) and any(str(extra).strip() for extra in xr[len(exp_headers) :]):
                raise P0ImportError(
                    f"Engineering_Plan.xlsx 表 {sh_name!r} 第 {r_idx} 行存在超出表头的额外非空列",
                    file_ref="Engineering_Plan.xlsx",
                    object_path=f"{sh_name}[{r_idx}]",
                    code="WORKBOOK_EXTRA_COLUMNS",
                )
            norm_x = (xr + [""] * max(0, len(exp_headers) - len(xr)))[: len(exp_headers)]
            if norm_x != norm_j:
                raise P0ImportError(
                    f"工作表 {sh_name!r} 第 {r_idx} 行与 engineering.json 不一致: xlsx={norm_x} vs json={norm_j}",
                    file_ref="Engineering_Plan.xlsx",
                    object_path=f"{sh_name}[{r_idx}]",
                    code="WORKBOOK_CELL_MISMATCH",
                )
            rec_key = norm_j[0].strip()
            if not rec_key:
                raise P0ImportError(
                    f"工作表 {sh_name!r} 第 {r_idx} 行主键为空",
                    file_ref="Engineering_Plan.xlsx",
                    object_path=f"{sh_name}[{r_idx}]",
                    code="WORKBOOK_EMPTY_PRIMARY_KEY",
                )
            if rec_key in key_map:
                raise P0ImportError(
                    f"工作表 {sh_name!r} 存在重复主键 {rec_key!r}",
                    file_ref="Engineering_Plan.xlsx",
                    object_path=f"{sh_name}.{rec_key}",
                    code="WORKBOOK_DUPLICATE_KEY",
                )
            key_map[rec_key] = {exp_headers[i]: norm_j[i] for i in range(len(exp_headers))}
        sheet_row_maps[sh_name] = key_map

    # 2. Verify _source sheet against intent.fabric
    if "_source" not in wb_sheets or len(wb_sheets["_source"]) < 2:
        raise P0ImportError(
            "Engineering_Plan.xlsx 缺少 _source 元数据工作表",
            file_ref="Engineering_Plan.xlsx",
            object_path="_source",
            code="WORKBOOK_MISSING_SOURCE_META",
        )
    marker = (wb_sheets["_source"][0][0] if wb_sheets["_source"][0] else "").strip()
    raw_meta = (wb_sheets["_source"][1][0] if wb_sheets["_source"][1] else "").strip()
    if not marker.startswith("AIDC-GRID-") or not raw_meta.startswith("#"):
        raise P0ImportError(
            f"Engineering_Plan.xlsx _source 元数据标记非法: {marker!r}",
            file_ref="Engineering_Plan.xlsx",
            object_path="_source",
            code="WORKBOOK_INVALID_SOURCE_META",
        )
    try:
        src_fabric = json.loads(raw_meta[1:])
    except Exception as exc:
        raise P0ImportError(
            f"Engineering_Plan.xlsx _source JSON 解析失败: {exc}",
            file_ref="Engineering_Plan.xlsx",
            object_path="_source",
            code="WORKBOOK_INVALID_SOURCE_META",
        ) from exc
    if src_fabric != intent_obj.get("fabric"):
        raise P0ImportError(
            "Engineering_Plan.xlsx _source 拓扑基底与 engineering_intent.fabric 不一致",
            file_ref="Engineering_Plan.xlsx",
            object_path="_source",
            code="WORKBOOK_SOURCE_MISMATCH",
        )

    # 3. Project [设备] -> intent.devices
    proj_devices: dict[str, dict[str, Any]] = {}
    for dev_id, row_d in sheet_row_maps["设备"].items():
        proj_devices[dev_id] = {
            "role": row_d["角色"],
            "asn": _expect_int(row_d["ASN"], "engineering.json", f"设备.{dev_id}.ASN"),
            "policy": row_d["QoS 策略"],
            "access_policy": row_d["服务器接入口"],
            "fabric_policy": row_d["交换机互联口"],
        }
    if proj_devices != intent_obj.get("devices"):
        raise P0ImportError(
            "工程表 [设备] 与 engineering_intent.devices 语义不一致",
            file_ref="Engineering_Plan.xlsx",
            object_path="设备",
            code="WORKBOOK_INTENT_DEVICES_MISMATCH",
        )

    # 4. Project [接入VLAN] -> intent.servers (catches mixed_vlan!)
    proj_servers: dict[str, dict[str, int]] = {}
    for srv_id, row_s in sheet_row_maps["接入VLAN"].items():
        proj_servers[srv_id] = {
            "connections": _expect_int(row_s["接入链路数"], "engineering.json", f"接入VLAN.{srv_id}.接入链路数"),
            "vlan": _expect_int(row_s["VLAN ID"], "engineering.json", f"接入VLAN.{srv_id}.VLAN ID"),
        }
    if proj_servers != intent_obj.get("servers"):
        raise P0ImportError(
            f"工程表 [接入VLAN] 与 engineering_intent.servers 跨版本不一致: 工程表={proj_servers} vs 意图={intent_obj.get('servers')}",
            file_ref="Engineering_Plan.xlsx",
            object_path="接入VLAN",
            code="WORKBOOK_INTENT_VLAN_MISMATCH",
        )

    # 5. Project [物理接线] & [IP与BGP] -> intent.links by link_id
    intent_links = _expect_dict(intent_obj.get("links"), "engineering_intent.json", "links")
    if set(sheet_row_maps["物理接线"].keys()) != set(intent_links.keys()):
        raise P0ImportError(
            "工程表 [物理接线] 链路 ID 集合与 engineering_intent.links 不一致",
            file_ref="Engineering_Plan.xlsx",
            object_path="物理接线",
            code="WORKBOOK_INTENT_LINKS_MISMATCH",
        )

    expected_fabric_lids: set[str] = set()
    for lid, row_l in sheet_row_maps["物理接线"].items():
        ilink = _expect_dict(intent_links[lid], "engineering_intent.json", f"links.{lid}")
        a_ep = _parse_workbook_endpoint_cell(row_l["A 端设备 · 端口"], lid, "A")
        z_ep = _parse_workbook_endpoint_cell(row_l["Z 端设备 · 端口"], lid, "Z")
        m_spd = re.fullmatch(r"(\d+)\s*G", row_l["速率"].strip(), flags=re.IGNORECASE)
        if not m_spd or int(m_spd.group(1)) != int(ilink.get("speed_gbps") or 0):
            raise P0ImportError(
                f"工程表 [物理接线] {lid} 速率 {row_l['速率']!r} 与意图 {ilink.get('speed_gbps')}G 不一致",
                file_ref="Engineering_Plan.xlsx",
                object_path=f"物理接线.{lid}",
                code="WORKBOOK_INTENT_LINKS_MISMATCH",
            )
        for side_key, wb_ep in (("a", a_ep), ("z", z_ep)):
            ie = _expect_dict(ilink.get(side_key), "engineering_intent.json", f"links.{lid}.{side_key}")
            if ie.get("device") != wb_ep["device"] or ie.get("interface") != wb_ep["interface"]:
                raise P0ImportError(
                    f"工程表 [物理接线] {lid}.{side_key} 端点 ({wb_ep['device']},{wb_ep['interface']}) 与意图 ({ie.get('device')},{ie.get('interface')}) 不一致",
                    file_ref="Engineering_Plan.xlsx",
                    object_path=f"物理接线.{lid}.{side_key}",
                    code="WORKBOOK_INTENT_LINKS_MISMATCH",
                )
            if wb_ep["is_switch"] == "1" and ie.get("panel") != wb_ep.get("panel"):
                raise P0ImportError(
                    f"工程表 [物理接线] {lid}.{side_key} 面板口 {wb_ep.get('panel')!r} 与意图 {ie.get('panel')!r} 不一致",
                    file_ref="Engineering_Plan.xlsx",
                    object_path=f"物理接线.{lid}.{side_key}",
                    code="WORKBOOK_INTENT_LINKS_MISMATCH",
                )
        if ilink.get("kind") == "fabric":
            expected_fabric_lids.add(lid)

    if set(sheet_row_maps["IP与BGP"].keys()) != expected_fabric_lids:
        raise P0ImportError(
            f"工程表 [IP与BGP] 链路集合 {sorted(sheet_row_maps['IP与BGP'].keys())} 与互联链路 {sorted(expected_fabric_lids)} 不一致",
            file_ref="Engineering_Plan.xlsx",
            object_path="IP与BGP",
            code="WORKBOOK_INTENT_BGP_MISMATCH",
        )
    for lid, row_b in sheet_row_maps["IP与BGP"].items():
        ilink = intent_links[lid]
        ibgp = _expect_dict(ilink.get("bgp"), "engineering_intent.json", f"links.{lid}.bgp")
        if (
            row_b["A 端设备"] != ilink["a"]["device"]
            or row_b["A 端口"] != ilink["a"]["interface"]
            or row_b["Z 端设备"] != ilink["z"]["device"]
            or row_b["Z 端口"] != ilink["z"]["interface"]
            or row_b["A 地址 /31"] != ibgp.get("a_ip")
            or row_b["Z 地址 /31"] != ibgp.get("z_ip")
            or row_b["邻居状态"] != ibgp.get("admin_status")
        ):
            raise P0ImportError(
                f"工程表 [IP与BGP] {lid} 与 engineering_intent.links[{lid}] 不一致",
                file_ref="Engineering_Plan.xlsx",
                object_path=f"IP与BGP.{lid}",
                code="WORKBOOK_INTENT_BGP_MISMATCH",
            )

    # 6. Project [QoS] -> intent.policies & intent.classify_profiles
    proj_policies: dict[str, int] = {}
    proj_classify: list[str] = []
    for pol_name, row_q in sheet_row_maps["QoS"].items():
        proj_policies[pol_name] = _expect_int(row_q["PFC 优先级"], "engineering.json", f"QoS.{pol_name}.PFC 优先级")
        cmode = row_q["分类映射"]
        if cmode == "DSCP分组":
            proj_classify.append(pol_name)
        elif cmode != "仅PFC":
            raise P0ImportError(
                f"工程表 [QoS] 策略 {pol_name!r} 分类映射取值非法: {cmode!r}",
                file_ref="Engineering_Plan.xlsx",
                object_path=f"QoS.{pol_name}",
                code="WORKBOOK_INVALID_QOS_MODE",
            )
    if proj_policies != intent_obj.get("policies"):
        raise P0ImportError(
            f"工程表 [QoS] 策略优先级 {proj_policies} 与意图 {intent_obj.get('policies')} 不一致",
            file_ref="Engineering_Plan.xlsx",
            object_path="QoS",
            code="WORKBOOK_INTENT_QOS_MISMATCH",
        )
    intent_classify = list(intent_obj.get("classify_profiles") or [])
    if proj_classify != intent_classify:
        raise P0ImportError(
            f"工程表 [QoS] DSCP分组策略 {proj_classify} 与意图 classify_profiles {intent_classify} 不一致",
            file_ref="Engineering_Plan.xlsx",
            object_path="QoS",
            code="WORKBOOK_INTENT_QOS_MISMATCH",
        )

    # 7. Project [ECN-WRED], [Scheduler], [Buffer-PG], [PFC-WD] -> intent.advanced_qos
    proj_adv_qos: dict[str, dict[str, Any]] = {}

    ecn_section: dict[str, Any] = {}
    for bkey, r in sheet_row_maps["ECN-WRED"].items():
        vals = [r[h] for h in EXPECTED_SHEET_HEADERS["ECN-WRED"][1:]]
        if all(v == "" for v in vals):
            continue
        if any(v == "" for v in vals):
            raise P0ImportError(f"工程表 [ECN-WRED] {bkey!r} 参数填写不完整", file_ref="Engineering_Plan.xlsx", object_path=f"ECN-WRED.{bkey}", code="WORKBOOK_INCOMPLETE_QOS_ROW")
        ecn_section[bkey] = {
            "profile": r["策略对象名"],
            "ecn": r["ECN 模式"],
            "wred_enable": r["WRED 开启"],
            "weight": _expect_int(r["权重"], "engineering.json", f"ECN-WRED.{bkey}.权重"),
            "green_min_threshold": _expect_int(r["绿下限 (B)"], "engineering.json", f"ECN-WRED.{bkey}.绿下限"),
            "green_max_threshold": _expect_int(r["绿上限 (B)"], "engineering.json", f"ECN-WRED.{bkey}.绿上限"),
            "green_drop_probability": _expect_int(r["绿丢弃概率 (%)"], "engineering.json", f"ECN-WRED.{bkey}.绿丢弃概率"),
            "yellow_min_threshold": _expect_int(r["黄下限 (B)"], "engineering.json", f"ECN-WRED.{bkey}.黄下限"),
            "yellow_max_threshold": _expect_int(r["黄上限 (B)"], "engineering.json", f"ECN-WRED.{bkey}.黄上限"),
            "yellow_drop_probability": _expect_int(r["黄丢弃概率 (%)"], "engineering.json", f"ECN-WRED.{bkey}.黄丢弃概率"),
            "red_min_threshold": _expect_int(r["红下限 (B)"], "engineering.json", f"ECN-WRED.{bkey}.红下限"),
            "red_max_threshold": _expect_int(r["红上限 (B)"], "engineering.json", f"ECN-WRED.{bkey}.红上限"),
            "red_drop_probability": _expect_int(r["红丢弃概率 (%)"], "engineering.json", f"ECN-WRED.{bkey}.红丢弃概率"),
        }
    if ecn_section:
        proj_adv_qos["ECN-WRED"] = ecn_section

    sched_section: dict[str, Any] = {}
    for bkey, r in sheet_row_maps["Scheduler"].items():
        vals = [r[h] for h in EXPECTED_SHEET_HEADERS["Scheduler"][1:]]
        if all(v == "" for v in vals):
            continue
        if not r["调度器名"] or not r["调度类型"]:
            raise P0ImportError(f"工程表 [Scheduler] {bkey!r} 缺少调度器名或类型", file_ref="Engineering_Plan.xlsx", object_path=f"Scheduler.{bkey}", code="WORKBOOK_INCOMPLETE_QOS_ROW")
        s_entry: dict[str, Any] = {"profile": r["调度器名"], "type": r["调度类型"]}
        if s_entry["type"] == "STRICT":
            if r["权重"] != "":
                raise P0ImportError(f"工程表 [Scheduler] {bkey!r} STRICT 类型不应配置权重", file_ref="Engineering_Plan.xlsx", object_path=f"Scheduler.{bkey}", code="WORKBOOK_INVALID_SCHEDULER")
        else:
            if r["权重"] == "":
                raise P0ImportError(f"工程表 [Scheduler] {bkey!r} {s_entry['type']} 类型必须配置权重", file_ref="Engineering_Plan.xlsx", object_path=f"Scheduler.{bkey}", code="WORKBOOK_INVALID_SCHEDULER")
            s_entry["weight"] = _expect_int(r["权重"], "engineering.json", f"Scheduler.{bkey}.权重")
        sched_section[bkey] = s_entry
    if sched_section:
        proj_adv_qos["Scheduler"] = sched_section

    buf_section: dict[str, Any] = {}
    for bkey, r in sheet_row_maps["Buffer-PG"].items():
        vals = [r[h] for h in EXPECTED_SHEET_HEADERS["Buffer-PG"][1:]]
        if all(v == "" for v in vals):
            continue
        if any(v == "" for v in vals):
            raise P0ImportError(f"工程表 [Buffer-PG] {bkey!r} 参数填写不完整", file_ref="Engineering_Plan.xlsx", object_path=f"Buffer-PG.{bkey}", code="WORKBOOK_INCOMPLETE_QOS_ROW")
        buf_section[bkey] = {
            "profile": r["缓存配置名"],
            "dynamic_th": _expect_int(r["动态阈值"], "engineering.json", f"Buffer-PG.{bkey}.动态阈值"),
            "min_size": _expect_int(r["最小保障 (B)"], "engineering.json", f"Buffer-PG.{bkey}.最小保障"),
            "size": _expect_int(r["Headroom (B)"], "engineering.json", f"Buffer-PG.{bkey}.Headroom"),
            "xon_offset": _expect_int(r["XON 偏移 (B)"], "engineering.json", f"Buffer-PG.{bkey}.XON偏移"),
        }
    if buf_section:
        proj_adv_qos["Buffer-PG"] = buf_section

    wd_section: dict[str, Any] = {}
    for bkey, r in sheet_row_maps["PFC-WD"].items():
        vals = [r[h] for h in EXPECTED_SHEET_HEADERS["PFC-WD"][1:]]
        if all(v == "" for v in vals):
            continue
        if any(v == "" for v in vals):
            raise P0ImportError(f"工程表 [PFC-WD] {bkey!r} 参数填写不完整", file_ref="Engineering_Plan.xlsx", object_path=f"PFC-WD.{bkey}", code="WORKBOOK_INCOMPLETE_QOS_ROW")
        wd_section[bkey] = {
            "action": r["动作"],
            "detection_time": _expect_int(r["检测 (ms)"], "engineering.json", f"PFC-WD.{bkey}.检测"),
            "restoration_time": _expect_int(r["恢复 (ms)"], "engineering.json", f"PFC-WD.{bkey}.恢复"),
        }
    if wd_section:
        proj_adv_qos["PFC-WD"] = wd_section

    intent_adv_qos = intent_obj.get("advanced_qos") or {}
    if proj_adv_qos != intent_adv_qos:
        raise P0ImportError(
            "工程表高级 QoS 参数与 engineering_intent.advanced_qos 不一致",
            file_ref="engineering_intent.json",
            object_path="advanced_qos",
            code="WORKBOOK_INTENT_QOS_MISMATCH",
        )

    # 8. Verify overrides entries match current workbook values
    for idx, ov in enumerate(_expect_list(intent_obj.get("overrides") or [], "engineering_intent.json", "overrides")):
        ov_d = _expect_dict(ov, "engineering_intent.json", f"overrides[{idx}]")
        sh = str(ov_d.get("sheet") or "")
        rk = str(ov_d.get("key") or "")
        fld = str(ov_d.get("field") or "")
        val = "" if ov_d.get("value") is None else str(ov_d.get("value"))
        if sh not in sheet_row_maps or rk not in sheet_row_maps[sh] or fld not in sheet_row_maps[sh][rk]:
            raise P0ImportError(
                f"overrides[{idx}] 引用不存在的表格单元格: {sh}.{rk}.{fld}",
                file_ref="engineering_intent.json",
                object_path=f"overrides[{idx}]",
                code="INVALID_WORKBOOK_OVERRIDE_REF",
            )
        if sheet_row_maps[sh][rk][fld] != val:
            raise P0ImportError(
                f"overrides[{idx}] 值 {val!r} 与工作表单元格 {sh}.{rk}.{fld}={sheet_row_maps[sh][rk][fld]!r} 不一致",
                file_ref="engineering_intent.json",
                object_path=f"overrides[{idx}]",
                code="WORKBOOK_OVERRIDE_VALUE_MISMATCH",
            )


def _resolve_expected_port_policy(dev_cfg: dict[str, Any], link_kind: str, endpoint_obj: dict[str, Any]) -> str:
    declared = str(endpoint_obj.get("policy") or "").strip()
    pol_src = str(endpoint_obj.get("policy_source") or "").strip()
    scope_field = "access_policy" if link_kind == "access" else "fabric_policy"
    scope_pol = str(dev_cfg.get(scope_field) or "继承").strip()
    expected = str(dev_cfg.get("policy") or "").strip() if scope_pol == "继承" else scope_pol
    expected_src = "device" if scope_pol == "继承" else ("access" if link_kind == "access" else "fabric")
    if declared and declared != expected:
        raise P0ImportError(
            f"端口声明策略 {declared!r} 与设备继承规则计算值 {expected!r} 冲突",
            file_ref="engineering_intent.json",
            code="POLICY_INHERITANCE_CONFLICT",
        )
    if pol_src and pol_src != expected_src:
        raise P0ImportError(
            f"端口 policy_source={pol_src!r} 与继承来源 {expected_src!r} 冲突",
            file_ref="engineering_intent.json",
            code="POLICY_SOURCE_CONFLICT",
        )
    return declared or expected


def _validate_candidate_table_dict(c_obj: dict[str, Any], tbl_name: str, c_rel_path: str) -> dict[str, dict[str, Any]]:
    """Ensure a ConfigDB table (if present) is a dict of dicts."""
    if tbl_name not in c_obj or c_obj[tbl_name] is None:
        return {}
    tbl = _expect_dict(c_obj[tbl_name], c_rel_path, tbl_name, code="INVALID_CANDIDATE_TABLE_TYPE")
    out: dict[str, dict[str, Any]] = {}
    for row_k, row_v in tbl.items():
        out[str(row_k)] = _expect_dict(row_v, c_rel_path, f"{tbl_name}.{row_k}", code="INVALID_CANDIDATE_ROW_TYPE")
    return out


def _audit_device_qos_from_policy_graph(
    *,
    dev_id: str,
    c_obj: dict[str, Any],
    c_rel_path: str,
    active_metas: list[dict[str, Any]],
    policies_pfc_map: dict[str, int],
    classify_set: set[str],
    adv_qos: dict[str, Any],
) -> dict[str, str]:
    """R3 Fix: Derive all expected QoS ConfigDB tables & references strictly from policies,
    classify_profiles, and advanced_qos without assuming anything from policy names ('无损 A'/'无损 B')
    or fixed priority numbers.
    """
    ecn_defs = _expect_dict(adv_qos.get("ECN-WRED") or {}, "engineering_intent.json", "advanced_qos.ECN-WRED")
    sched_defs = _expect_dict(adv_qos.get("Scheduler") or {}, "engineering_intent.json", "advanced_qos.Scheduler")
    buf_pg_defs = _expect_dict(adv_qos.get("Buffer-PG") or {}, "engineering_intent.json", "advanced_qos.Buffer-PG")
    pfc_wd_defs = _expect_dict(adv_qos.get("PFC-WD") or {}, "engineering_intent.json", "advanced_qos.PFC-WD")

    # Validate WRED threshold ordering (min <= max) in intent
    for bkey, wdef in ecn_defs.items():
        for color in ("green", "yellow", "red"):
            mn = int(wdef[f"{color}_min_threshold"])
            mx = int(wdef[f"{color}_max_threshold"])
            if mn > mx:
                raise P0ImportError(
                    f"ECN-WRED[{bkey}] {color} 最小阈值 {mn} 大于最大阈值 {mx}",
                    file_ref="engineering_intent.json",
                    object_path=f"advanced_qos.ECN-WRED.{bkey}",
                    code="INVALID_WRED_THRESHOLD_RANGE",
                )

    exp_port_qos: dict[str, dict[str, str]] = {}
    exp_wred_profiles: dict[str, dict[str, str]] = {}
    exp_schedulers: dict[str, dict[str, str]] = {}
    exp_queues: dict[str, dict[str, str]] = {}
    exp_buffer_profiles: dict[str, dict[str, str]] = {}
    exp_buffer_pgs: dict[str, dict[str, str]] = {}
    exp_pfc_wd: dict[str, dict[str, str]] = {}
    needs_classify_maps = False
    dev_port_pfc: dict[str, str] = {}

    for pm in active_metas:
        p_name = pm["sonic_port"]
        pol = pm["policy"]

        pq_row_exp: dict[str, str] = {}
        if pol in policies_pfc_map:
            prio_str = str(policies_pfc_map[pol])
            pq_row_exp["pfc_enable"] = prio_str
            dev_port_pfc[p_name] = prio_str
        else:
            dev_port_pfc[p_name] = "NONE"

        if pol in classify_set:
            needs_classify_maps = True
            pq_row_exp["trust_mode"] = "trust_dscp"
            pq_row_exp["dscp_to_tc_map"] = "AIDCDSCP8"
            pq_row_exp["tc_to_queue_map"] = "AIDCTCQ8"

        if pol in pfc_wd_defs:
            if pol not in policies_pfc_map:
                raise P0ImportError(
                    f"策略 {pol!r} 配置了 PFC-WD 但没有 PFC 优先级",
                    file_ref="engineering_intent.json",
                    object_path=f"advanced_qos.PFC-WD.{pol}",
                    code="INVALID_PFC_WD_POLICY",
                )
            wd_d = pfc_wd_defs[pol]
            pq_row_exp["pfcwd_sw_enable"] = str(policies_pfc_map[pol])
            exp_pfc_wd[p_name] = {
                "action": str(wd_d["action"]),
                "detection_time": str(wd_d["detection_time"]),
                "restoration_time": str(wd_d["restoration_time"]),
            }

        if pq_row_exp:
            exp_port_qos[p_name] = pq_row_exp

        # Per-queue bindings (Q0..Q7) for this port's policy
        for q_idx in range(8):
            q_bind = f"{pol} · Q{q_idx}"
            w_d = ecn_defs.get(q_bind)
            s_d = sched_defs.get(q_bind)
            if w_d or s_d:
                q_entry: dict[str, str] = {}
                if w_d:
                    w_prof = str(w_d["profile"])
                    w_payload = {
                        "ecn": str(w_d["ecn"]),
                        "wred_enable": "true" if w_d["wred_enable"] in ("开启", "true", True) else "false",
                        "weight": str(w_d["weight"]),
                        "green_min_threshold": str(w_d["green_min_threshold"]),
                        "green_max_threshold": str(w_d["green_max_threshold"]),
                        "green_drop_probability": str(w_d["green_drop_probability"]),
                        "yellow_min_threshold": str(w_d["yellow_min_threshold"]),
                        "yellow_max_threshold": str(w_d["yellow_max_threshold"]),
                        "yellow_drop_probability": str(w_d["yellow_drop_probability"]),
                        "red_min_threshold": str(w_d["red_min_threshold"]),
                        "red_max_threshold": str(w_d["red_max_threshold"]),
                        "red_drop_probability": str(w_d["red_drop_probability"]),
                    }
                    if w_prof in exp_wred_profiles and exp_wred_profiles[w_prof] != w_payload:
                        raise P0ImportError(
                            f"WRED_PROFILE 名称冲突: {w_prof!r} 被赋予不同阈值参数",
                            file_ref="engineering_intent.json",
                            object_path=f"advanced_qos.ECN-WRED.{q_bind}",
                            code="QOS_PROFILE_NAME_CONFLICT",
                        )
                    exp_wred_profiles[w_prof] = w_payload
                    q_entry["wred_profile"] = w_prof

                if s_d:
                    s_prof = str(s_d["profile"])
                    s_payload: dict[str, str] = {"type": str(s_d["type"])}
                    if "weight" in s_d and s_d["weight"] is not None:
                        s_payload["weight"] = str(s_d["weight"])
                    if s_prof in exp_schedulers and exp_schedulers[s_prof] != s_payload:
                        raise P0ImportError(
                            f"SCHEDULER 名称冲突: {s_prof!r} 被赋予不同调度参数",
                            file_ref="engineering_intent.json",
                            object_path=f"advanced_qos.Scheduler.{q_bind}",
                            code="QOS_PROFILE_NAME_CONFLICT",
                        )
                    exp_schedulers[s_prof] = s_payload
                    q_entry["scheduler"] = s_prof

                exp_queues[f"{p_name}|{q_idx}"] = q_entry

        # Per-PG bindings (PG0..PG7) for this port's policy
        for pg_idx in range(8):
            pg_bind = f"{pol} · PG{pg_idx}"
            b_d = buf_pg_defs.get(pg_bind)
            if b_d:
                b_prof = str(b_d["profile"])
                b_payload = {
                    "dynamic_th": str(b_d["dynamic_th"]),
                    "min_size": str(b_d["min_size"]),
                    "size": str(b_d["size"]),
                    "xon_offset": str(b_d["xon_offset"]),
                }
                if b_prof in exp_buffer_profiles and exp_buffer_profiles[b_prof] != b_payload:
                    raise P0ImportError(
                        f"BUFFER_PROFILE 名称冲突: {b_prof!r} 被赋予不同缓存参数",
                        file_ref="engineering_intent.json",
                        object_path=f"advanced_qos.Buffer-PG.{pg_bind}",
                        code="QOS_PROFILE_NAME_CONFLICT",
                    )
                exp_buffer_profiles[b_prof] = b_payload
                exp_buffer_pgs[f"{p_name}|{pg_idx}"] = {"profile": b_prof}

    # Load & validate actual QoS tables from candidate
    act_port_qos = _validate_candidate_table_dict(c_obj, "PORT_QOS_MAP", c_rel_path)
    act_dscp_map = _validate_candidate_table_dict(c_obj, "DSCP_TO_TC_MAP", c_rel_path)
    act_tc_q_map = _validate_candidate_table_dict(c_obj, "TC_TO_QUEUE_MAP", c_rel_path)
    act_wred = _validate_candidate_table_dict(c_obj, "WRED_PROFILE", c_rel_path)
    act_sched = _validate_candidate_table_dict(c_obj, "SCHEDULER", c_rel_path)
    act_queue = _validate_candidate_table_dict(c_obj, "QUEUE", c_rel_path)
    act_buf_prof = _validate_candidate_table_dict(c_obj, "BUFFER_PROFILE", c_rel_path)
    act_buf_pg = _validate_candidate_table_dict(c_obj, "BUFFER_PG", c_rel_path)
    act_pfc_wd = _validate_candidate_table_dict(c_obj, "PFC_WD", c_rel_path)

    # 1) PORT_QOS_MAP bidirectional check (check pfc_enable first for clear error code compatibility)
    if set(act_port_qos.keys()) != set(exp_port_qos.keys()):
        raise P0ImportError(
            f"候选配置 {dev_id} PORT_QOS_MAP 端口集合 {sorted(act_port_qos.keys())} 与期望 {sorted(exp_port_qos.keys())} 不一致",
            file_ref=c_rel_path,
            object_path="PORT_QOS_MAP",
            code="QOS_POLICY_PORT_LEAK",
        )
    for p_name, exp_row in sorted(exp_port_qos.items()):
        act_row = {str(k): str(v) for k, v in act_port_qos[p_name].items()}
        if act_row.get("pfc_enable") != exp_row.get("pfc_enable"):
            raise P0ImportError(
                f"候选配置 {dev_id}:{p_name} PFC 优先级不匹配: 期望 {exp_row.get('pfc_enable')!r}，实际 {act_row.get('pfc_enable')!r}",
                file_ref=c_rel_path,
                object_path=f"PORT_QOS_MAP.{p_name}.pfc_enable",
                code="CANDIDATE_PFC_MISMATCH",
            )
        if act_row != exp_row:
            raise P0ImportError(
                f"候选配置 {dev_id}:{p_name} PORT_QOS_MAP 属性不匹配: 期望 {exp_row}，实际 {act_row}",
                file_ref=c_rel_path,
                object_path=f"PORT_QOS_MAP.{p_name}",
                code="CANDIDATE_PORT_QOS_MAP_MISMATCH",
            )

    # 2) DSCP_TO_TC_MAP & TC_TO_QUEUE_MAP reference & value check
    if needs_classify_maps:
        exp_dscp_tbl = {"AIDCDSCP8": STANDARD_DSCP_TO_TC_AIDCDSCP8}
        exp_tcq_tbl = {"AIDCTCQ8": STANDARD_TC_TO_QUEUE_AIDCTCQ8}
        if act_dscp_map != exp_dscp_tbl:
            raise P0ImportError(
                f"候选配置 {dev_id} 缺少或篡改了 DSCP_TO_TC_MAP",
                file_ref=c_rel_path,
                object_path="DSCP_TO_TC_MAP",
                code="CANDIDATE_DSCP_MAP_MISMATCH",
            )
        if act_tc_q_map != exp_tcq_tbl:
            raise P0ImportError(
                f"候选配置 {dev_id} 缺少或篡改了 TC_TO_QUEUE_MAP",
                file_ref=c_rel_path,
                object_path="TC_TO_QUEUE_MAP",
                code="CANDIDATE_TC_QUEUE_MAP_MISMATCH",
            )
    else:
        if act_dscp_map or act_tc_q_map:
            raise P0ImportError(
                f"候选配置 {dev_id} 未启用 DSCP 分组却携带了 DSCP_TO_TC_MAP / TC_TO_QUEUE_MAP",
                file_ref=c_rel_path,
                object_path="DSCP_TO_TC_MAP",
                code="UNEXPECTED_CLASSIFY_MAP",
            )

    # 3) SCHEDULER, WRED_PROFILE, QUEUE reference & exact attribute checks
    for q_key, q_row in sorted(act_queue.items()):
        if "scheduler" in q_row and str(q_row["scheduler"]) not in act_sched:
            raise P0ImportError(
                f"候选配置 {dev_id} QUEUE[{q_key}] 引用了不存在的 SCHEDULER {q_row['scheduler']!r}",
                file_ref=c_rel_path,
                object_path=f"QUEUE.{q_key}.scheduler",
                code="CANDIDATE_QUEUE_DANGLING_SCHEDULER",
            )
        if "wred_profile" in q_row and str(q_row["wred_profile"]) not in act_wred:
            raise P0ImportError(
                f"候选配置 {dev_id} QUEUE[{q_key}] 引用了不存在的 WRED_PROFILE {q_row['wred_profile']!r}",
                file_ref=c_rel_path,
                object_path=f"QUEUE.{q_key}.wred_profile",
                code="CANDIDATE_QUEUE_DANGLING_WRED",
            )

    if act_wred != exp_wred_profiles:
        raise P0ImportError(
            f"候选配置 {dev_id} WRED_PROFILE 与意图不一致: 期望 {exp_wred_profiles}，实际 {act_wred}",
            file_ref=c_rel_path,
            object_path="WRED_PROFILE",
            code="CANDIDATE_WRED_PROFILE_MISMATCH",
        )
    if act_sched != exp_schedulers:
        raise P0ImportError(
            f"候选配置 {dev_id} SCHEDULER 与意图不一致: 期望 {exp_schedulers}，实际 {act_sched}",
            file_ref=c_rel_path,
            object_path="SCHEDULER",
            code="CANDIDATE_SCHEDULER_MISMATCH",
        )
    if act_queue != exp_queues:
        raise P0ImportError(
            f"候选配置 {dev_id} QUEUE 绑定与意图不一致: 期望 {exp_queues}，实际 {act_queue}",
            file_ref=c_rel_path,
            object_path="QUEUE",
            code="CANDIDATE_QUEUE_MISMATCH",
        )

    # 4) BUFFER_PROFILE & BUFFER_PG reference & exact attribute checks
    for pg_key, pg_row in sorted(act_buf_pg.items()):
        if str(pg_row.get("profile") or "") not in act_buf_prof:
            raise P0ImportError(
                f"候选配置 {dev_id} BUFFER_PG[{pg_key}] 引用了不存在的 BUFFER_PROFILE {pg_row.get('profile')!r}",
                file_ref=c_rel_path,
                object_path=f"BUFFER_PG.{pg_key}.profile",
                code="CANDIDATE_BUFFER_PG_DANGLING_PROFILE",
            )
    if act_buf_prof != exp_buffer_profiles:
        raise P0ImportError(
            f"候选配置 {dev_id} BUFFER_PROFILE 与意图不一致: 期望 {exp_buffer_profiles}，实际 {act_buf_prof}",
            file_ref=c_rel_path,
            object_path="BUFFER_PROFILE",
            code="CANDIDATE_BUFFER_PROFILE_MISMATCH",
        )
    if act_buf_pg != exp_buffer_pgs:
        raise P0ImportError(
            f"候选配置 {dev_id} BUFFER_PG 与意图不一致: 期望 {exp_buffer_pgs}，实际 {act_buf_pg}",
            file_ref=c_rel_path,
            object_path="BUFFER_PG",
            code="CANDIDATE_BUFFER_PG_MISMATCH",
        )

    # 5) PFC_WD exact scope & attribute checks
    if act_pfc_wd != exp_pfc_wd:
        raise P0ImportError(
            f"候选配置 {dev_id} PFC_WD 与意图不一致: 期望 {exp_pfc_wd}，实际 {act_pfc_wd}",
            file_ref=c_rel_path,
            object_path="PFC_WD",
            code="CANDIDATE_PFC_WD_MISMATCH",
        )

    return dev_port_pfc


def _run_offline_validation_core(sdir: Path, out_path: Path | None, run_id: str) -> dict[str, Any]:
    if not sdir.is_dir():
        raise P0ImportError(f"样例目录不存在: {sdir.name}", file_ref="bundle.json", code="MISSING_DIR")

    _guard_output_not_in_sample(sdir, out_path)

    bundle_path = sdir / "bundle.json"
    bundle_raw_sha256 = file_sha256(bundle_path) if bundle_path.is_file() else ""
    bundle = _expect_dict(_load_strict_json(bundle_path, "bundle.json"), "bundle.json", "$", code="INVALID_BUNDLE")

    # 1. Contract & version gates
    contract_ver = bundle.get("contract_version")
    if contract_ver != "3.0-p0.1":
        raise P0ImportError(
            f"不支持的契约版本: {contract_ver!r} (期望 '3.0-p0.1')",
            file_ref="bundle.json",
            object_path="contract_version",
            code="UNSUPPORTED_VERSION",
        )

    intent_ver = bundle.get("intent_version")
    if intent_ver != "1.1":
        raise P0ImportError(
            f"不支持的意图版本: {intent_ver!r} (期望 '1.1')",
            file_ref="bundle.json",
            object_path="intent_version",
            code="UNSUPPORTED_INTENT_VERSION",
        )

    revision = bundle.get("revision")
    if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
        raise P0ImportError(
            f"无效 revision 值: {revision!r}",
            file_ref="bundle.json",
            object_path="revision",
            code="INVALID_REVISION",
        )

    project_id = str(bundle.get("project_id") or "").strip()
    if not project_id:
        raise P0ImportError("缺失 project_id", file_ref="bundle.json", object_path="project_id", code="MISSING_PROJECT_ID")

    artifact_kind = str(bundle.get("artifact_kind") or "")
    if artifact_kind != "OFFLINE_REVIEW":
        raise P0ImportError(
            f"P0-A 仅接受 artifact_kind='OFFLINE_REVIEW'，收到 {artifact_kind!r}",
            file_ref="bundle.json",
            object_path="artifact_kind",
            code="INVALID_ARTIFACT_KIND",
        )

    if bundle.get("deployable") is not False:
        raise P0ImportError(
            "离线审查包 bundle.deployable 必须为 false",
            file_ref="bundle.json",
            object_path="deployable",
            code="DEPLOYABLE_MUST_BE_FALSE",
        )

    # 2. Manifest files check: path traversal, missing files, SHA256 mismatch, AND undeclared payload files
    files_map = bundle.get("files")
    if not isinstance(files_map, dict) or not files_map:
        raise P0ImportError("bundle.json 缺少非空的 files 清单", file_ref="bundle.json", object_path="files", code="MISSING_FILES_MANIFEST")
    if "bundle.json" in files_map:
        raise P0ImportError("bundle.json 的 files 清单不得包含自身", file_ref="bundle.json", object_path="files.bundle.json", code="SELF_IN_MANIFEST")

    resolved_files: dict[str, Path] = {}
    resolved_real_set: set[Path] = {bundle_path.resolve()}
    for rel_name, expected_hash in sorted(files_map.items()):
        if not isinstance(expected_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", expected_hash):
            raise P0ImportError(
                f"文件摘要格式非法: {rel_name} -> {expected_hash!r}",
                file_ref=rel_name,
                object_path=f"files.{rel_name}",
                code="BAD_HASH_FORMAT",
            )
        fpath = _safe_resolve_under_dir(sdir, rel_name)
        if not fpath.is_file():
            raise P0ImportError(f"清单声明文件不存在: {rel_name}", file_ref=rel_name, code="MISSING_MANIFEST_FILE")
        if fpath in resolved_real_set:
            raise P0ImportError(f"清单存在指向同一文件的重复路径: {rel_name}", file_ref=rel_name, code="DUPLICATE_MANIFEST_TARGET")
        actual_hash = file_sha256(fpath)
        if actual_hash != expected_hash:
            raise P0ImportError(
                f"文件字节 SHA256 不匹配 [{rel_name}]: 清单={expected_hash}，实际={actual_hash}",
                file_ref=rel_name,
                code="FILE_SHA256_MISMATCH",
            )
        resolved_files[rel_name] = fpath
        resolved_real_set.add(fpath)

    for actual_p in sorted(sdir.rglob("*")):
        if actual_p.is_file() and actual_p.resolve() not in resolved_real_set:
            rel_undeclared = actual_p.relative_to(sdir).as_posix()
            raise P0ImportError(
                f"发现未在 bundle.files 中声明的额外载荷文件: {rel_undeclared}",
                file_ref=rel_undeclared,
                code="UNDECLARED_PAYLOAD_FILE",
            )

    # 3. Load artifacts & verify semantic digests + JSON Schema
    for req_art in (
        "engineering_intent.schema.json",
        "engineering_intent.json",
        "mapping.json",
        "hardware_profile.reference.json",
        "engineering.json",
        "Engineering_Plan.xlsx",
    ):
        if req_art not in resolved_files:
            raise P0ImportError(f"bundle.files 缺少核心制品声明: {req_art}", file_ref="bundle.json", object_path="files", code="MISSING_REQUIRED_ARTIFACT")

    schema_obj = _expect_dict(_load_strict_json(resolved_files["engineering_intent.schema.json"], "engineering_intent.schema.json"), "engineering_intent.schema.json", "$")
    intent_obj = _expect_dict(_load_strict_json(resolved_files["engineering_intent.json"], "engineering_intent.json"), "engineering_intent.json", "$")
    mapping_obj = _expect_dict(_load_strict_json(resolved_files["mapping.json"], "mapping.json"), "mapping.json", "$")
    hw_ref_obj = _expect_dict(_load_strict_json(resolved_files["hardware_profile.reference.json"], "hardware_profile.reference.json"), "hardware_profile.reference.json", "$")
    eng_json_obj = _load_strict_json(resolved_files["engineering.json"], "engineering.json")

    actual_intent_sha = canonical_sha256(intent_obj)
    if bundle.get("intent_sha256") != actual_intent_sha:
        raise P0ImportError(
            f"intent_sha256 语义摘要不匹配: bundle={bundle.get('intent_sha256')} vs 实际={actual_intent_sha}",
            file_ref="engineering_intent.json",
            object_path="intent_sha256",
            code="INTENT_SHA256_MISMATCH",
        )

    actual_mapping_sha = canonical_sha256(mapping_obj)
    if bundle.get("mapping_sha256") != actual_mapping_sha:
        raise P0ImportError(
            f"mapping_sha256 语义摘要不匹配: bundle={bundle.get('mapping_sha256')} vs 实际={actual_mapping_sha}",
            file_ref="mapping.json",
            object_path="mapping_sha256",
            code="MAPPING_SHA256_MISMATCH",
        )

    actual_profile_sha = canonical_sha256(hw_ref_obj)
    if bundle.get("profile_sha256") != actual_profile_sha:
        raise P0ImportError(
            f"profile_sha256 语义摘要不匹配: bundle={bundle.get('profile_sha256')} vs 实际={actual_profile_sha}",
            file_ref="hardware_profile.reference.json",
            object_path="profile_sha256",
            code="PROFILE_SHA256_MISMATCH",
        )

    schema_errs = validate_json_schema(intent_obj, schema_obj, "engineering_intent")
    if schema_errs:
        raise P0ImportError(
            "engineering_intent.json 未通过 Schema 校验: " + "; ".join(schema_errs[:6]),
            file_ref="engineering_intent.json",
            object_path="engineering_intent",
            code="SCHEMA_VALIDATION_FAILED",
        )

    if intent_obj.get("mapping_sha256") != actual_mapping_sha:
        raise P0ImportError(
            "engineering_intent.mapping_sha256 与 mapping.json 语义摘要不一致",
            file_ref="engineering_intent.json",
            object_path="mapping_sha256",
            code="CROSS_SHA_MISMATCH",
        )
    if intent_obj.get("profile_sha256") != actual_profile_sha:
        raise P0ImportError(
            "engineering_intent.profile_sha256 与 hardware_profile.reference.json 语义摘要不一致",
            file_ref="engineering_intent.json",
            object_path="profile_sha256",
            code="CROSS_SHA_MISMATCH",
        )

    fabric_cfg = _expect_dict(intent_obj.get("fabric"), "engineering_intent.json", "fabric")
    if fabric_cfg.get("project") != project_id:
        raise P0ImportError(
            f"项目名不一致: bundle.project_id={project_id!r} vs intent.fabric.project={fabric_cfg.get('project')!r}",
            file_ref="engineering_intent.json",
            object_path="fabric.project",
            code="PROJECT_ID_MISMATCH",
        )

    # R6: Validate fabric topology organization & shape invariants
    pool_net = _verify_fabric_shape_and_pool(intent_obj)

    # Pre-validate IPv4 syntax on all fabric links in intent before workbook string comparison (R4 bad_ip)
    for _lid, _lval in sorted(_expect_dict(intent_obj.get("links"), "engineering_intent.json", "links").items()):
        _ld = _expect_dict(_lval, "engineering_intent.json", f"links.{_lid}")
        if _ld.get("kind") == "fabric":
            _bgp = _expect_dict(_ld.get("bgp"), "engineering_intent.json", f"links.{_lid}.bgp", code="MISSING_FABRIC_BGP")
            _parse_ipv4_interface(_bgp.get("a_ip"), "engineering_intent.json", f"links.{_lid}.bgp.a_ip")
            _parse_ipv4_interface(_bgp.get("z_ip"), "engineering_intent.json", f"links.{_lid}.bgp.z_ip")

    # R1: Full semantic projection verification across Engineering_Plan.xlsx <-> engineering.json <-> engineering_intent.json
    _verify_workbook_to_intent_projection(resolved_files["Engineering_Plan.xlsx"], eng_json_obj, intent_obj)

    # 4. Validate hardware_profile.reference.json structure & build port lookups
    hw_ports_list = _expect_list(hw_ref_obj.get("ports"), "hardware_profile.reference.json", "ports")
    phys_port_cnt = _expect_int(hw_ref_obj.get("physical_port_count", len(hw_ports_list)), "hardware_profile.reference.json", "physical_port_count")
    if len(hw_ports_list) != phys_port_cnt or phys_port_cnt < 1:
        raise P0ImportError(
            f"hardware_profile.reference.json 端口总数不一致: physical_port_count={phys_port_cnt} vs len(ports)={len(hw_ports_list)}",
            file_ref="hardware_profile.reference.json",
            object_path="ports",
            code="INVALID_HARDWARE_PROFILE",
        )
    brk_constraints = _expect_dict(hw_ref_obj.get("breakout_constraints") or {}, "hardware_profile.reference.json", "breakout_constraints")
    unverified_modes = set(_expect_list(brk_constraints.get("unverified_modes") or [], "hardware_profile.reference.json", "breakout_constraints.unverified_modes"))

    hw_by_panel: dict[str, dict[str, Any]] = {}
    hw_by_subgroup: dict[tuple[int, int], list[dict[str, Any]]] = {}
    seen_pidx: set[int] = set()
    for idx, raw_hp in enumerate(hw_ports_list):
        hp_row = _expect_dict(raw_hp, "hardware_profile.reference.json", f"ports[{idx}]")
        palias = str(hp_row.get("panel_alias") or "").strip()
        pidx = _expect_int(hp_row.get("physical_port_index"), "hardware_profile.reference.json", f"ports[{idx}].physical_port_index")
        if not palias or palias in hw_by_panel or pidx in seen_pidx:
            raise P0ImportError(
                f"hardware_profile.reference.json 存在重复或空面板口: alias={palias!r}, index={pidx}",
                file_ref="hardware_profile.reference.json",
                object_path=f"ports[{idx}]",
                code="INVALID_HARDWARE_PROFILE",
            )
        seen_pidx.add(pidx)
        hw_by_panel[palias] = hp_row
        sg_key = (
            _expect_int(hp_row.get("breakout_group"), "hardware_profile.reference.json", f"ports[{idx}].breakout_group"),
            _expect_int(hp_row.get("breakout_subgroup"), "hardware_profile.reference.json", f"ports[{idx}].breakout_subgroup"),
        )
        hw_by_subgroup.setdefault(sg_key, []).append(hp_row)

    # 5. Candidate paths & 1:1 device check + top-level table validation
    intent_devices = _expect_dict(intent_obj.get("devices"), "engineering_intent.json", "devices")
    intent_servers = _expect_dict(intent_obj.get("servers"), "engineering_intent.json", "servers")

    cand_paths_raw = bundle.get("candidate_paths")
    if not isinstance(cand_paths_raw, dict) or not cand_paths_raw:
        raise P0ImportError("bundle.json 缺少 candidate_paths 映射", file_ref="bundle.json", object_path="candidate_paths", code="MISSING_CANDIDATE_PATHS")
    cand_paths: dict[str, str] = {str(k): _to_posix_rel(str(v)) for k, v in cand_paths_raw.items()}

    if set(cand_paths.keys()) != set(intent_devices.keys()):
        raise P0ImportError(
            f"candidate_paths 设备集合 {sorted(cand_paths.keys())} 与 intent.devices {sorted(intent_devices.keys())} 不一致",
            file_ref="bundle.json",
            object_path="candidate_paths",
            code="DEVICE_SET_MISMATCH",
        )
    if len(set(cand_paths.values())) != len(cand_paths):
        raise P0ImportError("candidate_paths 存在多个逻辑设备指向同一候选文件路径", file_ref="bundle.json", object_path="candidate_paths", code="DUPLICATE_CANDIDATE_PATH")

    candidates_data: dict[str, dict[str, Any]] = {}
    candidate_sha_map: dict[str, str] = {}
    for dev_id, rel_cand in sorted(cand_paths.items()):
        if rel_cand not in resolved_files:
            raise P0ImportError(f"候选文件 {rel_cand} 未在 bundle.files 中声明", file_ref=rel_cand, code="UNDECLARED_CANDIDATE")
        cobj = _expect_dict(_load_strict_json(resolved_files[rel_cand], rel_cand), rel_cand, "$", code="INVALID_CANDIDATE")
        unknown_tbls = sorted(set(cobj.keys()) - ALLOWED_CANDIDATE_TABLES)
        if unknown_tbls:
            raise P0ImportError(
                f"候选配置 {dev_id} 包含未受控的顶层表: {unknown_tbls}",
                file_ref=rel_cand,
                object_path=unknown_tbls[0],
                code="UNSUPPORTED_CANDIDATE_TABLE",
            )
        # Pre-validate all tables & rows in candidate are dicts (catches malformed PORT rows early & deterministically)
        for tbl_k in sorted(cobj.keys()):
            _validate_candidate_table_dict(cobj, tbl_k, rel_cand)
        candidates_data[dev_id] = cobj
        candidate_sha_map[dev_id] = file_sha256(resolved_files[rel_cand])

    # 6. Verify mapping.json & all links (both ends a and z), ports, VLANs, /31 IPs, reciprocal BGP
    intent_links = _expect_dict(intent_obj.get("links"), "engineering_intent.json", "links")
    if _expect_list(mapping_obj.get("errors") or [], "mapping.json", "errors"):
        raise P0ImportError(f"mapping.json 包含错误: {mapping_obj['errors']}", file_ref="mapping.json", object_path="errors", code="MAPPING_HAS_ERRORS")
    for unres_field in ("unresolved_endpoints", "unresolved_switch_endpoints", "unresolved_external_endpoints"):
        if _expect_list(mapping_obj.get(unres_field) or [], "mapping.json", unres_field):
            raise P0ImportError(f"mapping.json 存在未解析端点 ({unres_field})", file_ref="mapping.json", object_path=unres_field, code="MAPPING_UNRESOLVED_ENDPOINTS")
    if mapping_obj.get("switch_config_ready") is not True:
        raise P0ImportError("mapping.json switch_config_ready 不为 true", file_ref="mapping.json", object_path="switch_config_ready", code="MAPPING_NOT_READY")

    mapping_rows = _expect_list(mapping_obj.get("rows"), "mapping.json", "rows")
    if len(mapping_rows) != len(intent_links):
        raise P0ImportError(
            f"接线数量不一致: mapping.rows={len(mapping_rows)} vs intent.links={len(intent_links)}",
            file_ref="mapping.json",
            object_path="rows",
            code="LINK_COUNT_MISMATCH",
        )

    row_by_id: dict[str, dict[str, Any]] = {}
    for r_idx, raw_r in enumerate(mapping_rows):
        r = _expect_dict(raw_r, "mapping.json", f"rows[{r_idx}]")
        cnum = _expect_int(r.get("cable_number"), "mapping.json", f"rows[{r_idx}].cable_number")
        lid_key = f"LNK-{cnum:04d}"
        if lid_key in row_by_id:
            raise P0ImportError(f"mapping.json 存在重复线号: {lid_key}", file_ref="mapping.json", object_path=f"rows[{r_idx}]", code="DUPLICATE_CABLE_NUMBER")
        row_by_id[lid_key] = r

    policies_pfc_map: dict[str, int] = {
        str(k): _expect_int(v, "engineering_intent.json", f"policies.{k}")
        for k, v in _expect_dict(intent_obj.get("policies"), "engineering_intent.json", "policies").items()
    }
    classify_set: set[str] = set(_expect_list(intent_obj.get("classify_profiles") or [], "engineering_intent.json", "classify_profiles"))
    adv_qos = _expect_dict(intent_obj.get("advanced_qos") or {}, "engineering_intent.json", "advanced_qos")
    design_speed = _expect_int(fabric_cfg.get("speed") or 400, "engineering_intent.json", "fabric.speed")

    seen_switch_ports: dict[tuple[str, str], str] = {}
    seen_switch_panels: dict[tuple[str, str], str] = {}
    seen_server_slots: dict[tuple[str, str], str] = {}
    server_conn_counts: dict[str, int] = {srv: 0 for srv in intent_servers}

    per_dev_port_meta: dict[str, list[dict[str, Any]]] = {d: [] for d in intent_devices}
    expected_vlan_members_by_dev: dict[str, dict[str, dict[str, str]]] = {d: {} for d in intent_devices}
    expected_interfaces_by_dev: dict[str, dict[str, dict[str, Any]]] = {d: {} for d in intent_devices}
    expected_bgp_by_dev: dict[str, dict[str, dict[str, str]]] = {d: {} for d in intent_devices}
    local_fabric_ips_by_dev: dict[str, set[str]] = {d: set() for d in intent_devices}
    seen_p2p_subnets: dict[str, str] = {}
    seen_p2p_ips: dict[str, str] = {}

    warnings: set[str] = set()
    ref_mode_diffs: list[dict[str, Any]] = []
    mapping_mode_conflicts: list[str] = []
    link_reports: list[dict[str, Any]] = []

    def _audit_switch_endpoint(
        lid: str,
        side_name: str,
        end_obj: dict[str, Any],
        m_node_id: Any,
        m_side_map_raw: Any,
        speed_gbps: int,
        link_kind: str,
    ) -> dict[str, Any]:
        m_side_map = _expect_dict(m_side_map_raw, "mapping.json", f"{lid}.{side_name}_mapping")
        dev_id = str(end_obj.get("device") or "")
        sonic_intf = str(end_obj.get("interface") or "")
        panel_port = str(end_obj.get("panel") or "")
        dev_cfg = _expect_dict(intent_devices[dev_id], "engineering_intent.json", f"devices.{dev_id}")

        m_sonic = m_side_map.get("child_interface") or m_side_map.get("parent_interface")
        m_panel = m_side_map.get("panel_port")
        if m_node_id != dev_id or m_sonic != sonic_intf or m_panel != panel_port:
            raise P0ImportError(
                f"链路 {lid}.{side_name} 意图与 mapping 端点不一致: intent=({dev_id},{panel_port},{sonic_intf}) vs mapping=({m_node_id},{m_panel},{m_sonic})",
                file_ref="mapping.json",
                object_path=f"{lid}.{side_name}",
                code="PORT_MAPPING_CONFLICT",
            )

        hp_entry = hw_by_panel.get(panel_port)
        if not hp_entry:
            raise P0ImportError(
                f"链路 {lid}.{side_name} 面板口 {panel_port!r} 不存在于参考硬件画像",
                file_ref="hardware_profile.reference.json",
                object_path=f"links.{lid}.{side_name}.panel",
                code="UNKNOWN_PANEL_PORT",
            )

        # Cross-verify mapping fields against hardware_profile.reference.json (R2 & R6)
        for m_fld, hp_fld in (
            ("physical_port_index", "physical_port_index"),
            ("breakout_group", "breakout_group"),
            ("breakout_subgroup", "breakout_subgroup"),
            ("subgroup_slot", "subgroup_slot"),
            ("parent_interface", "sonic_parent_interface"),
        ):
            if m_side_map.get(m_fld) != hp_entry.get(hp_fld):
                raise P0ImportError(
                    f"链路 {lid}.{side_name} mapping.{m_fld}={m_side_map.get(m_fld)!r} 与硬件画像 {hp_fld}={hp_entry.get(hp_fld)!r} 冲突",
                    file_ref="mapping.json",
                    object_path=f"{lid}.{side_name}.{m_fld}",
                    code="MAPPING_HARDWARE_PROFILE_MISMATCH",
                )

        hp_lanes = _expect_list(hp_entry.get("asic_lanes"), "hardware_profile.reference.json", f"{panel_port}.asic_lanes")
        approved_modes = [str(x) for x in _expect_list(hp_entry.get("profile_approved_modes") or [], "hardware_profile.reference.json", f"{panel_port}.profile_approved_modes")]
        tgt_brk = str(m_side_map.get("target_breakout_mode") or "")
        if not tgt_brk or tgt_brk in unverified_modes or tgt_brk not in approved_modes:
            raise P0ImportError(
                f"链路 {lid}.{side_name} 目标拆口模式 {tgt_brk!r} 未在硬件画像允许列表 {approved_modes} 内",
                file_ref="mapping.json",
                object_path=f"{lid}.{side_name}.target_breakout_mode",
                code="UNAPPROVED_BREAKOUT_MODE",
            )

        if speed_gbps == 400:
            if hp_entry.get("sonic_parent_interface") != sonic_intf or not tgt_brk.startswith("1x400G"):
                raise P0ImportError(
                    f"链路 {lid}.{side_name} 400G 端口映射错误: {panel_port} 应对应原生母口 {hp_entry.get('sonic_parent_interface')}",
                    file_ref="engineering_intent.json",
                    object_path=f"links.{lid}.{side_name}",
                    code="HARDWARE_PROFILE_PORT_MISMATCH",
                )
            expected_lanes_list = hp_lanes
        elif speed_gbps == 200:
            base_num = int(str(hp_entry["sonic_parent_interface"]).replace("Ethernet", ""))
            if sonic_intf == f"Ethernet{base_num}":
                expected_lanes_list = hp_lanes[:2]
            elif sonic_intf == f"Ethernet{base_num + 2}":
                expected_lanes_list = hp_lanes[2:4]
            else:
                raise P0ImportError(
                    f"链路 {lid}.{side_name} 200G 子口 {sonic_intf} 与母口 {hp_entry['sonic_parent_interface']} 不匹配",
                    file_ref="engineering_intent.json",
                    object_path=f"links.{lid}.{side_name}",
                    code="HARDWARE_PROFILE_PORT_MISMATCH",
                )
        else:
            raise P0ImportError(
                f"链路 {lid}.{side_name} 速率 {speed_gbps}G 超出当前允许的已验证速率集合",
                file_ref="engineering_intent.json",
                object_path=f"links.{lid}.speed_gbps",
                code="UNSUPPORTED_LINK_SPEED",
            )

        if m_side_map.get("asic_lanes") != expected_lanes_list:
            raise P0ImportError(
                f"链路 {lid}.{side_name} mapping.asic_lanes={m_side_map.get('asic_lanes')!r} 与硬件画像期望 {expected_lanes_list!r} 不一致",
                file_ref="mapping.json",
                object_path=f"{lid}.{side_name}.asic_lanes",
                code="MAPPING_LANE_MISMATCH",
            )

        pkey = (dev_id, sonic_intf)
        if pkey in seen_switch_ports:
            raise P0ImportError(
                f"交换机逻辑端口重复占用: {dev_id}:{sonic_intf} ({seen_switch_ports[pkey]} vs {lid})",
                file_ref="engineering_intent.json",
                object_path=f"links.{lid}.{side_name}",
                code="DUPLICATE_SWITCH_PORT",
            )
        seen_switch_ports[pkey] = lid

        if speed_gbps == 400:
            panel_key = (dev_id, panel_port)
            if panel_key in seen_switch_panels:
                raise P0ImportError(
                    f"交换机 400G 面板笼位重复占用: {dev_id}:{panel_port}",
                    file_ref="engineering_intent.json",
                    object_path=f"links.{lid}.{side_name}",
                    code="DUPLICATE_PANEL_CAGE",
                )
            seen_switch_panels[panel_key] = lid

        # Validate candidate PORT row strictly (alias, mandatory lanes, speed, index)
        c_rel = cand_paths[dev_id]
        c_ports = _validate_candidate_table_dict(candidates_data[dev_id], "PORT", c_rel)
        if sonic_intf not in c_ports:
            raise P0ImportError(
                f"候选配置 {dev_id} 缺少在用端口 {sonic_intf} (链路 {lid})",
                file_ref=c_rel,
                object_path=f"PORT.{sonic_intf}",
                code="MISSING_PORT_IN_CANDIDATE",
            )
        c_port_row = c_ports[sonic_intf]

        if c_port_row.get("alias") != panel_port:
            raise P0ImportError(
                f"候选配置 {dev_id}:{sonic_intf} 面板别名不匹配: 期望 {panel_port!r}，实际 {c_port_row.get('alias')!r}",
                file_ref=c_rel,
                object_path=f"PORT.{sonic_intf}.alias",
                code="CANDIDATE_PORT_ALIAS_MISMATCH",
            )

        expected_lanes_str = ",".join(str(x) for x in expected_lanes_list)
        raw_cand_lanes = c_port_row.get("lanes")
        if not isinstance(raw_cand_lanes, str) or not raw_cand_lanes.strip():
            raise P0ImportError(
                f"候选配置 {dev_id}:{sonic_intf} 缺少必填字段 lanes (期望 {expected_lanes_str!r})",
                file_ref=c_rel,
                object_path=f"PORT.{sonic_intf}.lanes",
                code="CANDIDATE_PORT_LANES_MISSING",
            )
        if raw_cand_lanes.strip() != expected_lanes_str:
            raise P0ImportError(
                f"候选配置 {dev_id}:{sonic_intf} lanes 不匹配: 期望 {expected_lanes_str!r}，实际 {raw_cand_lanes!r}",
                file_ref=c_rel,
                object_path=f"PORT.{sonic_intf}.lanes",
                code="CANDIDATE_PORT_LANES_MISMATCH",
            )

        expected_speed_mbps = str(speed_gbps * 1000)
        if str(c_port_row.get("speed") or "") != expected_speed_mbps:
            raise P0ImportError(
                f"候选配置 {dev_id}:{sonic_intf} 速率不匹配: 期望 {expected_speed_mbps!r}，实际 {c_port_row.get('speed')!r}",
                file_ref=c_rel,
                object_path=f"PORT.{sonic_intf}.speed",
                code="CANDIDATE_PORT_SPEED_MISMATCH",
            )

        if "index" in c_port_row:
            c_idx = _expect_int(c_port_row["index"], c_rel, f"PORT.{sonic_intf}.index")
            if c_idx != int(hp_entry["physical_port_index"]):
                raise P0ImportError(
                    f"候选配置 {dev_id}:{sonic_intf} index={c_idx} 与硬件画像 physical_port_index={hp_entry['physical_port_index']} 不一致",
                    file_ref=c_rel,
                    object_path=f"PORT.{sonic_intf}.index",
                    code="CANDIDATE_PORT_INDEX_MISMATCH",
                )
        if "subport" in c_port_row:
            c_sub = _expect_int(c_port_row["subport"], c_rel, f"PORT.{sonic_intf}.subport")
            if speed_gbps == 400 and c_sub != 0:
                raise P0ImportError(
                    f"候选配置 {dev_id}:{sonic_intf} 400G 原生端口 subport 应为 0，实际为 {c_sub}",
                    file_ref=c_rel,
                    object_path=f"PORT.{sonic_intf}.subport",
                    code="CANDIDATE_PORT_SUBPORT_MISMATCH",
                )

        resolved_pol = _resolve_expected_port_policy(dev_cfg, link_kind, end_obj)
        if resolved_pol not in policies_pfc_map and resolved_pol != "普通":
            raise P0ImportError(
                f"链路 {lid}.{side_name} 引用未定义 QoS 策略 {resolved_pol!r}",
                file_ref="engineering_intent.json",
                object_path=f"links.{lid}.{side_name}.policy",
                code="UNKNOWN_QOS_POLICY",
            )
        expected_pfc = str(policies_pfc_map[resolved_pol]) if resolved_pol in policies_pfc_map else "NONE"

        # R6: Compare hardware_profile.reference.json current_mode AND mapping.json current_breakout_mode!
        hp_cur_brk = str(hp_entry.get("current_mode") or "")
        map_cur_brk = str(m_side_map.get("current_breakout_mode") or "")
        source_conflict = bool(hp_cur_brk and map_cur_brk and hp_cur_brk != map_cur_brk)
        if source_conflict:
            mapping_mode_conflicts.append(
                f"{lid}.{side_name} ({dev_id}:{panel_port}): mapping.current_breakout_mode={map_cur_brk!r} vs hardware_profile.current_mode={hp_cur_brk!r}"
            )

        mode_diff = bool(hp_cur_brk and tgt_brk and hp_cur_brk != tgt_brk) or bool(map_cur_brk and tgt_brk and map_cur_brk != tgt_brk)
        if mode_diff:
            warnings.add("REFERENCE_MODE_DIFF")
            sg_key = (int(hp_entry["breakout_group"]), int(hp_entry["breakout_subgroup"]))
            paired_panels = [str(x.get("panel_alias")) for x in hw_by_subgroup.get(sg_key, [])]
            ref_mode_diffs.append(
                {
                    "link_id": lid,
                    "side": side_name,
                    "device_id": dev_id,
                    "panel_port": panel_port,
                    "sonic_port": sonic_intf,
                    "breakout_group": sg_key[0],
                    "breakout_subgroup": sg_key[1],
                    "subgroup_paired_panels": paired_panels,
                    "profile_reference_mode": hp_cur_brk,
                    "mapping_recorded_mode": map_cur_brk,
                    "reference_mode": hp_cur_brk,
                    "planned_mode": tgt_brk,
                    "mapping_vs_profile_conflict": source_conflict,
                    "action_required": "RESOLVE_ARTIFACT_CONFLICT" if source_conflict else "VERIFY_ON_SITE_BEFORE_BINDING",
                    "note": "参考画像与设计模式不同且实物未绑定；仅记录核实告警，严禁把参考画像当现场实测，严禁重排端口或自动拆口",
                }
            )

        meta = {
            "link_id": lid,
            "side": side_name,
            "kind": link_kind,
            "sonic_port": sonic_intf,
            "panel_port": panel_port,
            "speed_gbps": speed_gbps,
            "policy": resolved_pol,
            "expected_pfc": expected_pfc,
            "reference_mode_diff": mode_diff,
        }
        per_dev_port_meta[dev_id].append(meta)
        return {
            "device": dev_id,
            "role": dev_cfg.get("role"),
            "interface": sonic_intf,
            "panel": panel_port,
            "policy": resolved_pol,
            "expected_pfc": expected_pfc,
            "reference_mode_diff": mode_diff,
        }

    def _audit_server_endpoint(
        lid: str,
        side_name: str,
        end_obj: dict[str, Any],
        m_node_id: Any,
        m_side_map_raw: Any,
    ) -> dict[str, Any]:
        m_side_map = _expect_dict(m_side_map_raw, "mapping.json", f"{lid}.{side_name}_mapping")
        srv_id = str(end_obj.get("device") or "")
        nic_slot = str(end_obj.get("interface") or "")
        if m_node_id != srv_id or m_side_map.get("endpoint_node_id", srv_id) != srv_id:
            raise P0ImportError(
                f"链路 {lid}.{side_name} 服务器节点与 mapping 不一致: intent={srv_id} vs mapping={m_node_id}",
                file_ref="mapping.json",
                object_path=f"{lid}.{side_name}",
                code="SERVER_MAPPING_CONFLICT",
            )
        slot_num = m_side_map.get("logical_nic_port_slot")
        if slot_num is not None and f"NIC{slot_num}" != nic_slot:
            raise P0ImportError(
                f"链路 {lid}.{side_name} 服务器槽位不一致: intent={nic_slot} vs mapping=NIC{slot_num}",
                file_ref="mapping.json",
                object_path=f"{lid}.{side_name}.logical_nic_port_slot",
                code="SERVER_NIC_SLOT_MISMATCH",
            )
        skey = (srv_id, nic_slot)
        if skey in seen_server_slots:
            raise P0ImportError(
                f"服务器网卡槽位重复占用: {srv_id}:{nic_slot} ({seen_server_slots[skey]} vs {lid})",
                file_ref="engineering_intent.json",
                object_path=f"links.{lid}.{side_name}",
                code="DUPLICATE_SERVER_NIC",
            )
        seen_server_slots[skey] = lid
        server_conn_counts[srv_id] = server_conn_counts.get(srv_id, 0) + 1

        if end_obj.get("binding") == "NEEDS_REVIEW" or m_side_map.get("hardware_profile_status") == "PENDING_SERVER_NIC_PROFILE":
            warnings.add("SERVER_NIC_UNCONFIRMED")

        return {
            "device": srv_id,
            "role": "server",
            "interface": nic_slot,
            "nic_slot": nic_slot,
            "binding": end_obj.get("binding", "NEEDS_REVIEW"),
        }

    for lid in sorted(intent_links.keys()):
        lobj = _expect_dict(intent_links[lid], "engineering_intent.json", f"links.{lid}")
        m_row = row_by_id.get(lid)
        if not isinstance(m_row, dict):
            raise P0ImportError(f"链路 {lid} 在 mapping.json 中缺失对应行", file_ref="mapping.json", object_path=f"links.{lid}", code="MISSING_MAPPING_ROW")

        kind = str(lobj.get("kind") or "")
        speed_gbps = _expect_int(lobj.get("speed_gbps") or design_speed, "engineering_intent.json", f"links.{lid}.speed_gbps")
        if _expect_int(m_row.get("cable_bandwidth_gb") or speed_gbps, "mapping.json", f"{lid}.cable_bandwidth_gb") != speed_gbps:
            raise P0ImportError(f"链路 {lid} 速率与 mapping.cable_bandwidth_gb 不一致", file_ref="mapping.json", object_path=f"{lid}.cable_bandwidth_gb", code="LINK_SPEED_MISMATCH")

        a_side = _expect_dict(lobj.get("a"), "engineering_intent.json", f"links.{lid}.a")
        z_side = _expect_dict(lobj.get("z"), "engineering_intent.json", f"links.{lid}.z")
        a_dev = str(a_side.get("device") or "")
        z_dev = str(z_side.get("device") or "")

        for side_lbl, d_name in (("a", a_dev), ("z", z_dev)):
            if d_name not in intent_devices and d_name not in intent_servers:
                raise P0ImportError(
                    f"链路 {lid}.{side_lbl} 引用未知节点 {d_name!r}",
                    file_ref="engineering_intent.json",
                    object_path=f"links.{lid}.{side_lbl}.device",
                    code="UNKNOWN_DEVICE_REF",
                )

        a_report = (
            _audit_switch_endpoint(lid, "a", a_side, m_row.get("source_node_id"), m_row.get("source_mapping"), speed_gbps, kind)
            if a_dev in intent_devices
            else _audit_server_endpoint(lid, "a", a_side, m_row.get("source_node_id"), m_row.get("source_mapping"))
        )
        z_report = (
            _audit_switch_endpoint(lid, "z", z_side, m_row.get("target_node_id"), m_row.get("target_mapping"), speed_gbps, kind)
            if z_dev in intent_devices
            else _audit_server_endpoint(lid, "z", z_side, m_row.get("target_node_id"), m_row.get("target_mapping"))
        )

        vlan_info: dict[str, Any] | None = None
        bgp_info: dict[str, Any] | None = None

        if kind == "access":
            if not ((a_dev in intent_servers and z_dev in intent_devices) or (z_dev in intent_servers and a_dev in intent_devices)):
                raise P0ImportError(f"接入链路 {lid} 必须一端为服务器、一端为交换机", file_ref="engineering_intent.json", object_path=f"links.{lid}", code="INVALID_ACCESS_ENDPOINTS")
            srv_id = a_dev if a_dev in intent_servers else z_dev
            sw_rep = z_report if z_dev in intent_devices else a_report
            sw_id, sw_port = sw_rep["device"], sw_rep["interface"]
            srv_obj = _expect_dict(intent_servers[srv_id], "engineering_intent.json", f"servers.{srv_id}")
            vlan_id = _expect_int(srv_obj.get("vlan"), "engineering_intent.json", f"servers.{srv_id}.vlan")
            vlan_key = f"Vlan{vlan_id}"
            vm_key = f"{vlan_key}|{sw_port}"
            expected_vlan_members_by_dev[sw_id][vm_key] = {"tagging_mode": "untagged"}
            vlan_info = {"vlan_id": vlan_id, "vlan_name": vlan_key, "tagging_mode": "untagged"}

        elif kind == "fabric":
            if not (a_dev in intent_devices and z_dev in intent_devices) or a_dev == z_dev:
                raise P0ImportError(f"互联链路 {lid} 两端必须为两台不同交换机", file_ref="engineering_intent.json", object_path=f"links.{lid}", code="INVALID_FABRIC_ENDPOINTS")
            bgp_cfg = _expect_dict(lobj.get("bgp"), "engineering_intent.json", f"links.{lid}.bgp", code="MISSING_FABRIC_BGP")
            a_ip_if = _parse_ipv4_interface(bgp_cfg.get("a_ip"), "engineering_intent.json", f"links.{lid}.bgp.a_ip")
            z_ip_if = _parse_ipv4_interface(bgp_cfg.get("z_ip"), "engineering_intent.json", f"links.{lid}.bgp.z_ip")
            if a_ip_if.network.prefixlen != 31 or z_ip_if.network.prefixlen != 31 or a_ip_if.network != z_ip_if.network or a_ip_if.ip == z_ip_if.ip:
                raise P0ImportError(
                    f"互联链路 {lid} IP 不是合法的一对 /31 点对点地址: {a_ip_if} <-> {z_ip_if}",
                    file_ref="engineering_intent.json",
                    object_path=f"links.{lid}.bgp",
                    code="INVALID_FABRIC_P2P_SUBNET",
                )
            if pool_net is not None and not a_ip_if.network.subnet_of(pool_net):
                raise P0ImportError(
                    f"互联链路 {lid} 子网 {a_ip_if.network} 超出规划地址池 {pool_net}",
                    file_ref="engineering_intent.json",
                    object_path=f"links.{lid}.bgp",
                    code="FABRIC_SUBNET_OUTSIDE_POOL",
                )
            net_str = str(a_ip_if.network)
            if net_str in seen_p2p_subnets:
                raise P0ImportError(
                    f"互联 /31 子网重复冲突: {net_str} ({seen_p2p_subnets[net_str]} vs {lid})",
                    file_ref="engineering_intent.json",
                    object_path=f"links.{lid}.bgp",
                    code="DUPLICATE_FABRIC_SUBNET",
                )
            seen_p2p_subnets[net_str] = lid

            for ip_s in (str(a_ip_if.ip), str(z_ip_if.ip)):
                if ip_s in seen_p2p_ips:
                    raise P0ImportError(f"互联 IP 地址重复冲突: {ip_s}", file_ref="engineering_intent.json", object_path=f"links.{lid}.bgp", code="DUPLICATE_FABRIC_IP")
                seen_p2p_ips[ip_s] = lid

            admin_st = str(bgp_cfg.get("admin_status") or "up")
            for own_dev, own_port, own_if, peer_dev, peer_if in (
                (a_dev, a_report["interface"], a_ip_if, z_dev, z_ip_if),
                (z_dev, z_report["interface"], z_ip_if, a_dev, a_ip_if),
            ):
                expected_interfaces_by_dev[own_dev][own_port] = {}
                expected_interfaces_by_dev[own_dev][f"{own_port}|{own_if.with_prefixlen}"] = {}
                local_fabric_ips_by_dev[own_dev].add(str(own_if.ip))

                nbr_key = f"default|{peer_if.ip}"
                if nbr_key in expected_bgp_by_dev[own_dev]:
                    raise P0ImportError(f"设备 {own_dev} 存在重复 BGP 邻居地址 {nbr_key}", file_ref="engineering_intent.json", object_path=f"links.{lid}.bgp", code="DUPLICATE_BGP_PEER")
                own_asn = str(intent_devices[own_dev]["asn"])
                peer_asn = str(intent_devices[peer_dev]["asn"])
                expected_bgp_by_dev[own_dev][nbr_key] = {
                    "link_id": lid,
                    "local_addr": str(own_if.ip),
                    "peer_addr": str(peer_if.ip),
                    "peer_device": peer_dev,
                    "peer_asn": peer_asn,
                    "peer_type": "internal" if own_asn == peer_asn else "external",
                    "admin_status": admin_st,
                }

            bgp_info = {
                "subnet": net_str,
                "a_ip": a_ip_if.with_prefixlen,
                "z_ip": z_ip_if.with_prefixlen,
                "a_asn": intent_devices[a_dev]["asn"],
                "z_asn": intent_devices[z_dev]["asn"],
                "admin_status": admin_st,
            }
        else:
            raise P0ImportError(f"未知链路类型: {lid}.kind={kind!r}", file_ref="engineering_intent.json", object_path=f"links.{lid}.kind", code="UNKNOWN_LINK_KIND")

        link_reports.append(
            {
                "link_id": lid,
                "kind": kind,
                "speed_gbps": speed_gbps,
                "a": a_report,
                "z": z_report,
                "vlan": vlan_info,
                "bgp": bgp_info,
                "check": "PASS",
            }
        )

    # R6: If mapping.json and hardware_profile.reference.json conflicted on current_breakout_mode, fail while preserving all reference_mode_diffs!
    if mapping_mode_conflicts:
        raise P0ImportError(
            "mapping.json 与 hardware_profile.reference.json 拆口模式记录矛盾: " + "; ".join(mapping_mode_conflicts[:4]),
            file_ref="mapping.json",
            object_path="rows[].current_breakout_mode",
            code="MAPPING_PROFILE_BREAKOUT_CONFLICT",
            reference_mode_diffs=ref_mode_diffs,
        )

    # Verify server connection counts match intent.servers[srv].connections
    for srv_id, raw_scfg in sorted(intent_servers.items()):
        scfg = _expect_dict(raw_scfg, "engineering_intent.json", f"servers.{srv_id}")
        if server_conn_counts.get(srv_id, 0) != int(scfg["connections"]):
            raise P0ImportError(
                f"服务器 {srv_id} 实际接入链路数 {server_conn_counts.get(srv_id, 0)} 与声明 connections={scfg['connections']} 不一致",
                file_ref="engineering_intent.json",
                object_path=f"servers.{srv_id}.connections",
                code="SERVER_CONNECTION_COUNT_MISMATCH",
            )

    if _expect_int(mapping_obj.get("endpoint_hardware_profile_pending") or 0, "mapping.json", "endpoint_hardware_profile_pending") > 0:
        warnings.add("SERVER_NIC_UNCONFIRMED")

    # 7. Per-device bidirectional ConfigDB audit (PORT, VLAN/VLAN_MEMBER, INTERFACE, BGP/AF, QoS graph, Protected fields)
    pfc_ports_by_prio: dict[str, list[str]] = {}
    all_used_vlans: set[int] = set()
    total_bgp_neighbors = 0
    devices_report: list[dict[str, Any]] = []

    for dev_id in sorted(intent_devices.keys()):
        d_cfg = _expect_dict(intent_devices[dev_id], "engineering_intent.json", f"devices.{dev_id}")
        c_obj = candidates_data[dev_id]
        c_rel_path = cand_paths[dev_id]
        active_metas = sorted(per_dev_port_meta[dev_id], key=lambda x: int(x["sonic_port"].replace("Ethernet", "")))
        active_port_set = {m["sonic_port"] for m in active_metas}

        # 7a) PORT bidirectional set equality
        cand_port_tbl = _validate_candidate_table_dict(c_obj, "PORT", c_rel_path)
        if set(cand_port_tbl.keys()) != active_port_set:
            raise P0ImportError(
                f"候选配置 {dev_id} PORT 表集合 {sorted(cand_port_tbl.keys())} 与意图在用端口 {sorted(active_port_set)} 不一致",
                file_ref=c_rel_path,
                object_path="PORT",
                code="CANDIDATE_PORT_SET_MISMATCH",
            )

        # 7b) VLAN & VLAN_MEMBER bidirectional set & value equality (catches extra_vlan on L3 ports!)
        exp_vm = expected_vlan_members_by_dev[dev_id]
        exp_vlans: dict[str, dict[str, str]] = {}
        for vm_k in exp_vm.keys():
            v_name = vm_k.split("|", 1)[0]
            vid_str = v_name.replace("Vlan", "")
            exp_vlans[v_name] = {"vlanid": vid_str}
            all_used_vlans.add(int(vid_str))

        act_vlans = _validate_candidate_table_dict(c_obj, "VLAN", c_rel_path)
        act_vm = _validate_candidate_table_dict(c_obj, "VLAN_MEMBER", c_rel_path)
        if act_vlans != exp_vlans:
            raise P0ImportError(
                f"候选配置 {dev_id} VLAN 表与意图不一致: 期望 {exp_vlans}，实际 {act_vlans}",
                file_ref=c_rel_path,
                object_path="VLAN",
                code="CANDIDATE_VLAN_MISMATCH",
            )
        if act_vm != exp_vm:
            raise P0ImportError(
                f"候选配置 {dev_id} VLAN_MEMBER 表与意图不一致: 期望 {exp_vm}，实际 {act_vm}",
                file_ref=c_rel_path,
                object_path="VLAN_MEMBER",
                code="CANDIDATE_VLAN_MEMBER_MISMATCH",
            )

        # 7c) INTERFACE bidirectional set & value equality (catches extra_ip!)
        exp_intf = expected_interfaces_by_dev[dev_id]
        act_intf = _validate_candidate_table_dict(c_obj, "INTERFACE", c_rel_path)
        if act_intf != exp_intf:
            raise P0ImportError(
                f"候选配置 {dev_id} INTERFACE 表与意图不一致: 期望 {sorted(exp_intf.keys())}，实际 {sorted(act_intf.keys())}",
                file_ref=c_rel_path,
                object_path="INTERFACE",
                code="CANDIDATE_INTERFACE_MISMATCH",
            )

        # 7d) BGP_GLOBALS, BGP_GLOBALS_AF, BGP_NEIGHBOR, BGP_NEIGHBOR_AF bidirectional checks (catches extra_af!)
        exp_bgp = expected_bgp_by_dev[dev_id]
        act_bgp_glob = _validate_candidate_table_dict(c_obj, "BGP_GLOBALS", c_rel_path)
        act_bgp_glob_af = _validate_candidate_table_dict(c_obj, "BGP_GLOBALS_AF", c_rel_path)
        act_nbrs = _validate_candidate_table_dict(c_obj, "BGP_NEIGHBOR", c_rel_path)
        act_nbr_af = _validate_candidate_table_dict(c_obj, "BGP_NEIGHBOR_AF", c_rel_path)

        if exp_bgp:
            if set(act_bgp_glob.keys()) != {"default"}:
                raise P0ImportError(f"候选配置 {dev_id} BGP_GLOBALS 必须且仅包含 default 实例", file_ref=c_rel_path, object_path="BGP_GLOBALS", code="CANDIDATE_BGP_GLOBALS_MISMATCH")
            bgp_def = act_bgp_glob["default"]
            if str(bgp_def.get("local_asn") or "") != str(d_cfg["asn"]):
                raise P0ImportError(
                    f"候选配置 {dev_id} BGP_GLOBALS.default.local_asn={bgp_def.get('local_asn')!r} 与意图 ASN {d_cfg['asn']} 不一致",
                    file_ref=c_rel_path,
                    object_path="BGP_GLOBALS.default.local_asn",
                    code="CANDIDATE_ASN_MISMATCH",
                )
            rid = str(bgp_def.get("router_id") or "")
            if rid not in local_fabric_ips_by_dev[dev_id]:
                raise P0ImportError(
                    f"候选配置 {dev_id} BGP router_id={rid!r} 不在该设备本地互联地址集合 {sorted(local_fabric_ips_by_dev[dev_id])} 内",
                    file_ref=c_rel_path,
                    object_path="BGP_GLOBALS.default.router_id",
                    code="CANDIDATE_ROUTER_ID_MISMATCH",
                )
            if act_bgp_glob_af != {"default|ipv4-unicast": {}}:
                raise P0ImportError(f"候选配置 {dev_id} BGP_GLOBALS_AF 与期望不一致", file_ref=c_rel_path, object_path="BGP_GLOBALS_AF", code="CANDIDATE_BGP_GLOBALS_AF_MISMATCH")
        else:
            if act_bgp_glob or act_bgp_glob_af:
                raise P0ImportError(f"候选配置 {dev_id} 无互联 BGP 链路却存在 BGP_GLOBALS", file_ref=c_rel_path, object_path="BGP_GLOBALS", code="UNEXPECTED_BGP_GLOBALS")

        if set(act_nbrs.keys()) != set(exp_bgp.keys()):
            raise P0ImportError(
                f"候选配置 {dev_id} BGP_NEIGHBOR 集合 {sorted(act_nbrs.keys())} 与互联拓扑期望 {sorted(exp_bgp.keys())} 不一致",
                file_ref=c_rel_path,
                object_path="BGP_NEIGHBOR",
                code="CANDIDATE_BGP_NEIGHBOR_MISMATCH",
            )
        exp_nbr_af_map: dict[str, dict[str, str]] = {}
        for nbr_key, exp_n in sorted(exp_bgp.items()):
            nrow = act_nbrs[nbr_key]
            exp_nrow = {
                "asn": exp_n["peer_asn"],
                "peer_type": exp_n["peer_type"],
                "local_addr": exp_n["local_addr"],
                "admin_status": exp_n["admin_status"],
            }
            if {str(k): str(v) for k, v in nrow.items()} != exp_nrow:
                raise P0ImportError(
                    f"候选配置 {dev_id} BGP_NEIGHBOR[{nbr_key}] 参数不匹配: 实际={nrow} vs 期望={exp_nrow}",
                    file_ref=c_rel_path,
                    object_path=f"BGP_NEIGHBOR.{nbr_key}",
                    code="CANDIDATE_BGP_PARAM_MISMATCH",
                )
            exp_nbr_af_map[f"{nbr_key}|ipv4-unicast"] = {"admin_status": exp_n["admin_status"]}

        if act_nbr_af != exp_nbr_af_map:
            raise P0ImportError(
                f"候选配置 {dev_id} BGP_NEIGHBOR_AF 与期望不一致: 期望 {sorted(exp_nbr_af_map.keys())}，实际 {sorted(act_nbr_af.keys())}",
                file_ref=c_rel_path,
                object_path="BGP_NEIGHBOR_AF",
                code="CANDIDATE_BGP_AF_MISMATCH",
            )
        total_bgp_neighbors += len(act_nbrs)

        # 7e) R3: Policy-graph-driven QoS verification (all 9 QoS tables & cross-references)
        dev_port_pfc = _audit_device_qos_from_policy_graph(
            dev_id=dev_id,
            c_obj=c_obj,
            c_rel_path=c_rel_path,
            active_metas=active_metas,
            policies_pfc_map=policies_pfc_map,
            classify_set=classify_set,
            adv_qos=adv_qos,
        )
        for p_name, prio_val in dev_port_pfc.items():
            if prio_val != "NONE":
                pfc_ports_by_prio.setdefault(prio_val, []).append(f"{dev_id}:{p_name}")

        # 7f) Ownership Policy & Protected Fields audit
        protected_findings: list[dict[str, Any]] = []
        for sec_tbl in sorted(c_obj.keys()):
            if sec_tbl in ALWAYS_PROTECTED_TABLES:
                protected_findings.append(
                    {
                        "table": sec_tbl,
                        "key": "*",
                        "candidate_value": "<REDACTED_PROTECTED_TABLE>",
                        "ownership": "STRICTLY_PROTECTED_BLOCK",
                        "action": "HOLD_AND_BLOCK_UNLESS_SEPARATE_ADMIN_TASK",
                    }
                )
        dm_tbl = _validate_candidate_table_dict(c_obj, "DEVICE_METADATA", c_rel_path)
        dm_local = dm_tbl.get("localhost") or {}
        for dm_field, dm_val in sorted(dm_local.items()):
            if dm_field == "hostname" and (not isinstance(dm_val, str) or dm_val != dev_id):
                raise P0ImportError(
                    f"候选配置 {dev_id} DEVICE_METADATA.localhost.hostname={dm_val!r} 与逻辑设备 ID {dev_id!r} 不一致",
                    file_ref=c_rel_path,
                    object_path="DEVICE_METADATA.localhost.hostname",
                    code="CANDIDATE_HOSTNAME_MISMATCH",
                )
            protected_findings.append(
                {
                    "table": "DEVICE_METADATA",
                    "key": f"localhost.{dm_field}",
                    "candidate_value": dm_val,
                    "ownership": "DEFAULT_PROTECTED_SEPARATE_APPROVAL" if dm_field == "hostname" else "STRICTLY_PROTECTED_BLOCK",
                    "action": "EXCLUDED_FROM_DEFAULT_PATCH_REQUIRES_EXPLICIT_HOSTNAME_APPROVAL",
                }
            )

        policy_diffs: list[dict[str, Any]] = []
        if d_cfg.get("access_policy") != "继承" or d_cfg.get("fabric_policy") != "继承":
            overridden_ports = [m["sonic_port"] for m in active_metas if m["policy"] != d_cfg.get("policy")]
            inherited_ports = [m["sonic_port"] for m in active_metas if m["policy"] == d_cfg.get("policy")]
            policy_diffs.append(
                {
                    "device_default_policy": d_cfg.get("policy"),
                    "access_policy_override": d_cfg.get("access_policy"),
                    "fabric_policy_override": d_cfg.get("fabric_policy"),
                    "overridden_policy_ports": overridden_ports,
                    "default_policy_ports": inherited_ports,
                }
            )

        dev_ref_diffs = [x for x in ref_mode_diffs if x["device_id"] == dev_id]
        devices_report.append(
            {
                "device_id": dev_id,
                "role": d_cfg.get("role"),
                "asn": d_cfg.get("asn"),
                "candidate_path": c_rel_path,
                "candidate_sha256": candidate_sha_map[dev_id],
                "switch_port_count": len(active_metas),
                "ports": [
                    {
                        "interface": m["sonic_port"],
                        "panel": m["panel_port"],
                        "kind": m["kind"],
                        "link_id": m["link_id"],
                        "policy": m["policy"],
                        "pfc_priority": dev_port_pfc[m["sonic_port"]],
                        "reference_mode_diff": m["reference_mode_diff"],
                    }
                    for m in active_metas
                ],
                "bgp_neighbors": sorted(exp_bgp.values(), key=lambda x: x["link_id"]),
                "protected_fields": protected_findings,
                "policy_diffs": policy_diffs,
                "reference_mode_diff_count": len(dev_ref_diffs),
            }
        )

    access_cnt = sum(1 for l in link_reports if l["kind"] == "access")
    fabric_cnt = sum(1 for l in link_reports if l["kind"] == "fabric")
    switch_cnt = sum(1 for d in intent_devices.values() if isinstance(d, dict) and d.get("role") in ("leaf", "spine", "core", "switch"))

    blockers: list[str] = []
    if artifact_kind == "OFFLINE_REVIEW":
        blockers.append("OFFLINE_REVIEW")
    if not bundle.get("inventory_bound"):
        blockers.append("NO_PHYSICAL_BINDINGS")
    blockers.append("NO_LIVE_BASELINES")

    warning_order = ["SERVER_NIC_UNCONFIRMED", "REFERENCE_MODE_DIFF"]
    ordered_warnings = [w for w in warning_order if w in warnings] + sorted(warnings - set(warning_order))

    # Normalize evidence_ref to POSIX relative path across Windows & Linux
    ev_ref = "out/import_report.json"
    if out_path is not None:
        ws_root = Path(__file__).resolve().parents[1]
        try:
            ev_ref = out_path.resolve().relative_to(ws_root.resolve()).as_posix()
        except ValueError:
            ev_ref = f"{out_path.parent.name}/{out_path.name}" if out_path.parent.name else out_path.name

    sorted_pfc_by_prio = {k: pfc_ports_by_prio[k] for k in sorted(pfc_ports_by_prio.keys(), key=lambda x: int(x))}
    pfc_counts_by_prio = {k: len(v) for k, v in sorted_pfc_by_prio.items()}
    vlan_label = ",".join(str(v) for v in sorted(all_used_vlans)) if all_used_vlans else "none"
    prio_label = ",".join(f"pfc{k}:{cnt}" for k, cnt in pfc_counts_by_prio.items()) if pfc_counts_by_prio else "none"

    evidence = [
        {"check_id": "G01", "subject": "bundle_manifest_schema_workbook_projection_and_digests", "status": "PASS", "evidence_ref": ev_ref},
        {"check_id": "G02", "subject": f"topology_{switch_cnt}sw_{len(intent_servers)}srv_{len(seen_switch_ports)}ports", "status": "PASS", "evidence_ref": ev_ref},
        {"check_id": "G03", "subject": f"endpoints_vlans({vlan_label})_p2p31({len(seen_p2p_subnets)})_bgp({total_bgp_neighbors})", "status": "PASS", "evidence_ref": ev_ref},
        {"check_id": "G04", "subject": f"qos_policy_graph({prio_label})_and_protected_metadata", "status": "PASS", "evidence_ref": ev_ref},
        {"check_id": "G06", "subject": f"reference_breakout_diffs({len(ref_mode_diffs)})_without_live_guess", "status": "PASS", "evidence_ref": ev_ref},
    ]

    return {
        "contract_version": "3.0-p0.1",
        "run_id": run_id,
        "project_id": project_id,
        "revision": revision,
        "bundle_sha256": bundle_raw_sha256,
        "intent_sha256": actual_intent_sha,
        "mapping_sha256": actual_mapping_sha,
        "profile_sha256": actual_profile_sha,
        "design_check": "PASS",
        "preflight": "BLOCKED",
        "deployable": False,
        "counts": {
            "switches": switch_cnt,
            "servers": len(intent_servers),
            "access_links": access_cnt,
            "fabric_links": fabric_cnt,
            "switch_ports": len(seen_switch_ports),
            "bgp_neighbors": total_bgp_neighbors,
            "pfc_by_priority": pfc_counts_by_prio,
            "pfc_5_ports": pfc_counts_by_prio.get("5", 0),
            "pfc_3_ports": pfc_counts_by_prio.get("3", 0),
        },
        "pfc_summary": {
            "by_priority": sorted_pfc_by_prio,
            "pfc_5_ports": sorted_pfc_by_prio.get("5", []),
            "pfc_3_ports": sorted_pfc_by_prio.get("3", []),
        },
        "reference_mode_diffs": ref_mode_diffs,
        "blockers": blockers,
        "warnings": ordered_warnings,
        "devices": devices_report,
        "links": link_reports,
        "evidence": evidence,
    }


def _build_fail_report(sdir: Path, run_id: str, exc: P0ImportError) -> dict[str, Any]:
    bpath = sdir / "bundle.json"
    bsha = file_sha256(bpath) if bpath.is_file() else ""
    err_entry: dict[str, str] = {
        "code": exc.code,
        "file": exc.file_ref,
        "reason": exc.message,
    }
    if exc.object_path:
        err_entry["object_path"] = exc.object_path
    return {
        "contract_version": "3.0-p0.1",
        "run_id": run_id,
        "project_id": "",
        "revision": 0,
        "bundle_sha256": bsha,
        "intent_sha256": "",
        "design_check": "FAIL",
        "preflight": "BLOCKED",
        "deployable": False,
        "counts": {
            "switches": 0,
            "servers": 0,
            "access_links": 0,
            "fabric_links": 0,
            "switch_ports": 0,
            "bgp_neighbors": 0,
            "pfc_by_priority": {},
        },
        "reference_mode_diffs": exc.reference_mode_diffs,
        "blockers": ["DESIGN_CHECK_FAILED", exc.code],
        "warnings": ["REFERENCE_MODE_DIFF"] if exc.reference_mode_diffs else [],
        "errors": [err_entry],
        "devices": [],
        "links": [],
        "evidence": [],
    }


def audit_offline_bundle(
    sample_dir: str | Path,
    *,
    output_report_path: str | Path | None = None,
) -> dict[str, Any]:
    """Safe report-returning entry point per 02_CONTRACT.md Section 3 & R4:
    Never leaves a stale PASS report on disk when an import fails or encounters malformed input.
    """
    sdir = Path(sample_dir)
    out_p = Path(output_report_path) if output_report_path else None
    run_id = _new_run_id()
    write_allowed = True

    try:
        report = _run_offline_validation_core(sdir, out_p, run_id)
    except P0ImportError as exc:
        if exc.code == "OUTPUT_INSIDE_INPUT_DIR":
            write_allowed = False
        report = _build_fail_report(sdir, run_id, exc)
    except Exception as exc:
        wrapped = P0ImportError(
            f"未预期的结构或类型异常 ({type(exc).__name__}): {exc}",
            file_ref="bundle.json",
            code="MALFORMED_INPUT_STRUCTURE",
        )
        report = _build_fail_report(sdir, run_id, wrapped)

    if out_p is not None and write_allowed:
        _atomic_write_json(out_p, report)
    return report


def run_offline_import(
    sample_dir: str | Path,
    *,
    output_report_path: str | Path | None = None,
    strict: bool = True,
) -> dict[str, Any]:
    """Run offline import; atomically writes report (including FAIL) when output_report_path is set."""
    sdir = Path(sample_dir)
    out_p = Path(output_report_path) if output_report_path else None
    run_id = _new_run_id()
    try:
        rep = _run_offline_validation_core(sdir, out_p, run_id)
        if out_p is not None:
            _atomic_write_json(out_p, rep)
        return rep
    except P0ImportError as exc:
        fail_rep = _build_fail_report(sdir, run_id, exc)
        if out_p is not None and exc.code != "OUTPUT_INSIDE_INPUT_DIR":
            _atomic_write_json(out_p, fail_rep)
        if strict:
            raise
        return fail_rep
    except Exception as exc:
        wrapped = P0ImportError(
            f"未预期的结构或类型异常 ({type(exc).__name__}): {exc}",
            file_ref="bundle.json",
            code="MALFORMED_INPUT_STRUCTURE",
        )
        fail_rep = _build_fail_report(sdir, run_id, wrapped)
        if out_p is not None:
            _atomic_write_json(out_p, fail_rep)
        if strict:
            raise wrapped from exc
        return fail_rep


def main() -> int:
    import argparse

    default_local_sample = Path(__file__).resolve().parents[1] / "data" / "sample"
    fallback_sample = (
        default_local_sample
        if default_local_sample.is_dir()
        else Path("/opt/aidc/handoff_packages/AIDC_V3_Architecture_20261217/sample")
    )
    parser = argparse.ArgumentParser(description="AIDC V3.0 P0-A Offline Bundle Importer & Consistency Auditor")
    parser.add_argument(
        "--sample-dir",
        default=os.environ.get("AIDC_V3_SAMPLE_DIR", str(fallback_sample)),
        help="Path to V3.0 sample directory containing bundle.json",
    )
    parser.add_argument(
        "--out",
        default=str(Path(__file__).resolve().parents[1] / "out" / "import_report.json"),
        help="Output path for import_report.json",
    )
    args = parser.parse_args()
    rep = audit_offline_bundle(args.sample_dir, output_report_path=args.out)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    return 0 if rep["design_check"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
