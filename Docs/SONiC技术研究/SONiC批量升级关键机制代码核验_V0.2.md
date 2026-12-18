# SONiC 批量升级关键机制代码核验 V0.2

日期：2026-12-15  
范围：在 V0.1 的只读实测基础上，进一步读取当前设备安装的 sonic-installer、GRUB Bootloader 和 Warm/Fast Reboot 脚本。没有执行任何写操作或重启。

## 1. 本轮新增的关键发现

### 1.1 当前设备使用 ONIE + GRUB，不是 U-Boot

/host/machine.conf 明确包含 onie_platform，GRUB 菜单和 grubenv 均可读取。因此，本设备的镜像切换应按当前 GRUB 实现分析，不应套用 U-Boot 平台的启动槽位行为。

当前 GRUB 菜单顺序：

| 菜单序号 | 镜像 |
|---:|---|
| 0 | SONiC-OS-evex_nos_1.0.2_8b4685d68 |
| 1 | SONiC-OS-huaqin.0-9ea755cd4 |
| 2 | ONIE |

当前 grubenv：saved_entry=0。当前 /proc/cmdline 也指向 evex_nos_1.0.2_8b4685d68。

### 1.2 一个必须纳入批量升级设计的高风险行为：install 会直接改变默认启动镜像

已读取当前设备 sonic_installer 的实际 Python 实现：

- 新镜像安装时，GRUB installer 的 install_image() 在完成镜像安装后执行 grub-set-default 0。
- 如果待安装镜像已经存在，sonic-installer install 也会直接把该镜像设置为默认启动镜像。
- set-default 使用 grub-set-default，改变后续启动的持久默认项。
- set-next-boot 使用 grub-reboot，设置下一次启动的一次性选择项。

因此，不能简单地把“安装镜像”理解为“只把镜像放入备用分区，等验证通过后再切换”。在当前通用 GRUB 实现中，安装过程本身就可能先把新镜像设成默认启动项。

**推荐的 Canary 启动策略（只作为实验设计，尚未在设备执行）：**

1. 记录当前镜像、GRUB 菜单顺序、saved_entry 和 grubenv。
2. 安装目标镜像后，重新读取菜单顺序，不能假设新镜像永远是序号 0。
3. 将旧镜像设为持久默认项。
4. 将新镜像设为下一次启动的一次性目标。
5. 再次读取 sonic-installer list 和 grubenv，核对下一次启动目标与持久默认项。
6. 完成流量 Drain 和维护窗口确认后，才执行重启。
7. 新镜像启动并通过完整健康检查后，再把新镜像设为持久默认项，完成 Commit。
8. 如果新镜像启动后业务检查失败，选择旧镜像并恢复；如果新镜像无法启动导致管理面不可达，必须使用 OOB Console/Bootloader 恢复。

重要限制：GRUB 的一次性启动项并不等于“新镜像启动失败后一定会自动回到旧系统并恢复业务”。失败发生在内核或系统服务阶段时，设备可能停在启动故障状态，需要带外控制台介入。必须在隔离设备上验证真实失败场景。

### 1.3 verify-next-image 的实际验证范围比命令名称窄

当前 GRUB 平台没有重写 verify_next_image()；它继承基类实现，核心判断是目标镜像目录是否存在。

因此，当前实测返回的 “Image successfully verified” 只代表 Next 指向的镜像路径存在，**不代表镜像文件校验和正确、不代表内核能够启动、不代表容器能正常启动，更不代表 SAI/SDK/ASIC 兼容**。

批量升级控制器必须另行执行：
- 镜像 SHA256 / 签名校验；
- 镜像构建版本和平台元数据校验；
- Platform、HwSKU、ASIC、SAI、SDK 配套关系校验；
- 安装后文件/目录完整性检查；
- 重启后的真实运行态与业务检查。

### 1.4 sonic-installer 的平台校验也不能替代版本兼容性验证

当前 GRUB 实现的 verify_image_platform() 主要检查目标镜像是否包含当前 Platform 对应的 ASIC 平台标识。代码还存在兼容分支：若无法从镜像中提取 platforms_asic 列表，会返回 True 以保持旧行为。

这不等于已经验证目标镜像对当前 HwSKU、Tomahawk 5、SAI 1.12.0 和 SDK 6.5.29 的完整兼容性。版本配对矩阵仍然必须由设备厂商/构建发布信息和实验验证确定。

### 1.5 当前安装程序存在厂商镜像专用分支

当前 sonic-installer 检测镜像文件头是否包含 “SONiC Huawei RPM Package”。如果命中，它会直接执行镜像自带安装脚本，然后提前返回，不再走后面的通用安装逻辑。

