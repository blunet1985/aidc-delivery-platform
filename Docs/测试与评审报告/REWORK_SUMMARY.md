# AIDC V3.0 P0-A 代码评审返工说明（R1–R6 逐项闭环）

- **原始便携包基线**：`AIDC_Full_Project_Portable_20261218.zip` (`SHA256: 5cc6c58c2dacc5af116710e456523d3928a41c73de0acdafc961e60486179d12`，保持原样未改动)
- **返工环境边界**：独立副本离线开发，未修改 Codex 的 `review_cases.py` / `check_compatibility.py` / `fixtures/` 任何一行代码或断言预期；返工过程未访问交换机、未连接 NetBox、未启用写入口；包内零真实凭据、零真实审批缓存。

## 1. R1–R6 修复对照表

| 评审项 | 根因定位 | 修复实现（零特判、零硬编码） | 回归结果 |
|---|---|---|---|
| **R1** 跨版本工程表与配置混装 | 仅比对了 XLSX 与 `engineering.json` 单元格相等及项目名，未做九表到 `engineering_intent.json` 的语义投影核对 | `_verify_workbook_to_intent_projection()` 按稳定主键校验九张业务表表头、唯一性、`_source` 基底、`overrides` 回写值，并重建 `devices`、`servers`、`links`（端点/速率/IP/BGP）、`policies`、`classify_profiles`、`advanced_qos` 投影与意图双向比对，绝不重分配端口 | `mixed_vlan`、`intent_qos` 均精准拦截 `FAIL` |
| **R2** 端口/VLAN/IP/邻居族缺反向差集 | 未核对 `PORT.alias`、在缺 `lanes` 时跳过条件，且未校验 `VLAN_MEMBER`、`INTERFACE`、`BGP_NEIGHBOR_AF` 反向多余项及 `mapping.asic_lanes` | 强制核对 `PORT.alias == panel_port`、必填 `PORT.lanes`、`mapping` 物理属性与硬件画像逐项一致；对候选中 17 张受管表做期望与实际的双向差集和字段级校验 | `alias`、`lanes_missing`、`extra_vlan`、`extra_ip`、`extra_af`、`mapping_lane` 全部 `FAIL` |
| **R3** 按策略名猜测高级 QoS 误拒且漏检 | 按 `"无损 B"` 硬编码判断高级表，且未核对队列/PG/调度器/WRED/DSCP/PFC-WD 对象引用与阈值 | `_audit_device_qos_from_policy_graph()` 完全从 `policies`、`classify_profiles`、`advanced_qos` 推导期望的 9 张 QoS 表与跨表引用；通用输出 `pfc_by_priority` 及动态证据主题 | `B_only_PFC`、`A_class_only`、`changed_priority`、`changed_vlan`、`A_only_PFC` 全部 `PASS`；`wred`、`qref`、`pg`、`wd`、`qos_map` 全部 `FAIL` |
| **R4** 异常输入抛错残留上一轮 `PASS` | `IPv4Interface` 与嵌套表行访问未做结构类型防护，`audit_offline_bundle` 仅捕获 `P0ImportError` 且非原子写盘 | 预校验所有嵌套表/行类型与 IPv4 语法，所有异常统一转为带 `file`、`object_path`、`code` 的 `FAIL` 报告，绑定唯一 `run_id` 并以临时文件 `os.replace` 原子覆盖目标路径；禁止输出写入输入目录；路径统一输出 POSIX 相对路径 | `bad_ip` (`INVALID_IP_ADDRESS`)、`invalid_row` (`INVALID_CANDIDATE_ROW_TYPE`) 全部原子覆盖为 `FAIL`（零 `old_PASS`） |
| **R5** 一键自测覆盖工作目录审批状态 | V2.5 模块在导入期绑定固定 `RUNTIME_DIR`，单测直接写入工作区 `runtime_state/` | V2.5 改为动态解析 `AIDC_RUNTIME_DIR` / `AIDC_RUNS_DIR`，单测与 `run_all_local_checks.py` 全程注入 `TemporaryDirectory`；自测前后对 `runtime_state/` 与 `runs/` 做存在性与 SHA256 快照断言，动态汇总实际测试数 | 预置 `pending_approval.json` 哨兵与空 `ztp_registry.json` 自测前后 SHA256 100% 不变 |
| **R6** 映射覆盖参考画像差异 & `fabric` 规模漏检 | `m_side_map.get(...) or hp_entry.get(...)` 掩盖了映射与画像冲突；未校验 `fabric.leaf` 等规模字段 | 独立核对 `mapping.current_breakout_mode` 与 `hardware_profile.current_mode`（冲突时保留全部 8 条 `reference_mode_diffs` 并返回 `MAPPING_PROFILE_BREAKOUT_CONFLICT`）；`_verify_fabric_shape_and_pool()` 校验 `arch/pods/leaf/spine/epcount/epLinks/uplinks/pool` | `mapping_mode` (`FAIL`, `reference_diffs=8`)、`shape` (`FAIL`, `FABRIC_SHAPE_MISMATCH`) 全部通过 |

## 2. 已知限制与后续阶段工作（不冒充生产多机交付能力）

1. **P0-A 范围边界**：当前 `offline_importer.py` 仅完成设计包离线一致性审查（`preflight="BLOCKED"`, `deployable=false`），不含现场实物身份绑定、真实设备快照回采、三层补丁/执行计划生成或设备下发。
2. **旧 V2.5（`02`）及 `03`、`04` 目录说明**：
   - `02_v2_5_delivery_platform` 现已在离线便携模式下从后端禁用扫描与真机写接口（默认返回 `403 OFFLINE_MODE_LIVE_DEVICE_DISABLED`），其旧执行器的零项巡检、LLDP 自证、末批失败状态归并及无写前 SQLite 持久化问题留待 **P0-C (`G07–G16`)** 独立重构验收；
   - `03_sonic_change_automation` 的 38 项单测仅针对早期镜像升级/GRUB 模拟，不代表 V3.0 配置交付的 SQLite 事务能力；
   - `04_sonic_ansible_templates` 已移除外部仓库脚本 `push_qa.py` 并将示例主机别名对齐为 `switch`，后续多机按运行编号分目录取证将在 P0-C/P1 接入。
