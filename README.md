# AIDC 工程交付自动化平台 (AIDC Network Delivery Platform)

面向 AI 智算中心（RoCEv2 无损以太网 / SONiC 白盒交换机）的工程规划、离线契约校验与自动化交付平台。

- **零第三方依赖**：基于 Python 3.10+ 标准库即可在 Windows / Linux / WSL / macOS 直接运行。
- **离线安全默认锁定**：默认开启本地离线安全模式，支持从工勘 Excel 工作簿、拓扑意图 Schema、128 口硬件面板丝印账本到候选 `ConfigDB` 的端到端一致性审计与可视化交付编排。

---

## 一、 目录结构

```text
AIDC工程交付自动化/
├── SourceCode/                  # 项目运行时源码与一键启动入口
│   ├── 启动平台.bat              # [Windows] 双击启动本地 Web 控制台
│   ├── 一键自检.bat              # [Windows] 双击运行离线工程包审计 + 50 项单元测试
│   ├── start.sh                 # [Linux / WSL / macOS] 启动脚本
│   ├── app.py                   # 统一命令行与 Web 服务总入口
│   ├── aidc_v3_p0/              # V3.0 离线制品包导入与跨制品语义一致性审计引擎
│   ├── aidc_pipeline/           # Web 控制台、编译器、128 口硬件丝印账本与纳管编排模块
│   ├── sonic_change/            # SONiC 变更状态机、GRUB 单次引导回退与备份清单校验模块
│   ├── data/                    # 128 口硬件表、标准四机工程样例与 Ansible 只读预检模板
│   └── tests/                   # 统一自动化单元测试套件（50 项）
│
└── Docs/                        # 软件说明与架构规范文档
    ├── 快速使用手册.md           # 安装要求、三种运行模式与模块说明
    ├── 架构设计总览.html         # 浏览器直接打开阅读的可视化架构设计书
    ├── 系统架构说明.md           # V3.0 总体架构与安全边界规范
    ├── 数据与接口规范.md         # 工程制品包、状态与接口数据契约
    └── 离线校验验收标准.md       # G01-G16 校验门禁与验收标准
```

---

## 二、 快速启动

```bash
git clone https://github.com/blunet1985/aidc-delivery-platform.git
cd aidc-delivery-platform/SourceCode

# 1. 运行全量离线导入校验与 50 项单元测试
python -B app.py --check

# 2. 启动本地 Web 控制台（Windows 用户可直接双击 SourceCode/启动平台.bat）
python app.py
```

详细用法请参阅 [`Docs/快速使用手册.md`](Docs/快速使用手册.md)。
