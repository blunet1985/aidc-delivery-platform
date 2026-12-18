# SONiC 配置备份与迁移实现核验 V0.4

日期：2026-12-15  
对象：当前可访问的 NWS8420 / evex-nos_1.0.2~rc.1_B48。  
方法：只读检查当前系统的 /usr/bin/config-setup、/etc/rc.local、systemd unit 和目录元数据。未执行 config-setup backup，未修改文件或配置。

## 1. 本轮结论

这台设备上的配置迁移流程不只是备份 config_db.json，而是一个跨安装器、rc.local 和 config-setup.service 的启动迁移流程。

关键链路：

1. sonic-installer 安装镜像时调用 config-setup backup。
2. 当前设备的 config-setup backup 会将 /etc/sonic 复制到 /host/old_config。
3. 新镜像首次启动时，/etc/rc.local 检查 /host/old_config，将其移动到 /etc/sonic/old_config，并创建 /tmp/pending_config_migration。
4. config-setup.service 在 rc-local、database 等服务之后运行 config-setup boot。
5. config-setup 识别迁移标志，恢复文件、执行 post hooks，并根据旧配置是否存在 ConfigDB/minigraph 走配置恢复路径。
6. 当前脚本在普通配置迁移路径中会执行 config reload 或 config load_minigraph；这不是 ConfigDB 的最小扰动 Patch 回滚。

这意味着镜像升级必须同时管理“镜像启动项”和“配置迁移状态”，不能只保留旧镜像目录就认为回退安全。

## 2. 当前设备实际代码行为

### 2.1 config-setup backup

当前 /usr/bin/config-setup 中的 do_config_backup() 逻辑：

- 先执行 rm -rf /host/old_config。
- 再将 /etc/sonic 递归复制到 /host/old_config。
- 若 post-migration hook 目录存在，则复制到备份目录。
- 最后执行 pre-migration hooks。

安全影响：

- 每次执行 backup 都会先删除上一次 /host/old_config。
- 如果旧备份仍然是唯一可恢复副本，再执行一次 backup 就可能覆盖它。
- 因此，生产自动化必须先把旧备份复制到控制端或独立存储，并验证文件清单、权限、大小和哈希，再允许执行新的 config-setup backup。
- 不得把 config-setup backup 当作无副作用的只读命令。

本轮没有执行该命令。

### 2.2 rc.local 的迁移交接

当前 /etc/rc.local 的 first-boot 逻辑会：

- 检查 /host/old_config 是否存在。
- 将 /host/old_config 移动到 /etc/sonic/old_config。
- 清理嵌套的 /etc/sonic/old_config/old_config。
- 恢复特定的 unos 和 license 文件。
- 创建 /tmp/pending_config_migration。

这解释了为什么配置备份在安装阶段位于 /host，而新镜像启动后配置迁移代码从 /etc/sonic/old_config 读取。

### 2.3 config-setup.service

当前 systemd unit：

- Type=oneshot
- ExecStart=/usr/bin/config-setup boot
- After=rc-local.service、database.service、config-topology.service
- Requires=database.service、config-topology.service

因此，迁移不是在 Ansible SSH 会话里直接完成的，而是随新镜像启动，由系统启动服务完成。升级自动化必须等待启动服务完成，并检查其日志和最终配置状态。

### 2.4 当前平台的迁移文件清单

当前 /usr/bin/config-setup 的 do_config_migration() 明确列出：

- minigraph.xml
- snmp.yml
- acl.json
- port_config.json
- frr/
- telemetry/
- golden_config_db.json
- event_alarm_history.json
- license/
- .security/
- config_db.json（及多 ASIC 情况下对应 ConfigDB 文件）
- config_mgmt_db.json
- post-migration hooks

它会恢复这些文件，并在普通配置迁移路径中执行配置加载。当前脚本还对 warm boot 分支作了单独处理。

因此，配置备份清单不能只包含 config_db.json。特别是 FRR、SNMP、ACL、端口映射、Telemetry、License、厂商私有文件和应用配置都应纳入核查。

## 3. 当前设备现场检查结果

| 检查项 | 结果 |
|---|---|
| /usr/bin/config-setup | 存在，厂商修改版本 |
| /etc/rc.local | 存在，含 /host/old_config 迁移逻辑 |
| config-setup.service | enabled |
| /etc/config-setup | 当前不存在 |
| config-migration-pre-hooks.d | 当前不存在 |
| config-migration-post-hooks.d | 当前不存在 |
| /etc/sonic/old_config | 当前存在，包含历史配置文件目录 |
| /host/old_config | 当前不存在 |
| /tmp/pending_config_migration | 当前不存在 |
| /var/lib/config-setup | 当前不存在 |

