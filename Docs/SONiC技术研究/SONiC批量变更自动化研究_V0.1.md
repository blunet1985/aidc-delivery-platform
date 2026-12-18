# SONiC 批量变更自动化研究 V0.1

日期：2026-12-15  
**版本说明：镜像安装会改变 GRUB 默认启动项、verify-next-image 的实际检查范围等关键细节，已在 V0.2 代码核验文档中进一步确认；涉及软件升级启动顺序时，以 V0.2 为准。**  
研究范围：批量软件升级、批量配置变更、网络割接、分批编排、自动回滚与审计。  
边界：不重复研究 SNMP、Telemetry、Syslog 等监控体系；监控 Session 提供数据，本工作流定义变更前后如何使用这些数据作为放行门槛。

## 1. 研究定位

目标不是批量 SSH 执行命令，而是建立一套有审批、有前置检查、有分批、有验证、有回滚、有审计的变更控制流程。

- 工程交付主线：新设备从规划、配置生成到部署验收。
- 运维调研：设备运行状态的采集、监控、告警和巡检。
- 本工作流：已运行网络的版本升级、配置修改、割接和故障恢复。

## 2. 本轮只读实测结论

测试对象是当前可访问的 NWS8420，主机名为 spine。该设备是现有参考环境，不是专用升级实验机。本轮没有执行任何配置修改、配置保存、镜像安装、版本切换、重启或割接。

### 2.1 设备和软件基线

| 项目 | 实测值 |
|---|---|
| 产品 | NWS8420 |
| Platform | x86_64-huaqin-ns8420-hq-r0 |
| HwSKU | NS8420-128Q1A |
| ASIC | Broadcom Tomahawk 5，单 ASIC |
| NOS | evex-nos_1.0.2~rc.1_B48 |
| Community SONiC | 202305 |
| SAI | 1.12.0 |
| SDK | 6.5.29 |
| FRR | 9.0.2 |
| 内核 | 5.10.0-18-2-amd64 |

### 2.2 镜像与启动状态

只读查询 sonic-installer list 得到：

- Current：SONiC-OS-evex_nos_1.0.2_8b4685d68
- Next：SONiC-OS-evex_nos_1.0.2_8b4685d68
- Available：当前镜像，以及历史镜像 SONiC-OS-huaqin.0-9ea755cd4

只读执行 verify-next-image 返回 Image successfully verified。注意：当前 Next 与 Current 相同，因此这次结果只证明当前默认启动镜像通过了该检查，**没有验证一个待升级的新镜像，也没有验证历史镜像能否成功启动**。

/host 文件系统约 32G，当前可用约 21G。未来升级前仍须根据目标镜像大小、安装临时空间和平台要求重新计算，不能把当前空间情况当成所有设备的固定门槛。

历史镜像的准确版本、构建来源、SAI/SDK 配套关系和回退兼容性尚未确认。不能仅凭它出现在 Available 列表，就认定它是合格的生产回退镜像。

### 2.3 当前 NOS 已具备的命令入口

实测帮助信息确认以下命令存在：

- 镜像：sonic-installer install、list、set-next-boot、set-default、verify-next-image。
- 配置：config checkpoint、list-checkpoints、rollback、apply-patch。
- apply-patch 支持 CONFIGDB / SONICYANG 格式和 dry-run。
- rollback 支持 dry-run。
- checkpoint 当前帮助信息未显示 dry-run 选项。

当前 config list-checkpoints 返回空列表；常见路径 /var/sonic/checkpoints 不存在，实际 checkpoint 存储路径尚未确认。本轮没有创建 checkpoint。

镜像安装帮助中还暴露了以下高风险选项：

- --skip-platform-check：绕过平台匹配检查。
- --skip_migration：跳过配置迁移。
- --skip-package-migration：跳过软件包迁移。
- --force / --skip-secure-check：绕过特定安全检查。

这些参数不能作为批量升级的默认选项。尤其配置迁移和软件包迁移必须按目标版本对验证；不得为了“升级成功”随意跳过。

### 2.4 重启与割接能力

