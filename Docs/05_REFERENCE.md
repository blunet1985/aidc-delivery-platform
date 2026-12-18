# 样例离线核对记录

2026-12-17 · Codex 复核存档数据 · 未连接设备

原审查包 17 项清单校验通过。本包选取 9 份源文件，逐字节复核后另附匹配的参考画像。意图 v1.1 通过 Schema 校验。工程表、映射、意图和候选中的交换机端口一致。以下表格来自样例的逻辑设计，不代表现场插线。

| 链路 | A 端 | Z 端 | 业务 |
|---|---|---|---|
| LNK-0001 | pod_1_endpoint_1 NIC1 | pod_1_leaf_1 DGE1 / Ethernet0 | VLAN 100 |
| LNK-0002 | pod_1_endpoint_1 NIC2 | pod_1_leaf_2 DGE1 / Ethernet0 | VLAN 100 |
| LNK-0003 | pod_1_endpoint_2 NIC1 | pod_1_leaf_1 DGE2 / Ethernet4 | VLAN 100 |
| LNK-0004 | pod_1_endpoint_2 NIC2 | pod_1_leaf_2 DGE2 / Ethernet4 | VLAN 100 |
| LNK-0005 | pod_1_endpoint_3 NIC1 | pod_1_leaf_1 DGE3 / Ethernet8 | VLAN 100 |
| LNK-0006 | pod_1_endpoint_3 NIC2 | pod_1_leaf_2 DGE3 / Ethernet8 | VLAN 100 |
| LNK-0007 | pod_1_endpoint_4 NIC1 | pod_1_leaf_1 DGE4 / Ethernet12 | VLAN 100 |
| LNK-0008 | pod_1_endpoint_4 NIC2 | pod_1_leaf_2 DGE4 / Ethernet12 | VLAN 100 |
| LNK-0009 | pod_1_leaf_1 DGE5 / Ethernet16 | spine_1 DGE1 / Ethernet0 | 192.0.2.0/31 ↔ 192.0.2.1/31 |
| LNK-0010 | pod_1_leaf_1 DGE6 / Ethernet20 | spine_2 DGE1 / Ethernet0 | 192.0.2.2/31 ↔ 192.0.2.3/31 |
| LNK-0011 | pod_1_leaf_2 DGE5 / Ethernet16 | spine_1 DGE2 / Ethernet4 | 192.0.2.4/31 ↔ 192.0.2.5/31 |
| LNK-0012 | pod_1_leaf_2 DGE6 / Ethernet20 | spine_2 DGE2 / Ethernet4 | 192.0.2.6/31 ↔ 192.0.2.7/31 |

4 份候选覆盖 16 个唯一交换机端口、8 个逻辑 NIC 槽位和 8 条 BGP 邻居配置。4 口 PFC 5，12 口 PFC 3。4 台候选均有 hostname 字段，均需保护。尚未做现场身份、接线、配置生效或性能验证。

样例来源为 D:/AIDC_Topology_Plans/AIDC_QoS_13_20261217_161938_203572/review.zip。原审查包摘要见 sample/bundle.json。这里未执行待开发的 Gemini 导入器和故障注入测试。
