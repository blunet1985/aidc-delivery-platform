# SONiC 镜像元数据检查器 V0.6

日期：2026-12-15

## 1. 目的

当前设备没有提供一个明确的待升级镜像文件，因此本轮没有进行安装实验。为后续拿到目标镜像后快速完成静态审查，新增本地 image_inspector.py。

## 2. 检查内容

- 镜像文件大小。
- 镜像 SHA256。
- 镜像头中的 image_version。
- shell 前缀后的 exit_marker。
- tar payload 中 installer/platforms_asic 文件。
- 指定目标 Platform 是否出现在镜像支持列表中。
- 是否存在当前安装器识别的 SONiC Huawei RPM Package 特殊标记。

## 3. 安全约束

- 只以普通文件方式读取目标镜像。
- 不执行镜像脚本。
- 不安装镜像。
- 不连接交换机。
- 不修改 GRUB 或其他启动项。
- 如果找不到 exit_marker、tar payload 或 platforms_asic，状态为 INCOMPLETE_FAIL_CLOSED。
- 如果出现 vendor-specific marker，提示必须单独审查厂商安装器分支。

## 4. 重要限制

平台清单匹配只证明镜像声明支持该 Platform，不代表完整硬件兼容性。

工具不会仅凭 platforms_asic 就判定：
- HwSKU 一定兼容；
- Tomahawk 5 / ASIC 配置兼容；
- SAI/SDK 版本兼容；
- 配置迁移可逆；
- BGP、PFC、ECN、ACL、队列和业务流量正常。

这些必须结合目标镜像内的版本元数据、厂商发布说明、构建信息和实验结果进一步确认。

## 5. 测试

单元测试使用合成的 ONIE 风格 shell + tar payload 文件，覆盖：
- 版本和平台清单提取；
- SHA256 输出；
- 平台不匹配；
- 厂商特殊标记；
- 缺少平台清单时 fail-closed；
- 文件不存在时拒绝。

所有测试不使用真实镜像，也不执行任何安装操作。