- 系统存在 warm-reboot 和 fast-reboot 脚本。
- 脚本包含容器可执行检查、数据库完整性检查、磁盘空间检查、目标镜像验证；warm-reboot 路径还包含 ASIC 配置检查。
- 平台目录下没有发现可执行的 warm-reboot_plugin / fast-reboot_plugin。
- 仅凭脚本存在，不能证明当前 NWS8420 / Tomahawk 5 平台能够无损 Warm Reboot 或 Fast Reboot；本轮没有执行这些命令。
- 当前设备没有可用于实际验证流量 Drain 的 BGP 邻居，因此无法在此设备上验证维护流量迁移。

初期生产方案应按“先 Drain、再维护、再恢复”的保守方式设计。只有在专用测试设备上验证通过后，才考虑把 Warm/Fast Reboot 纳入自动升级路径。

### 2.5 自动化执行环境

- 控制端已有 Ansible 2.21.7、community.sonic 0.5.0。
- 已有只读 Playbook，可采集 SONiC facts、ConfigDB 表、端口、Breakout、LLDP 等信息。
- 本轮通过 Ansible become 执行只读 id -u，返回 0，确认远端提权到 root 可用。
- 因此可以沿用现有 Ansible 控制端，不必另建一套批量执行通道。Python 负责流程状态与策略，Ansible 负责设备操作。

## 3. 总体架构建议

第一版不急于上复杂平台，建议采用：

1. 变更计划：YAML/JSON，描述变更对象、设备范围、目标版本/配置包、维护窗口、依赖、风险等级和回退方案。
2. 变更编排器：Python 状态机，负责审批状态、前置条件、批次推进、失败熔断、超时、回滚决策和审计记录。
3. 执行引擎：Ansible，负责 SSH、提权、命令执行、文件分发、分批执行和结果采集。
4. 资产与拓扑：第一版复用现有 inventory；后续可接 Nautobot/NetBox，获得设备角色、Leaf 配对、Spine 层级、故障域和维护依赖。
5. 变更包与证据：Git 管理 Playbook、镜像清单、配置 Patch、检查规则、审批记录和执行报告。
6. 监控数据接口：调用运维监控工作流已建设的指标与日志，不在本项目重新建设采集系统。

## 4. 标准变更闭环

所有变更统一经过以下阶段：

1. DRAFT：创建变更单，明确目标和范围。
2. APPROVED：审批通过，确认维护窗口和回退责任人。
3. PREFLIGHT：设备身份、版本、平台、拓扑、管理通道、磁盘、冗余、健康状态检查。
4. BACKUP：保存设备配置快照，并把关键配置和非 ConfigDB 文件备份到控制端。
5. CANARY：先对一台专用测试设备或一台批准的 Canary 执行。
6. EXECUTE：按故障域和冗余关系分批执行。
7. POSTCHECK：比较版本/配置目标，并检查控制面、数据面和业务状态。
8. COMMIT：通过观察期后确认新版本或新配置成为正式基线。
9. ROLLBACK：执行对应回退，并再次做健康检查。
10. ARCHIVE：归档设备清单、命令、前后差异、检查证据、失败原因和最终结论。

关键原则：设备重启时 SSH 暂时断开属于预期状态，不能简单把它当作普通 Ansible 任务失败；必须由外层编排器跟踪“重启中—等待恢复—重新连接—后检查”的状态。若设备无法恢复管理连接，则转入带外 Console/现场恢复流程。

## 5. 三类变更的执行方法

### 5.1 SONiC 软件批量升级

推荐顺序：

1. 核对目标镜像 SHA256、签名/安全属性、Platform、HwSKU、NOS 构建、SAI/SDK 依赖和升级路径。
2. 检查设备空间、内存、文件系统、关键容器、ASIC、端口、路由和业务基线。
3. 确认旧镜像仍保留，并确认其版本和配置回退兼容性。
4. 备份 ConfigDB、FRR/协议配置、平台特定配置和必要的非 ConfigDB 文件；备份副本放到控制端。
5. 使用 sonic-installer 安装目标镜像到备用镜像分区；不跳过平台检查和迁移检查。
6. 验证目标镜像，并确认 Next 指向预期目标。
7. 若设备承载流量，先执行流量 Drain 并确认替代路径承载正常。
8. 进入维护窗口，执行重启；等待管理面恢复。
9. 验证运行版本、关键容器、Syncd/SAI/ASIC、端口、BGP/路由、ECMP、PFC/ECN、队列和业务连通性。
10. 验证通过后，才将目标镜像设为后续默认启动版本；观察期通过后再考虑清理旧镜像。
11. 验证失败则停止后续批次，按已验证的旧镜像和配置恢复方案回退。

