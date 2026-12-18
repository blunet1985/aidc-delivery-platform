# SONiC 批量升级状态机与故障注入验证 V0.5

日期：2026-12-15

## 1. 本轮交付

在批次规划器之外，新增了离线状态机模拟器 change_state_machine.py。

该模块不连接交换机、不调用 SSH/Ansible、不执行镜像安装、不重启设备。它用于验证批量变更流程在成功、升级失败、设备失联和回滚失败情况下的状态转换与停止策略。

## 2. 状态定义

正常路径：

PENDING
→ PREFLIGHT_PASSED
→ BACKUP_CAPTURED
→ DRAIN_VERIFIED
→ INSTALL_REQUESTED
→ REBOOT_REQUESTED
→ WAITING_FOR_RECONNECT
→ RECONNECTED
→ POSTCHECK_PASSED
→ COMMITTED

失败路径：

- POSTCHECK_FAILED → ROLLBACK_REQUIRED → ROLLBACK_REQUESTED → ROLLBACK_VERIFIED → ROLLED_BACK
- 回滚失败 → MANUAL_RECOVERY_REQUIRED
- 重启后无法重新连接 → MANUAL_RECOVERY_REQUIRED（必须转 OOB Console/BMC，不把 SSH 失联当成成功）

## 3. 故障注入场景

| 场景 | 模拟结果 | 后续批次 |
|---|---|---|
| success | 4 台目标全部 COMMITTED | 全部完成 |
| canary-postcheck-fail | Canary 回滚并验证成功 | 全部停止 |
| rollback-fail | 当前批次回滚失败，标记 MANUAL_RECOVERY_REQUIRED | 全部停止 |
| reconnect-timeout | Canary 重启后无法恢复管理连接，转人工恢复 | 全部停止 |
| rolling-batch-fail | Canary 已提交；第二批失败，第二批全部回滚 | 第三批不执行 |

模拟统计：
- success：36 个状态事件，4 台全部提交。
- canary-postcheck-fail：12 个状态事件，Canary 已回滚，后续目标未触碰。
- reconnect-timeout：7 个状态事件，Canary 转人工恢复，后续目标未触碰。
- rollback-fail：31 个状态事件，失败批次进入人工恢复，后续目标未触碰。
- rolling-batch-fail：33 个状态事件，第二批两台回滚，第三批未执行。

## 4. 当前安全策略

- Canary 必须独立为第一批。
- 同一批次不能包含同一 redundancy_group 的多台设备。
- 同一批次不能包含同一 failure_domain 的多台设备。
- 当前批次出现关键失败后，停止后续批次。
- 同一批次已有设备升级成功但其他设备失败时，为避免该批次内部版本不一致，模拟器将当前批次已变更设备一起回滚。
- 已经完成并提交的先前批次不自动回滚；是否需要跨批次整体回退，应由变更策略单独决定。
- 设备无法重连时，不假设能通过 SSH 自动回滚，必须进入 OOB 恢复。

## 5. 测试结果

单元测试覆盖：
- Canary 首批且独立。
- 冗余组和故障域隔离。
- 重复设备拒绝。
- 多 Canary 拒绝。
- 非 1 台/冗余组策略拒绝。
- SHA256 格式校验。
- 未知操作类型拒绝。
- 全部安全证据齐备后可进入人工 Canary 审批状态。
- 成功路径全量提交。
- Canary 失败回滚。
- 回滚失败转人工恢复。
- 重启后无法重连转人工恢复。
- 后续批次失败后回滚当前批次并停止。

状态机与批次规划部分当时执行 15 项单元测试并全部通过；后续新增镜像检查器和备份清单校验器后，项目当前累计 25 项单元测试全部通过。

另外，CLI 的 --execute 参数已做拒绝测试，当前版本会明确提示执行器尚未实现。

## 6. 当前设备只读 preflight

通过 Office V3 连接的参考设备执行了只读 Ansible Playbook：

- 18 个任务。
- 0 failed。
- 0 unreachable。
- 报告写入控制端 artifacts/preflight/switch.json。
- show version 中 Serial Number 和 Model Number 已在归档前脱敏。
- 报告中未发现原始设备序列号。

当前采集结果：
- config-setup.service：enabled，active/exited，Result=success，ExecMainStatus=0。
- /etc/sonic/old_config 存在。
- /host/old_config 不存在。
- /tmp/pending_config_migration 不存在。
- /etc/config-setup 和 pre/post migration hook 目录不存在。
- 当前 BGP 无邻居。
- 接口状态查询中的 Ethernet 端口 Oper 状态均为 Down。
- 当前 ConfigDB checkpoint 列表为空。

注意：config-setup.service 的当前启动成功，只能证明本次启动的 oneshot 服务执行结果为 success，不能证明未来新镜像迁移必然成功。

## 7. 已知限制

- 状态机是离线模拟器，不是生产执行器。
- 尚未接入真实审批系统、资产系统和拓扑数据库。
- 尚未实现镜像上传、镜像哈希实算、签名验证和平台兼容矩阵自动读取。
- 尚未实现重启后连接等待、真实业务探测和自动回滚。
- 尚未在专用测试设备上执行 A→B→A 升级回退。
- 当前参考设备没有 BGP 邻居和活动链路，不能作为 Drain/流量连续性实验对象。

## 8. 下一步

1. 为目标镜像建立元数据检查器：读取镜像版本、平台、ASIC、HwSKU、SAI/SDK、安装器分支，并计算 SHA256。
2. 实现 ConfigDB/FRR/平台文件的外部备份清单和校验工具（只先对文件做只读清单，不自动触发设备备份）。
3. 对目标镜像中的 config-setup、rc.local、service 和 migration hooks 做静态差异分析。
4. 实现重启等待与健康检查的模拟时间模型，再设计实际执行器接口。
5. 获取专用实验设备后，验证配置迁移和 A→B→A 回退。

## 9. 安全声明

本轮没有对交换机执行任何配置写入、镜像安装、启动项切换、重启、回滚或端口操作。
