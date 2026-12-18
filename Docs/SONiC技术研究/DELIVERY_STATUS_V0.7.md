# SONiC 批量变更自动化研究与 POC 当前交付状态 V0.7

日期：2026-12-15

## 1. 当前工作目标

建立一套面向 SONiC 智算中心网络的安全变更闭环，覆盖：
- 软件版本升级与回退；
- ConfigDB / FRR / 平台配置备份、变更与恢复；
- BGP Drain 和网络割接；
- Canary、分批执行、失败熔断；
- 重启后重连、健康检查、回滚和审计归档。

当前阶段以只读调查和离线 POC 为主，尚未开放交换机写操作。

## 2. 本轮已经完成

### 2.1 真实设备只读调查

通过 Office V3 MCP 读取 NWS8420：
- evex-nos_1.0.2~rc.1_B48；
- Community SONiC 202305；
- Tomahawk 5；
- SAI 1.12.0；
- SDK 6.5.29；
- ONIE + GRUB；
- 当前与 Next 镜像一致；
- 保留一个历史 Huaqin 镜像，但尚未证明它可作为业务回退版本；
- ConfigDB checkpoint 列表为空；
- 当前无 BGP 邻居，接口状态查询中的 Ethernet 端口 Oper 均为 Down。

### 2.2 只读 Ansible preflight

已在真实参考设备执行 preflight_readonly.yml：
- 18 个任务全部执行完成；
- 0 failed；
- 0 unreachable；
- 报告写入控制端 artifacts/preflight/switch.json；
- 设备序列号和型号在归档前脱敏；
- 额外采集 config-setup.service 状态、迁移目录元数据、迁移脚本哈希和 hook 文件名。

当前 config-setup.service 显示 enabled、active/exited、Result=success、ExecMainStatus=0。

### 2.3 关键代码风险

已读取当前设备的 sonic-installer、GRUB、config-setup、rc.local 和 config-setup.service。

发现：
- GRUB 安装新镜像时会先把菜单项 0 设为持久默认启动项。
- 随后 sonic-installer 才调用 config-setup backup。
- 当前 config-setup backup 会删除旧 /host/old_config 后再复制 /etc/sonic。
- 当前脚本没有对关键 cp 复制动作显式检查返回码，也没有 set -e；在当前 hook 目录不存在时，函数最后可能由 run_hookdir 返回 0。
- 因此备份复制不完整存在被错误报告为成功的静态风险。

应对措施已加入计划门槛：独立校验 /host/old_config 文件清单、文件数量、总大小、SHA256，并将备份归档到控制端；未通过不得重启。

### 2.4 已完成的本地 POC

- change_planner.py：计划结构、安全门槛和 Canary/滚动批次规划。
- change_state_machine.py：成功、Canary 失败、回滚失败、重启后无法重连、后续批次失败等离线模拟。
- image_inspector.py：本地 SONiC .bin 镜像版本、platforms_asic、SHA256 和厂商安装标记检查。
- backup_manifest.py：控制端暂存备份的文件清单、权限、大小、符号链接和 SHA256 校验。
- preflight_readonly.yml：真实设备只读检查。
- inventory.example.yml：不含凭据的示例资产清单。
- README.md：运行说明和安全边界。

### 2.5 自动化测试

当前 25 项单元测试全部通过：
- 计划结构和安全门槛；
- Canary 和故障域批次隔离；
- 镜像元数据解析；
- 备份完整性和差异检测；
- 成功、失败、回滚、失联等状态机模拟。

CLI 的 --execute 已做拒绝测试，当前执行器不存在，不能对交换机执行写操作。

## 3. 当前仍未完成

| 项目 | 当前状态 | 原因 |
|---|---|---|
| 真实目标镜像检查 | 待完成 | 尚无明确待升级 .bin 文件 |
| 新旧版本 SAI/SDK/HwSKU 兼容矩阵 | 待完成 | 需要目标镜像元数据及厂商发布资料 |
| 实际配置备份和完整性校验 | 待完成 | 当前设备 /host/old_config 不存在；不在参考设备上主动触发备份 |
| A→B→A 真实升级/回退 | 待完成 | 需要专用测试设备 |
| BGP Drain 和业务流量连续性 | 待完成 | 当前设备无 BGP 邻居，接口 Oper 状态均为 Down |
| Warm/Fast Reboot 平台支持 | 待完成 | 需要有流量的专用拓扑验证 |
| 生产执行器 | 未开放 | 真实写操作尚未取得实验设备和变更授权 |

## 4. 当前阶段判断

已经完成了从“方案研究”到“可运行的离线 POC + 真实设备只读采集”的推进。

目前最重要的不是继续写更多执行命令，而是拿到明确目标镜像和专用实验设备，验证两个关键风险：
1. 新镜像启动及配置迁移是否成功；
2. 失败时旧镜像与旧配置能否真正恢复。

这两项未验证前，不应把工具升级为生产写入执行器。

## 5. 下一步顺序

1. 获取一个明确的目标 SONiC 镜像文件，在控制端用 image_inspector.py 检查版本、平台清单、SHA256 和安装器标记。
2. 审查目标镜像的 config-setup、rc.local、systemd unit 和 migration hooks。
3. 在专用设备上完成配置备份、外部归档、文件清单和哈希验证。
4. 演练新镜像安装后的 GRUB 默认项恢复、一次性启动和 A→B→A 回退。
5. 验证配置迁移前后 ConfigDB、FRR、端口映射、ACL、Telemetry 和业务状态。
6. 在有真实 BGP 邻居和冗余链路的拓扑上验证 Drain、重启、重连和流量恢复。
7. 上述实验通过后，再实现有审批和人工授权门槛的 Ansible 执行器。

## 6. 安全声明

本轮未对交换机执行配置写入、镜像安装、启动项切换、重启、配置回滚、BGP Drain 或端口操作。