重要区别：
- set-next-boot：只选择下一次启动镜像。
- set-default：改变后续重启使用的默认镜像。

生产流程不应在升级前就把目标镜像设为永久默认。应先完成一次目标镜像启动和健康验证，再执行 Commit。具体启动选择器和失败启动回退行为，必须在本平台实验验证，不能假定所有 bootloader 都一样。

### 5.2 批量配置变更

推荐采用“期望配置—差异—校验—应用—验证—回滚”流程：

1. 读取并保存当前配置基线。
2. 由规划数据生成目标配置和 JSON Patch。
3. 对 Patch 做格式、字段、依赖、端口存在性、速率、VLAN/成员关系、路由依赖和平台能力校验。
4. 使用 apply-patch dry-run 检查变更计划。
5. 创建设备侧 checkpoint，并将独立备份保存到控制端。
6. 按依赖顺序应用变更，避免先删依赖再改引用。
7. 对照目标 ConfigDB 验证配置落库，同时检查服务实际生效状态。
8. 任何关键检查失败，停止后续批次并触发 rollback。
9. 回滚后再次对照快照，并验证控制面和数据面恢复。

注意：SONiC 官方设计说明 apply-patch 出错时不会自动替用户回滚；调用方需要主动执行 rollback。设计还假设同一设备同一时间只有一个配置更新会话。因此，编排器必须实现设备级互斥锁、超时锁释放和失败后的显式回滚决策。

config reload 会重载配置并重启相关服务，可能导致链路/转发中断，不应作为普通的默认回滚动作。config load 具有增量/合并特征，也不能简单等同于完整回滚。

### 5.3 网络割接与流量迁移

割接不是“把端口 shutdown 再 no shutdown”。必须先验证替代路径：

1. 确认拓扑、冗余链路、ECMP 路径、对端状态和当前流量。
2. 对待维护节点/链路执行 Drain。
3. 验证路由已迁移、邻居收敛、剩余路径容量满足要求。
4. 执行维护、升级或配置变更。
5. 验证设备恢复、邻居恢复、路由数量和流量路径。
6. 恢复流量并观察丢包、队列、PFC/ECN 和业务指标。
7. 若异常，撤销 Drain 或恢复原路由/链路状态。

若采用 BGP Graceful Shutdown，需要确认对端是否识别 GRACEFUL_SHUTDOWN community，并配置相应策略；仅在本端执行命令不代表对端一定按预期降权。当前参考设备没有 BGP 邻居，尚不能进行实机验证。

## 6. 批次策略与失败熔断

批次不能只按设备数量切分，必须先按拓扑和故障域分组。

建议初始策略：

- Canary：全局先做 1 台。
- 小批次：Canary 通过后，按冗余域逐步扩大。
- 正式批次：同一 Leaf Pair / 冗余组内最多维护 1 台；同一故障域不并发失去双路径。
- 每批必须完成后检查，未通过不得进入下一批。
- 任意关键设备失联、路由/邻居显著异常、业务探测失败、ASIC/Syncd 异常、回滚失败，立即停止后续批次。
- 旧镜像和外部配置备份必须保留到全批完成并经过观察期。

Ansible 可用 serial 控制每批主机数，用 throttle 限制任务并发，用 any_errors_fatal / max_fail_percentage 控制失败停止，用 block/rescue/always 处理任务错误。但 Ansible 的 rescue 不会捕获 unreachable 主机；而 rescue 成功后原始失败可能被视为已恢复并继续执行。因此不能只靠 Playbook 的 rescue 实现全局熔断，必须由 Python 外层状态机判断最终结果并决定是否允许下一批。

## 7. 回滚设计

