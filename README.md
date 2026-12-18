# AIDC 工程交付自动化平台 (AIDC Network Delivery Platform)

面向 AI 智算中心（RoCEv2 无损以太网 / SONiC 白盒交换机）的工程规划、离线契约校验与自动化交付平台。

- **零第三方依赖**：100% 基于 Python 3.10+ 标准库即可在 Windows / Linux / WSL / macOS 直接运行。
- **双轨安全边界**：默认开启本地离线安全模式（自动锁定真机扫描与配置下发写入口），支持从工勘 Excel 工作簿、拓扑意图 Schema、128 口硬件面板丝印账本到候选 `ConfigDB` 的端到端确定性一致性审计。

---

## 一、 目录结构

```text
aidc-delivery-platform/
├── SourceCode/                  # 项目核心源码与一键启动入口
│   ├── 启动平台.bat              # [Windows] 双击启动本地 Web 控制台并打开浏览器
│   ├── 一键自检.bat              # [Windows] 双击运行离线工程包导入审计 + 50 项单元测试
│   ├── start.sh                 # [Linux / WSL / macOS] 启动脚本
│   ├── app.py                   # 统一命令行与 Web 服务入口
│   ├── aidc_v3_p0/              # V3.0 离线制品包导入与跨制品语义一致性审计引擎
│   ├── aidc_pipeline/           # Web 控制台、双轨编译器、128 口面板丝印账本与 Stage 00 纳管模块
│   ├── sonic_change/            # SONiC 变更分批规划、状态机、GRUB 单次引导回退与备份清单校验
│   ├── data/                    # 128 口硬件画像、标准四机工程样例包与脱敏 Ansible 模板
│   └── tests/                   # 统一单元测试套件（共 50 项离线验收与变异反例测试）
│
└── Docs/                        # 架构设计、接口契约与技术研究文档
    ├── V3.0统一架构设计书.html    # 浏览器直接打开阅读的统一架构设计书
    ├── 01_ARCHITECTURE.md       # V3.0 总体架构规范
    ├── 02_CONTRACT.md           # 模块与制品接口契约 (3.0-p0.1)
    ├── 03_P0_ACCEPTANCE.md      # P0 离线验收标准 (G01-G16)
    ├── SONiC技术研究/            # SONiC 批量升级、备份恢复与数据模型核验笔记
    └── 测试与评审报告/            # 交叉代码评审返工记录与成功/失败审计报告样本
```

---

## 二、 快速上手（克隆即跑）

```bash
git clone https://github.com/blunet1985/aidc-delivery-platform.git
cd aidc-delivery-platform/SourceCode
```

### 1. 启动本地 Web 交付控制台
- **Windows**：直接双击 `SourceCode/启动平台.bat`
- **命令行（跨平台）**：
  ```bash
  python app.py
  ```
  启动后浏览器访问 `http://localhost:8788`（若在无桌面终端运行可加 `--no-browser`）。

### 2. 运行全量离线审计与 50 项单元测试
- **Windows**：直接双击 `SourceCode/一键自检.bat`
- **命令行（跨平台）**：
  ```bash
  python -B app.py --check
  ```

### 3. 单独运行 V3.0 工程样例离线导入并输出报告
```bash
python -B app.py --import
```
执行后将在 `SourceCode/out/import_report.json` 生成完整的离线设计一致性审计报告。

---

## 三、 核心能力概览

1. **跨制品双向语义投影校验（V3.0 P0-A）**：对 `Engineering_Plan.xlsx` 九张业务工作表、`engineering.json`、`engineering_intent.json`（Draft 2020-12 Schema）、`mapping.json`、`hardware_profile.reference.json` 及各交换机候选 `config_db.candidate.json` 进行双向差集与引用完整性核验（涵盖端口丝印/lanes/速率、接入 VLAN、`/31` 互联地址、BGP 邻居/地址族及策略图驱动的 PFC/WRED/Scheduler/Buffer-PG/PFC-WD/DSCP 映射）。
2. **128 口高密白盒硬件账本与 Subgroup 拆口约束**：精确建模 `1x400G` / `2x200G` 面板笼位丝印、ASIC lanes 及成对 Subgroup 拆口硬件约束，杜绝丝印碰撞与越界拆口。
3. **SONiC 变更与升级安全机制**：提供离线金丝雀（Canary）故障域分批规划、GRUB `next_entry` 单次引导回退规划及配置备份清单完整性校验。
