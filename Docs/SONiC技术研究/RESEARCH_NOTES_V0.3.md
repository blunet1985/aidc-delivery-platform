# 本轮研究记录 V0.3

日期：2026-12-15

## 1. 当前设备新一轮只读状态

设备：spine（NWS8420 / Tomahawk 5）

- NOS：evex-nos_1.0.2~rc.1_B48
- Community SONiC：202305
- SAI：1.12.0
- SDK：6.5.29
- Current / Next：均为 SONiC-OS-evex_nos_1.0.2_8b4685d68
- Available：当前 evex 镜像及历史 huaqin.0-9ea755cd4
- verify-next-image：返回成功；按当前 GRUB 基类实现，此检查不能作为可启动性证明
- Checkpoints：空列表
- /host：32G 总量，约 21G 可用
- 核心 Docker 容器：本轮查询均显示 Up
- BGP：无邻居
- 接口状态：show interfaces status 输出的接口 Oper 状态均为 Down
- reboot-cause：Hardware - Other (Unknown)

安全解释：
- 这台设备当前可以用于只读调查安装器、启动项和命令行为。
- 没有 BGP 邻居且接口 Oper 状态为 Down，无法在此设备上验证生产网络的 Drain、路由收敛、业务连续性。
- “容器 Up”不代表控制面/数据面业务健康；仍需 ASIC、端口、路由和业务探测。
- 不在这台参考 spine 上执行升级、配置变更、回滚或重启实验。

## 2. 本轮新查证的官方设计

### 2.1 配置迁移

SONiC Config Setup 设计说明：
- ConfigDB 只覆盖大部分配置，部分应用配置不一定在 ConfigDB 中。
- 安装新固件时需要备份 /etc/sonic，启动新镜像时恢复并迁移配置。
- 提供 pre-migration hooks 备份应用私有配置，post-migration hooks 恢复应用配置。
- Warm boot 场景下配置迁移步骤不能破坏 Warm Boot。

这进一步证明：不能把 config_db.json 备份当作完整升级回退备份；必须清点 /etc/sonic、应用 hooks、FRR、厂商私有文件和软件包迁移。

### 2.2 ConfigDB Patch 和 Rollback

SONiC Generic Config Update and Rollback 设计指出：
- apply-patch 先验证并模拟 JSON Patch，再应用变更，最后比较运行态 ConfigDB。
- apply-patch 失败时不会替调用者自动回滚。
- rollback 自身失败时，也不会替调用者自动完成二次恢复。
- config reload 会清空并重载 ConfigDB，可能导致链路和转发状态中断，不适合作为普通的最小扰动回滚。
- config load 主要是增量合并，不等价于完整回滚。

因此，自动化控制器必须独立管理 checkpoint、rollback、回滚后验证和人工恢复状态。

### 2.3 Ansible 编排边界

Ansible 的 serial 用于分批完成整个 play；throttle 用于限制 task/block 的并发；any_errors_fatal 可在当前 batch 失败后停止后续 play。

但 unreachable 主机是独立错误状态，普通 ignore_errors 不会处理连接失败；Ansible 也可能把主机标记为 UNREACHABLE 并从 active host 集合移除。

因此，重启型变更必须由外层 Python 状态机实现：
- REBOOT_REQUESTED
- WAITING_FOR_RECONNECT
- RECONNECTED
- POSTCHECK_PASSED / POSTCHECK_FAILED
- ROLLBACK_REQUIRED / MANUAL_RECOVERY_REQUIRED

不能只依赖 Ansible rescue。

## 3. 本轮实际交付

建立 plan-only POC：
- 变更计划结构校验。
- SHA256 字段格式校验。
- 唯一 Canary 校验。
- 同一冗余组每批最多一台。
- 同一故障域每批最多一台。
- 审批、维护窗口、前置检查、镜像兼容、回退演练、OOB、Drain 等证据门槛。
- 不包含任何交换机写入执行器。
- 单元测试覆盖批次隔离、Canary、重复目标、哈希格式和安全策略。

同时建立只读 Ansible preflight：
- show version（归档前脱敏序列号和型号）
- sonic-installer list
- verify-next-image（仅作路径存在性提示）
- config list-checkpoints
- df -h /host
- docker ps
- show interfaces status
- show bgp summary
- show reboot-cause

报告只写入控制端 artifacts/preflight，不写设备端文件。

## 4. 后续工作

1. 在当前参考设备上执行只读 preflight Playbook，并检查报告脱敏与字段完整性。
2. 完成 plan-only 规划器单元测试。
3. 研究 config-setup backup 的真实目录/钩子与备份范围；只读检查，不执行 backup。
4. 继续研究当前平台镜像的版本元数据和 Huaqin 自定义安装器分支；拿到真实候选升级镜像前不进行安装。
5. 实现 Python 外层状态机的模拟运行和故障注入测试。
6. 再考虑在专用设备上做真实 A→B→A 与配置 rollback 实验。
