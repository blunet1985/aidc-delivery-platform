# V3.0 模块接口与交接约定

接口版本 `3.0-p0.1` · 以目录 `sample/` 为共同输入 · P0 全程离线

## 1　接口边界

| 责任方 | 输入 | 输出 | 不得做的事 |
|---|---|---|---|
| Codex 设计侧 | 审过的规划、工程表、硬件画像和策略 | 意图、接线、候选、文件清单 | 不获取现场审批，不把默认工厂模式当实测 |
| Gemini 执行侧 | 原样设计包、另行核实的实物绑定和分设备快照 | 导入报告、差异、草案、阻断项和观测报告 | 不重新规划，不把未知表当空表，不拿样例下发 |
| 共同复核 | 相同摘要、逐项测试结果与差异 | 兼容性结论和未决项 | 不用测试总数替代关键反例 |

## 2　P0 输入包和摘要

入口 `sample/bundle.json`。该文件是本轮定义的交接封装，内部沿用 V1.3 原始意图 v1.1，不修改原有 Schema。revision 为样例赋值，不代表线上历史。包内没有实物绑定、运行基线、审批凭据或可执行计划。

| 文件或字段 | 语义 |
|---|---|
| `artifact_kind` / `deployable` | 本样例固定 OFFLINE_REVIEW / false。执行端不得就地升级或改写。真实发布须另生成新的受控计划 |
| `project_id` / `revision` / `intent_version` | 项目、修订和意图格式分别校验。未知版本停止处理 |
| `engineering_intent.json` | 以 devices 和 links 确定设备及接线。校验配套 engineering_intent.schema.json 后核实唯一性、引用和候选一致性 |
| `mapping.json` / `hardware_profile.reference.json` | 本次端口映射及参考硬件约束。采样时记录的模式仅作参考，不能绑给四台实物 |
| `Engineering_Plan.xlsx` / `engineering.json` | 复核原始工程表和归一化的九页业务数据，执行器不从 Excel 重新推演拓扑 |
| `candidate_paths` | 逻辑设备 ID 到逐机候选相对路径的一一映射。路径、设备或必要文件缺失或冲突均阻断 |
| `files` | 相对文件名到原始文件字节 SHA256 的映射，排除 bundle.json 自身。拒绝目录越界、重复和未声明载荷 |

`bundle_sha256` 对 bundle.json 原始字节计算，外置于交接记录。意图、映射、硬件画像的语义摘要沿用 V1.3 规则，按 UTF-8、键排序、保留非 ASCII、紧凑分隔的 JSON 计算 SHA256。拒绝重复键和无效数值。原始文件哈希与语义摘要不能混用。文件摘要用于比对内容，现场信任来源和审批另行确认。

## 3　Gemini 第一份返回件

请输出 `import_report.json`。下列是**期望结果模板**，实际数值要从输入计算。不得把模板当实测结果。字段名、设备名、链路 ID 必须保持不变。

```json
{
  "contract_version": "3.0-p0.1",
  "project_id": "AIDC_QoS_13",
  "revision": 1,
  "bundle_sha256": "d8b3dbc24fa6591254c0e2fcddddd6afee4a0c10a2a39375af3d128db3b0e538",
  "intent_sha256": "4e5763615faf2bc22497472204b0bb817a34f40c3671f56fd6bbb4444edff9db",
  "design_check": "PASS",
  "preflight": "BLOCKED",
  "deployable": false,
  "counts": {
    "switches": 4, "servers": 4, "access_links": 8,
    "fabric_links": 4, "switch_ports": 16, "bgp_neighbors": 8
  },
  "blockers": ["OFFLINE_REVIEW", "NO_PHYSICAL_BINDINGS", "NO_LIVE_BASELINES"],
  "warnings": ["SERVER_NIC_UNCONFIRMED", "REFERENCE_MODE_DIFF"],
  "devices": [],
  "links": [],
  "evidence": []
}
```

返回时必须填充以上三个明细数组。每台设备记录 device_id、candidate_sha256、受保护字段及策略差异。每条链路记录 link_id、a、z 两端设备和接口、面板名或 NIC 槽位、速率及检查结果。证据按检查 ID 引用本地脱敏结果路径。证据不足保留阻断或告警，不虚构绑定。若输入损坏，design_check 返回 FAIL，标明文件和原因，禁止继续生成计划。

