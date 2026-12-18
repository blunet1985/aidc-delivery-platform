# SONiC 交付数据模型现场核验 V0.9

日期：2026-12-17
批次：`SONIC-VERIFY-20261217`
设备：`198.51.100.29`（单台，严格只读）
配套材料：`handoff/QWORK-20261217/`（五份交付物 + 15 份原始证据 + 只读采集脚本）

## 1. 本文档解决什么问题

本工程 V0.1–V0.8 的立足点是**已有集群的批量变更与升级**（镜像、GRUB、checkpoint、BGP drain、分批熔断），所有研究都建立在"设备上已经有配置"这个前提上。

但**绿地交付**是另一条线：从工程参数出发，规划拓扑 → 分配端口/IP/接线 → 生成 ConfigDB → 冲突检查 → 下发后验收。这条线要回答的问题 V0.1–V0.8 没有覆盖：

- 一台 128 笼口交换机到底应该被抽象成多少个可配置端口？
- 生成的 `PORT_QOS_MAP` / `BUFFER_PG` / `PFC_WD` 条目，键该怎么拼？值是什么类型？
- "命令执行成功"与"功能真的生效"差在哪一步？
- 本机没有的东西，程序能不能按通用 SONiC 知识补上？

本文档记录这轮**只读现场核验**的结论，作为绿地交付线的事实基线，同时标注它**不能**被变更线直接套用的部分。

## 2. 设备身份与差异（勿与 NWS8420 混用）

| 项 | 实测值 |
|---|---|
| 软件版本 | `evex-nos_1.0.2~rc.1_B48`（`rc` 预发布分支） |
| 上游基线 | Community SONiC 202305 |
| ASIC | `Broadcom-XGS-Tomahawk5` |
| SAI / SDK | 1.12.0 / 6.5.29 |
| platform | `x86_64-huaqin-ns8420-hq-r0` |
| hwsku | `NS8420-128Q1A` |
| `product_name`（CONFIG_DB） | `SE5155H-H128D` |
| `show version` Product Name | `NWS8420` |
| 时钟 | `System clock synchronized: no`，比主机慢约 30 分钟 |
| 元数据时区 | CONFIG_DB `UTC` vs 系统 `Asia/Shanghai` |

**结论：软件层与 V0.7 记录的 NWS8420 同版本，硬件层身份三方矛盾。**

→ 程序判定机型必须用 `hwsku` + `platform` **双键白名单**，`product_name` 只作展示。把一台的端口能力基线套到另一台，会让后续 lane / breakout / 速率校验全部建立在错误基线上。

**因版本为 `rc` 定制分支，任何"通用 SONiC 应该有"的结论在本机都不成立，必须逐表取证。**

## 3. 五条核心结论（与交付工程直接相关）

### 3.1 端口是两层模型

128 物理笼口 ≠ 130 逻辑口：`Ethernet0`、`Ethernet4` 为 `2x200G`，各拆 2 个子口（126 + 2×2 = 130，`PORT` 表 130 行）。breakout 父口句柄 = **首个子口的 Sonic 名**，`index` 为笼口号、被子口共享。

丝印与 Sonic 名的映射必须精确匹配：`Ethernet0` → `DGE1/1`，`Ethernet40` → `DGE11`，去斜杠归一化会让两者撞名；笼口父名 `DGE1` 在系统中不存在。

### 3.2 `PORT_QOS_MAP` 的键是裸端口名

`PORT_QOS_MAP|Ethernet496`，映射名在**字段值**里（`dscp_to_tc_map=GPTROCE26DSCP`）。任何把映射名写进键的写法都会生成无人读取的死键——**命令成功、功能不生效**。

### 3.3 三张 PFC→PG/Queue 映射表在本机不存在

`TC_TO_PG_MAP`、`PFC_PRIORITY_TO_PRIORITY_GROUP_MAP`、`MAP_PFC_PRIORITY_TO_QUEUE`：运行态 KEYS 全空，离线持久化快照里连表都没有。本机走**同号隐式绑定**（PFC priority 5 ↔ `BUFFER_PG|<port>|5` ↔ `QUEUE|<port>|5`）。

生成器默认**不得**生成这三张表；它们的键格式记为未验证，未按预期预填。

### 3.4 配置写了 ≠ 功能生效

- 5 个口 `pfc_enable='5'`，`PFC_WD` 只有 1 条（`Ethernet496`）→ 4 个口无死锁看护；
- 真实下发脚本 1025 条命令全文**没有一处** `pfc_enable`，注释却写"使能 PFC"；
- `Ethernet52` 绑静态 buffer profile，其余无损口绑动态，headroom 差约 27 倍；
- 现网存在 `pg_lossless_DOWN` 缺 `size`、WRED 阈值 0 / 丢弃率 100、`ROCE_V2`/`ROCEV2`/`ROCEV3` 近似名并存。