这意味着不同目标镜像可能走不同安装路径。正式批量升级前必须先识别目标镜像类型，确认：
- 是否走通用 SONiC installer；
- 是否走厂商自带安装器；
- 平台校验、配置备份、配置迁移和软件包迁移分别由哪一侧负责；
- 安装器是否修改 GRUB 默认项，以及失败时如何恢复。

不能把社区 SONiC 的通用安装步骤直接当成厂商镜像的完整流程。

### 1.6 配置迁移是升级链路的一部分，不是升级后的附属工作

通用安装流程默认执行 config-setup backup，并根据目标镜像能力执行软件包迁移；只有显式指定 skip_migration 或 skip-package-migration 才会跳过相应步骤。

SONiC 配置迁移设计说明，新镜像启动时会恢复 /etc/sonic 备份，并通过 pre/post migration hooks 处理某些不在 ConfigDB 中的应用配置。

所以升级回退必须同时考虑：
- 新镜像是否改变 ConfigDB schema；
- /etc/sonic 文件迁移是否可逆；
- 应用自有配置是否通过 hooks 备份/恢复；
- 软件包版本是否能回退；
- 旧镜像能否读取迁移后的配置。

旧镜像仍在磁盘上，不代表它一定能无损读取新版本已经迁移过的配置。必须做版本 A→B→A 的回退实验。

## 2. 对 V0.1 升级流程的修正

V0.1 中“安装目标镜像，验证通过后再设置默认镜像”的表述不适用于当前通用 GRUB 安装器，因为安装动作可能已经把目标镜像设为默认项。

修正后的控制原则是：

- 先识别安装器类型和实际行为；
- 安装后立即核对 GRUB 菜单和 grubenv；
- 在 Canary 验证阶段，让旧镜像继续保持持久默认项；
- 新镜像只作为一次性启动目标；
- 新镜像启动并通过健康检查后，再提交为持久默认项；
- 任何时候都保留可用旧镜像和 OOB 恢复路径。

以上流程需要在专用实验设备上验证，不能在当前 spine 参考设备上执行。

## 3. 当前已确认与未确认

| 项目 | 状态 |
|---|---|
| 当前使用 ONIE + GRUB | 已确认 |
| GRUB 菜单与 saved_entry | 已只读读取 |
| install 会设置默认启动项 | 已从当前安装器代码确认 |
| set-next-boot 使用 grub-reboot | 已从当前安装器代码确认 |
| set-default 使用 grub-set-default | 已从当前安装器代码确认 |
| verify-next-image 仅检查镜像目录存在 | 已从继承实现确认 |
| 当前历史镜像的准确版本与构建来源 | 未确认 |
| 目标新镜像走通用还是厂商安装分支 | 未确认，尚无目标镜像文件 |
| 配置迁移 A→B→A 是否可逆 | 未验证 |
| 新镜像启动失败后是否自动回到旧镜像 | 未验证 |
| 新镜像在 Tomahawk 5 / SAI / SDK 组合上的业务兼容性 | 未验证 |
| Warm/Fast Reboot 是否保持当前网络业务连续 | 未验证 |

## 4. 下一步实验优先级

1. 获取一个明确的目标镜像，先在控制端读取镜像头、版本、平台、HwSKU/ASIC/SAI/SDK 元数据并计算 SHA256，不安装。
2. 确认该镜像的安装分支和安装脚本行为，检查是否会覆盖默认启动项、是否执行配置迁移。
3. 在专用设备上演练 GRUB 菜单、saved_entry、一次性 next_entry 的变化。
4. 执行 A→B 启动验证、B→A 回退验证，并覆盖“新镜像无法启动”和“能启动但业务异常”两类故障。
5. 再把单机流程封装为 Ansible 设备级任务，由 Python 状态机实施 Canary、批次控制和失败熔断。

## 5. 安全声明

本轮只读取脚本、GRUB 配置、镜像清单和系统元数据；没有执行 sonic-installer install、set-next-boot、set-default、remove、cleanup，也没有执行任何 reboot。当前设备的启动选择项和业务配置保持不变。


### 1.7 历史镜像的身份进一步确认

只读读取历史镜像目录中的 sonic-environment，确认：

- SONIC_VERSION=huaqin.0-9ea755cd4
- PLATFORM=x86_64-huaqin-ns8420-hq-r0
- HWSKU=NS8420-128Q1A
- ASIC_TYPE=broadcom

因此，这个历史镜像与当前设备的平台、HwSKU 和 ASIC 类型一致，是一个值得进一步验证的回退候选镜像；但其 SAI/SDK 版本、FRR 版本、配置 schema 和业务兼容性尚未确认，暂时不能标记为“已验证可回退”。