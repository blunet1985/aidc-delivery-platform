# AIDC V3.0 · 联合架构定稿与离线联调包

双击 index.html 可离线查看。给 Gemini 传整个 ZIP，先读 04_GEMINI_P0.txt。本轮只交 P0-A 离线验证，不改运行服务和设备。

- 01_ARCHITECTURE.md 记录整体设计、两个入口的收敛方式和现场放行条件。
- 02_CONTRACT.md 定义两端数据交接、返回报告、字段管理范围和恢复边界。
- 03_P0_ACCEPTANCE.md 列出双方分工及 G01–G16。首批只做 G01–G06。
- 04_GEMINI_P0.txt 是可直接转交的任务书。
- 05_REFERENCE.md 记录 Codex 对本次四机输入的离线复核。
- sample/ 包含原 V1.3 样例的工程表、意图、映射、候选、参考画像及本次新建的 bundle.json。
- SHA256SUMS 校验本包文件。样例在两端核对时以 bundle.json 原始字节摘要为准。

文档及示例只定义开发与验收依据。没有授权、实物绑定、真实运行快照、可执行变更或生产配置。不得将任何候选直接发给设备。
