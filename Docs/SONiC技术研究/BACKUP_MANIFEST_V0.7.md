# SONiC 配置备份完整性校验工具 V0.7

日期：2026-12-15

## 1. 背景

当前设备的 config-setup backup 逻辑存在静态代码风险：复制失败没有显式检查，当前 pre-migration hook 目录又不存在，函数可能仍返回 0。因此，不能仅凭 sonic-installer install 返回成功，就认定 /host/old_config 完整。

## 2. 工具功能

backup_manifest.py 只针对已经安全暂存到控制端的备份目录工作：

- 递归扫描目录。
- 记录相对路径、文件类型、权限模式、文件大小。
- 对普通文件计算 SHA256。
- 对符号链接记录链接目标，不跟随链接读取外部目标。
- 默认要求 config_db.json、sonic-environment、sonic_version.yml。
- 可通过 --required 增加 frr/frr.conf、port_config.json、snmp.yml 等平台要求。
- 创建 manifest 后可再次 verify，检查文件缺失、额外文件、内容变化、权限变化和符号链接变化。

## 3. 使用方式

创建清单：

    python3 backup_manifest.py create --root /path/to/staged/old_config --output /path/to/manifests/leaf01.json --required frr/frr.conf

复核清单：

    python3 backup_manifest.py verify --root /path/to/staged/old_config --manifest /path/to/manifests/leaf01.json

manifest 输出目录必须位于备份根目录之外，避免清单自身被纳入扫描。

## 4. 安全边界

- 不连接交换机。
- 不执行 scp/rsync。
- 不调用 config-setup backup。
- 不读取或打印文件内容。
- 只在控制端已暂存的目录上运行。
- SHA256 只证明本次扫描的副本与 manifest 一致，不证明备份源本身正确，也不证明备份内容可被旧版本读取。

## 5. 验证

单元测试覆盖：
- 创建并验证清单。
- 文件内容变化检测。
- 必需文件缺失检测。
- 额外文件检测。
- 防止将 manifest 写入备份根目录。

必须与配置迁移兼容性实验、旧镜像启动测试和业务健康检查结合使用，不能单独作为可回退证明。