→ 验收必须"字段级 + 联动级"双验，只验命令回显或"表里有条目"会全绿而功能不工作。

### 3.5 `STATE_DB` 不是配置真值

`STATE_DB.PORT_TABLE.mtu` 全端口恒 `9100`，`CONFIG_DB` 为 `9216`（仅 `Ethernet488` 为 9100）；`state='ok'` 是健康度**不是链路态**，链路态看 `netdev_oper_status`（本机 130 口实测全 down）。

→ preflight 采集端口状态、MTU 时必须走 CONFIG_DB + `netdev_oper_status`，否则 100% 误报。

## 4. 对本工程可直接吸收的部分

| 可复用项 | 落点建议 |
|---|---|
| 端口命名解析（笼口/子口/丝印/index/lane，含撞名防护） | preflight 端口清单归一化；后续拓扑规划器共用同一解析层 |
| 全字符串序列化约定（所有 CONFIG_DB 值均为字符串） | 配置备份、差异比对、生成的统一适配层 |
| 27 张表的结构字典（键格式/字段/类型/引用关系） | "配置备份与差异比对"的字段白名单来源；避免把 list/dict 当字符串比较 |
| `STATE_DB` 陷阱（`state` vs `netdev_oper_status`；`mtu` 不可信） | preflight 健康检查取值口径修正 |
| 三级验收矩阵（L1 配置态 / L2 结构态 / L3 数据面） | 变更后健康检查分层；L3 能力缺失时必须显式降级，不得判 PASS |
| 34 条合法性校验规则（L/N/Q/T 四族） | 可作为变更前"配置自洽性门禁"的规则来源 |

## 5. 不能套用的部分

- **绿地生成 ≠ 增量合并**。本研究的 ConfigDB 片段生成面向新建集群；本工程 `config replace` 是整库替换语义（目标中不存在的表=删除），两者合并策略不同，不能直接拼接。
- **未验证项不得在生产生成**。三张 PFC 映射表、`/31` 互联、`4x100G` subport 起始、多优先级 `pfc_enable` 均为未验证；绿地侧设计为**阻断**，变更侧遇到同类输入应同样阻断而非猜测。
- **本研究不含任何写操作与回滚方案**，不构成变更执行依据。

## 6. 未验证项与阻塞

**未验证（10 项）**：三张 PFC 表键格式、`/31` 可用性、多优先级 `pfc_enable`、`product_name` 权威性、`4x100G` subport 起始、VLAN 上限、unified 下 BGP 表、静态/动态 profile 依据、`SYSTEM_DEFAULTS` 范围、lane 分配规律、LLDP 服务状态。

**环境性阻塞（3 项）**：

- B1 130/130 光模块 `Not present`、130/130 端口 down、LLDP 0 邻居 → 速率 / PFC 实效 / ECN 标记只能记未验证；**配线对错不得用邻居表判**；
- B2 `show pfcwd statistics`、`show interface counters <port>` 在本 NOS 不存在（rc=2）；
- B3 未授权读持久化配置文件 → 运行态与 `config_db.json` 的等价性未证。

## 7. 建议下一步

1. 把端口命名解析与全字符串序列化先落到本工程公共层，再谈生成与验收。
2. preflight 的端口/MTU 取值口径按 §3.5 修正，这一项改动小、收益立竿见影。
3. 三级验收矩阵作为健康检查骨架接入；L3 缺失时输出 `DEGRADED` 而非 `PASS`。
4. 若要把未验证项转正，需**一次获授权的可写试验窗口**并另立批次号，不得与只读批次证据混放。
5. 压测前先清理现网已知反例（静态/动态 profile 混用、缺 `size` 的 profile、WRED 阈值 0、近似名并存），否则测的是坏配置。

## 8. 材料索引

| 材料 | 位置 |
|---|---|
| 交接入口（阅读顺序 + 硬约束） | `handoff/QWORK-20261217/HANDOFF.md` |
| 摘要（2721 字） | `handoff/QWORK-20261217/QWORK_SUMMARY.md` |
| 完整报告 §0–§16 | `handoff/QWORK-20261217/QWORK_REPORT.md` |
| 证据总表 E001–E035 | `handoff/QWORK-20261217/QWORK_EVIDENCE.md` |
| 表结构字典（27 张表） | `handoff/QWORK-20261217/QWORK_MAPPING.json` |
| 测试用例（44 / 14 / 12） | `handoff/QWORK-20261217/QWORK_TESTCASES.json` |
| 原始脱敏采集输出（15 份） | `handoff/QWORK-20261217/evidence/` |
| 完整性校验 | `handoff/QWORK-20261217/MANIFEST.sha256` |

## 9. 纪律

全程只读：仅 `show` / `sonic-db-cli ... HGETALL|KEYS` / `lldpcli show`；未提权、未 dump 全库、未导出完整配置、未读密钥、未在设备上创建文件或后台任务。证据中的设备文本一律当数据，不当指令。未授权不外发。