解释：
- 当前没有 /host/old_config 和 pending_config_migration，说明本次只读检查时没有观察到正在等待处理的这类镜像迁移交接标志。
- /etc/sonic/old_config 是另一处目录，不能把它与安装阶段的 /host/old_config 混为一谈。
- 当前没有配置迁移 hook 目录，因此当前镜像下未发现可执行的 pre/post hook 脚本；目标镜像是否包含或新增 hooks，仍须单独检查。
- 只读取了目录和文件名，没有读取配置文件内容或凭据。

## 4. 对升级自动化流程的修正

升级前新增一组明确任务：

1. 记录当前 /etc/sonic 文件清单，不读取或输出秘密内容。
2. 记录 /etc/config-setup 及相关 hook 目录是否存在、脚本名称、权限和 SHA256。
3. 检查 /etc/rc.local 的镜像迁移交接逻辑。
4. 检查 config-setup.service 的依赖、启动顺序和执行结果。
5. 检查 /etc/sonic/old_config、/host/old_config 和 pending migration flags，区分当前配置、历史备份和待迁移状态。
6. 在控制端保存 ConfigDB、FRR、平台文件、厂商文件和应用私有配置的独立备份。
7. 归档旧 /host/old_config（若存在）后，才允许新一轮 installer backup 覆盖它。
8. 新镜像启动后，等待 config-setup.service 完成；读取 systemd 状态和 journal。
9. 对照迁移前后的文件清单、ConfigDB、FRR/BGP、端口映射、ACL、Telemetry 和业务状态。
10. 若启动迁移失败，不能直接假设旧镜像可用；必须验证旧镜像能否读取已经迁移或变更过的配置。

## 5. 新增自动化安全门槛

在镜像升级计划中增加：

- old_config_archive_verified：旧迁移备份已独立归档并校验。
- config_setup_hooks_audited：目标镜像迁移 hook 已审查。
- rc_local_handoff_audited：目标镜像 rc.local 迁移交接逻辑已审查。
- config_setup_service_verified：config-setup.service 启动流程已验证。
- migration_file_manifest_verified：迁移文件清单和哈希已验证。
- post_migration_health_verified：新镜像启动后配置迁移与业务状态已验证。

上述门槛未通过前，不允许将升级计划标记为可执行。

## 6. 官方设计与当前平台实现的区别

SONiC 官方 Config Setup 设计也定义了 /host/old_config、pre/post migration hooks 和新镜像启动时的配置恢复机制。但当前 NWS8420 上的脚本含有厂商特定文件清单、unos/license 恢复、updategraph 控制和 event alarm 恢复逻辑。

因此：
- 官方设计用于理解框架。
- 当前设备实际脚本用于确定本平台行为。
- 目标镜像中的实际脚本用于确定升级时真正执行的行为。
- 不能用 upstream 文档替代对厂商镜像脚本的审计。

## 7. 安全边界

本轮只读读取脚本和目录元数据。没有执行：
- config-setup backup
- config-setup boot
- config save / reload
- rm / cp / mv
- sonic-installer install
- 任何镜像切换或重启

当前设备继续保持原有配置和启动状态。


## 8. 额外高风险发现：备份复制失败可能没有被正确传递

继续对照当前 sonic-installer 和 config-setup 的真实代码，发现一个比“备份会覆盖旧目录”更严重的静态风险：

1. GRUB 的 install_image() 先运行镜像自带安装脚本，随后执行 grub-set-default 0。
2. sonic-installer 随后才调用 config-setup backup。
3. sonic-installer 的 run_command() 会检查 config-setup backup 的进程退出码。
4. 但当前 /usr/bin/config-setup 的 do_config_backup() 对 rm -rf 和 cp -ar 没有显式检查返回码，也没有在脚本开头启用 set -e。
5. 函数最后调用 run_hookdir。当前设备的 pre-migration hook 目录不存在，run_hookdir 在目录不存在时返回默认 exit_status=0。

因此，如果 /etc/sonic → /host/old_config 的复制因空间、I/O 或权限问题失败，而后续 hook 目录又不存在，config-setup backup 仍有可能以 0 退出；sonic-installer 便可能把备份当作成功处理。此时 GRUB 默认启动项已经先被改为新镜像。

这是基于代码控制流的静态风险判断，没有人为制造磁盘故障进行复现。不能将其表述为已发生故障，但必须纳入自动化安全控制。

### 对自动化流程的强制修正

- 不把 sonic-installer install 的退出码作为备份成功的唯一依据。
- 安装返回后、允许任何重启之前，独立检查 /host/old_config 是否存在。
- 对关键文件清单逐项验证，至少核对文件数量、总字节数、路径、权限和 SHA256。
- 将备份副本再归档到控制端或独立存储，并二次校验。
- 只有外部校验通过，才允许继续 Canary 启动流程。
- 如果校验失败，立即停止变更；先恢复旧镜像为持久默认启动项，再处理备份问题，不允许继续重启。
- 由于 install 本身可能先改 GRUB 默认项，执行器必须显式处理“安装完成但备份不完整”的中间状态。

该风险已经加入变更计划器的强制门槛：config_backup_error_handling_reviewed 和 config_backup_integrity_verified。
