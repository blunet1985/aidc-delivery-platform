# GRUB one-shot boot strategy and rollback verification V0.8

日期：2026-12-15

## 1. 本轮关键发现

在真实参考设备 NWS8420 上，进一步核对了以下内容：

- /host/grub/grub.cfg
- /host/grub/grubenv
- /usr/local/lib/python3.9/dist-packages/sonic_installer/main.py
- /usr/local/lib/python3.9/dist-packages/sonic_installer/bootloader/grub.py
- /usr/local/lib/python3.9/dist-packages/sonic_installer/bootloader/bootloader.py
- /etc/rc.local
- /usr/bin/config-setup
- /lib/systemd/system/config-setup.service

没有执行任何启动项写入或重启命令。

## 2. 当前真实 GRUB 状态

当前设备 GRUB 菜单顺序：

| GRUB / sonic-installer 镜像索引 | 镜像 |
|---:|---|
| 0 | SONiC-OS-evex_nos_1.0.2_8b4685d68 |
| 1 | SONiC-OS-huaqin.0-9ea755cd4 |

ONIE 菜单位于两条 SONiC 镜像之后。

当前 grubenv：

    saved_entry=0

当前没有 next_entry。

当前 grub.cfg 的核心逻辑：

    if [ "${saved_entry}" ]; then
        set default="${saved_entry}"
    fi
    if [ "${next_entry}" ]; then
        set default="${next_entry}"
        unset next_entry
        save_env next_entry
    fi

这说明：
- saved_entry 是持久默认启动项。
- next_entry 优先于 saved_entry。
- GRUB 选择 next_entry 后，会先清除并保存 next_entry，再进入所选菜单项。
- 如果 GRUB 环境块可正常写入，则一次性启动项不会影响后续持久默认项。

## 3. sonic-installer 实际实现

当前 GRUB backend：

- get_installed_images() 从 grub.cfg 中按顺序收集 SONiC-OS 菜单项。
- set_default_image() 使用 grub-set-default。
- set_next_image() 使用 grub-reboot。
- install_image() 先执行镜像安装脚本，再执行 grub-set-default 0。
- verify_next_image() 继承基类逻辑，只检查所选 image 目录是否存在。

因此：
1. 安装新镜像后，不能假设原来的 saved_entry 仍指向旧镜像。
2. verify-next-image 不是内核、initrd、配置迁移、容器或数据面启动验证。
3. grub-reboot 写入 next_entry 后必须独立读取 grubenv 回查；sonic-installer 命令成功不能代替读回验证。
4. 必须确认 GRUB 在启动时能成功执行 save_env next_entry，否则 one-shot 可能无法被消费，存在重复启动候选镜像的风险。

### 3.1 厂商镜像特殊分支

当前 main.py 还存在 SONiC Huawei RPM Package 特殊标记分支：
- 检测到该标记后，直接执行镜像文件。
- 成功后提前 return。
- 不继续走标准 GRUB install_image、config-setup backup 和 package migration 代码。

所以不能仅凭文件扩展名或镜像版本推断安装路径。必须先检查镜像头标记和对应厂商安装脚本。对该分支，在没有拿到目标镜像并完成静态审查前，不设计自动执行流程。

## 4. 更安全的 Canary 启动策略

标准 sonic-installer 安装后，默认启动项可能已被设为新镜像。建议在专用实验设备验证以下策略：

1. 安装前采集当前镜像、GRUB 菜单顺序、grubenv、grub.cfg 哈希和配置备份。
2. 安装完成后重新解析菜单，不能沿用安装前的数字索引。
3. 使用 sonic-installer set-default <旧镜像> 将旧镜像设置为持久默认项。
4. 使用 sonic-installer set-next-boot <新镜像> 设置新镜像只启动一次。
5. 读取 grubenv，确认 saved_entry 指向旧镜像、next_entry 指向新镜像。
6. 确认镜像路径存在，并且所有配置备份、镜像兼容、OOB 和审批门槛通过。
7. 只授权一次重启。
8. 新镜像启动后，先检查 Current、saved_entry 和 next_entry，再执行系统与业务健康检查。
9. 只有健康检查和流量验证全部通过，才执行 sonic-installer set-default <新镜像>，将新镜像正式提交为持久默认项。

如果候选镜像在 GRUB 选择后无法启动，或启动后健康检查失败，下一次启动应回到 saved_entry 指向的旧镜像。实际设备仍需通过专用实验验证 GRUB 环境块的写入与启动时消费行为。

## 5. 配置回退的额外证据

在当前参考设备上执行只读检查：

    findmnt -T /etc/sonic

结果显示当前 /etc/sonic 位于 OverlayFS，upperdir 指向：

    /host/image-evex_nos_1.0.2_8b4685d68/rw

同时只读取目录元数据，观察到：

- evex 镜像有独立的 rw/work 目录，并在其 upperdir 下存在自己的 /etc/sonic/config_db.json。
- huaqin 镜像也有独立的 rw/work 目录，并在其 upperdir 下存在自己的 /etc/sonic/config_db.json。

这说明当前设备的配置写层按镜像分开存放，为回到旧镜像保留原镜像配置层提供了结构基础。

但这仍然不是 A→B→A 成功回退的证明。必须在专用设备上实际启动旧镜像，确认旧版本读取到的是原有配置、FRR 和平台文件，而不是只凭目录结构推断成功。

## 6. 新增 POC

新增 grub_boot_planner.py：
- 解析 GRUB 菜单顺序。
- 解析 saved_entry / next_entry。
- 检查 grub.cfg 是否实现 saved_entry、next_entry 覆盖、清除和保存。
- 检查 sonic-installer 的镜像过滤索引与 GRUB 菜单索引是否一致。
- 生成“旧镜像持久默认 + 新镜像一次性启动”的计划。
- 模拟候选启动失败、健康检查失败和成功提交。
- 不调用任何设备命令，不修改启动项。

新增 10 项测试，覆盖菜单顺序、索引、pending next_entry、缺失 saved_entry、菜单交错、GRUB 语义、启动失败、健康检查失败和成功提交。

## 7. 本轮新增安全门槛

变更计划器新增：
- 启动器类型和启动配置核验；
- SONiC 镜像菜单顺序与安装器索引映射核验；
- GRUB 环境块写入与回读验证；
- one-shot next_entry 消费验证；
- 旧镜像回退验证；
- 镜像配置层隔离或外部恢复路径验证；
- 新镜像健康后才提交持久默认项的策略验证。

## 8. 当前限制

- 当前无目标升级镜像文件。
- 当前未对 GRUB 执行 grub-set-default 或 grub-reboot。
- 当前未重启设备。
- 当前未验证 GRUB env block 在真实重启过程中的写入消费行为。
- 当前未执行 A→B→A 配置迁移回退实验。
- 当前旧 Huaqin 镜像仅作为已安装镜像存在，不能因此认定它是已验证可用的回退镜像。

## 9. 参考资料

- SONiC Installer 用户手册：安装镜像、列出镜像、设置默认镜像和一次性启动镜像。
- GNU GRUB：default / saved entry 机制。
- grub-reboot 手册：设置仅下一次启动生效的菜单项。
- SONiC Config Setup：镜像升级配置备份与启动时迁移。