## 4　下一步的预检与执行契约

以下为后续设计约定，本包不含真实执行制品。

1. **Binding** 按逻辑设备、实物 ID、序列号、管理地址、平台、HwSKU、NOS 完整构建和受管范围一一核对。别名不同但物理身份相同也阻断。原始身份材料仅留在受控现场。
2. **Snapshot** 按设备分开记录采集来源、时间、身份、逐表状态和证据。运行、启动和出厂基线不能替代。已成功取得的空表允许计算新增，未采集、失败、未支持、缺少载荷均不得推定为空。
3. **Diff** 以已批准的字段范围比较基线和目标。保护项出现差异应明示，不能静默忽略后宣称完全符合。区分缺字段、空值和删除。识别共享对象、相邻口、引用方和非目标业务。
4. **Plan** 按依赖列出设备、预期旧值、目标值、动作、时序、审批范围、超时、验收断言与恢复依据。没有可靠恢复能力的动作明确列为独立受限任务。
5. **Approval** 分离预检、人工批准和执行。绑定包、设备、管理范围、各机基线、完整差异、动作顺序、批次、拆口、保存选项、验收规则和有效期。任何变化重审。执行开始时原子消费授权，恢复沿用原运行编号，禁止重放。
6. **Observation** 用同一设计版本核对回读。按检查项返回 subject、level、phase、expected、observed、status、observed_at 和 evidence_ref。超时、失败、跳过和不支持均有可追溯原因。

## 5　三类制品和唯一写入路径

| 制品 | 约束 |
|---|---|
| `config_db.candidate.json` | 按机表达工程目标。存在 hostname 等受保护字段只意味着待核对 |
| `config_db.patch.json` | 逐机记录获准的有序变更，区分 upsert、hdel_field、del_row，保留差异及恢复引用。它是平台变更描述，不能直接当作整机配置 |
| `execution_plan.json` | 引用补丁摘要，按 pre_cli、merge_db、post_cli 排序，包含检查点、依赖、回读和补偿。仅允许受支持的结构化动作，拒绝把外部包里的任意命令作为指令 |

**现场适配规则。** 每个逻辑字段指定唯一主写入者与副作用清单。BUFFER_PG 优先评估数据库路径。VLAN proxy_arp、ARP direct-route、PFCWD、拆口、检查点和保存依目标构建版本逐项验证。尤其核对 PFC_WD 声明态与看门狗启停、VLAN_INTERFACE 与 CLI 副作用。冲突没有证据消解时阻断。不得照搬整张表的通配许可。管理、用户和认证始终保护。hostname 单独授权，LLDP 同时依据已核实的设备身份与端口，不将期望主机名当实测。

## 6　事务与恢复

主路径为 DRAFT → VALIDATED → PREFLIGHTED → APPROVED → EXECUTING → VERIFYING → COMPLETED。异常状态包括 BLOCKED、HALTED、FAILED、ROLLING_BACK、ROLLED_BACK、ROLLBACK_FAILED 和 RECOVERY_REQUIRED。验收等待记录在阶段任务上，不能提升为总任务成功。

- 首次写入前在 SQLite 持久化 run_id、设备锁、审批摘要、前态和恢复引用。每步先记意图后记结果，批次共用 run_id。唯一标识不得仅依赖秒级时间。
- 执行前和跨批时复核当前预期状态，区分本事务已确认变更与他人修改。检查点、关键动作、保存和回读分别判定。外部命令与本地事务没有原子性，结果未知时先对账。
- 恢复涵盖已成功节点和失败节点部分动作，按依赖逆序核实。逐机核对运行与启动各自前态、管理连接、拆分和运行态副作用。不得把未核实的其他人员变更直接覆盖。
- 完整证据且原始差异为零才能报告零漂移。预先声明的豁免单独显示原始差异数、豁免数及剩余差异数。缺失证据或无法恢复进入 RECOVERY_REQUIRED。只凭计数相同或脚本成功不能判定已恢复。