| 故障类型 | 回退手段 | 关键前提 |
|---|---|---|
| 新镜像无法启动 | 通过启动选择器/Bootloader 选择旧镜像；必要时 Console 恢复 | 旧镜像仍在、启动选择器行为已验证、OOB 可用 |
| 新镜像启动但业务异常 | 选择旧镜像并重启，恢复配置/协议状态 | 旧镜像兼容性、配置迁移可逆性已验证 |
| ConfigDB 配置变更异常 | config rollback 到 checkpoint | checkpoint 完整、rollback 能覆盖目标表、服务恢复已验证 |
| 非 ConfigDB 配置异常 | 恢复外部备份文件/平台配置 | 明确文件清单、权限、服务重载顺序 |
| 割接后业务异常 | 撤销 Drain，恢复原路径/原配置 | 原路径仍保留、对端状态可恢复 |
| SSH/管理面无法恢复 | OOB Console、BMC、现场或启动引导恢复 | 带外链路和恢复手册提前可用 |

回滚本身也必须有验收：不仅命令返回成功，还要确认设备版本/配置回到目标基线、控制面恢复、数据面恢复、业务探测通过。若自动回滚失败，状态必须标记为 NEEDS_MANUAL_RECOVERY，不能伪报成功。

## 8. 当前高优先级风险

| 优先级 | 风险 | 处理要求 |
|---|---|---|
| P0 | 当前参考设备是 spine，非专用实验机 | 不在其上执行升级、配置写入或割接试验 |
| P0 | 历史镜像的真实版本与回退兼容性未确认 | 先识别镜像元数据并做版本配对验证 |
| P0 | 新旧版本配置迁移和回退可逆性未知 | 建立升级/降级兼容矩阵 |
| P0 | Warm/Fast Reboot 仅发现脚本，未证明平台无损支持 | 专用设备上做流量连续性和失败场景测试 |
| P0 | 设备无 BGP 邻居，不能验证真实 Drain | 在有冗余邻居的测试拓扑验证 |
| P1 | checkpoint 当前为空，存储位置未确认 | 先在隔离设备验证 checkpoint、rollback、文件覆盖范围 |
| P1 | apply-patch/rollback 的服务副作用和原子性未验证 | 建立按 ConfigDB 表分类的验证清单 |
| P1 | 批量变更可能与其他自动化任务并发冲突 | 实现设备级锁和故障域级锁 |
| P1 | 设备重启后 SSH 失联与真正启动失败需要区分 | 设计独立等待、重连、OOB 恢复状态 |
| P2 | 当前 Ansible 工程目录未体现完整变更审计仓库 | 后续将变更计划、脚本、审批和报告纳入版本控制 |

## 9. 下一步实施顺序

1. **软件升级机制验证**：识别历史镜像元数据、安装路径、镜像校验、set-next-boot/set-default 行为和失败启动恢复。
2. **配置回滚验证**：在隔离设备上验证 checkpoint、apply-patch dry-run、apply-patch、rollback、非 ConfigDB 文件备份及服务恢复。
3. **批量编排 POC**：先做不改设备的 dry-run，验证设备锁、serial 批次、失败熔断、重启等待和报告归档。
4. **割接 POC**：在有真实冗余路径的测试拓扑验证 BGP Drain、路由收敛、流量恢复。
5. **生产化**：补充审批、权限、维护窗口、审计、故障升级和人工恢复手册。

## 10. 本轮安全边界

本轮只读检查和帮助信息查询已完成；未创建 checkpoint、未安装镜像、未改变启动选择器、未执行配置写入、未执行 Warm/Fast/Cold Reboot、未修改路由或端口。后续所有真实写操作必须使用专用测试设备，并在变更授权、回退条件和 OOB 恢复路径明确后实施。

## 11. 参考资料

- SONiC 官方用户手册：Upgrade or Downgrade Version / sonic-installer。
- SONiC 官方配置迁移设计：Configuration Setup Service / Config Migration Hooks。
- SONiC 官方配置更新与回滚设计：Generic Configuration Update and Rollback。
- SONiC 官方 Warm Reboot 设计文档。
- Ansible 官方文档：Strategies and Execution Control、Error Handling、Blocks / Rescue / Always。
- FRRouting BGP 文档与 IETF RFC 8326：Graceful BGP Session Shutdown。
