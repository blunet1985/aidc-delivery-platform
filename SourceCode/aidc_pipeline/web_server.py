"""Unified Web UI & HTTP Pipeline Controller V2.5 (Stage 00 ZTP/Non-ZTP + One-Prompt LLM + Canary Rollout)."""

from __future__ import annotations

import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
import json
import sys
from typing import Any
import zipfile

from .compiler import (
    ProjectValidationError,
    build_quick_clos_project,
    compile_project,
    default_roce_global_policy,
)
from .executor_inspector import (
    ExecutionError,
    inspect_switches,
    list_inventory_hosts,
    preflight_diff,
    push_to_switches,
    rollback_last_push,
)
from .hardware_ledger import PortResolutionError, load_128port_ledger
from .llm_orchestrator import (
    build_remediation_workorder,
    commit_git_audit,
    execute_approved_canary_rollout,
    parse_natural_language_intent,
    prepare_delivery_plan_with_token,
)
from .stage0_onboarding import (
    build_sonic_ztp_json,
    build_sonic_ztp_provision_script,
    check_factory_clean,
    generate_ztp_dnsmasq_template,
    load_ztp_registry,
    load_ztp_sn_bindings,
    register_ztp_callback,
    restore_pre_sanitize_backup,
    sanitize_to_baseline,
    save_ztp_sn_bindings,
    scan_non_ztp_switches,
)


def build_live_sandbox_preset() -> dict[str, Any]:
    """Safe preset mapped to unused DGE121 (Ethernet480) & DGE122 (Ethernet484) on 198.51.100.29."""
    return {
        "project_name": "NWS8420_Live_ClosedLoop_Sandbox",
        "devices": [
            {
                "device_id": "leaf_1",
                "role": "leaf",
                "hostname": "spine",
                "asn": 6666664,
                "loopback0": "",
                "router_id": "172.31.11.2",
                "vrf": "Vrf_aidc_100",
                "ansible_host": "switch",
            },
            {
                "device_id": "spine_1",
                "role": "spine",
                "hostname": "aidc-remote-spine",
                "asn": 6666660,
                "loopback0": "10.255.0.11/32",
                "router_id": "10.255.0.11",
                "vrf": "Vrf_aidc_100",
                "ansible_host": "",
            },
            {
                "device_id": "server_1",
                "role": "server",
                "hostname": "gpu-server-01",
            },
        ],
        "links": [
            {
                "link_id": "LNK-0001",
                "kind": "fabric_l3",
                "speed_gbps": 100,
                "a_device": "leaf_1",
                "a_port": "DGE121",
                "a_ip": "172.31.11.2/31",
                "z_device": "spine_1",
                "z_port": "DGE121",
                "z_ip": "172.31.11.3/31",
                "vrf": "Vrf_aidc_100",
                "subinterface_vlan": 0,
                "delay_up_s": 2,
                "roce_enabled": True,
                "monitor_group": 60,
            },
            {
                "link_id": "LNK-0002",
                "kind": "access_l2",
                "speed_gbps": 100,
                "a_device": "server_1",
                "a_port": "NIC1",
                "a_ip": "",
                "z_device": "leaf_1",
                "z_port": "DGE122",
                "z_ip": "",
                "vlan_id": 3920,
                "tagging_mode": "untagged",
                "portchannel": "PortChannel60",
                "portchannel_mac": "00:00:22:22:60:01",
                "svi_ip": "172.31.20.1/24",
                "svi_vrf": "Vrf_aidc_100",
                "svi_mac": "00:00:11:11:39:20",
                "svi_proxy_arp": True,
                "svi_arp_direct_route": True,
                "storm_control_pps_zero": True,
                "delay_up_s": 0,
                "roce_enabled": False,
                "monitor_group": 60,
            },
        ],
        "global_policy": default_roce_global_policy(),
    }


def package_zip_bytes(compiled: dict[str, Any]) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("cabling_cutsheet.csv", compiled["cabling_csv"].encode("utf-8-sig"))
        zf.writestr("deploy_playbook.yml", compiled["ansible_playbook_yaml"].encode("utf-8"))
        zf.writestr("stage0_ztp_dnsmasq.conf", generate_ztp_dnsmasq_template().encode("utf-8"))
        zf.writestr(
            "project_compiled.json",
            (json.dumps(compiled, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        )
        for dev_id, b in compiled["per_device"].items():
            zf.writestr(
                f"patches/{dev_id}_config_db.patch.json",
                (json.dumps(b["config_db_patch"], ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
            )
            cli_lines = ["# Pre-merge CLI"] + b["pre_cli"] + ["", "# Post-merge CLI"] + b["post_cli"]
            zf.writestr(f"cli/{dev_id}_ordered_cli.sh", ("\n".join(cli_lines) + "\n").encode("utf-8"))
    return buf.getvalue()


UI_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AIDC 网络工程自动化交付平台 V2.5 (ZTP双入口 + 一句话闭环版)</title>
<style>
  :root { --navy:#0f2e4a; --blue:#0b66a3; --teal:#007a63; --amber:#b56200; --red:#b42318; --bg:#f0f4f8; --border:#d5e0eb; }
  * { box-sizing:border-box; }
  body { margin:0; font:13.5px/1.5 system-ui,-apple-system,"Microsoft YaHei",sans-serif; background:var(--bg); color:#162e45; }
  header { background:var(--navy); color:#fff; padding:14px 24px; display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; border-bottom:3px solid #00bfa5; }
  header h1 { margin:0; font-size:17px; }
  header small { color:#7ce8d4; font-size:11.5px; letter-spacing:1px; }
  .wrap { max-width:1640px; margin:14px auto; padding:0 16px; display:grid; grid-template-columns:1fr; gap:13px; }
  .top-grid { display:grid; grid-template-columns:460px 1fr; gap:14px; }
  .s0-grid { display:grid; grid-template-columns:1fr 1.2fr; gap:14px; }
  @media (max-width: 1180px) { .top-grid, .s0-grid { grid-template-columns:1fr; } }
  .card { background:#fff; border:1px solid var(--border); border-radius:10px; padding:14px 18px; box-shadow:0 1px 2px rgba(0,0,0,.04); }
  h2 { margin:0 0 9px; font-size:14.5px; color:var(--navy); border-bottom:1px solid var(--border); padding-bottom:6px; display:flex; justify-content:space-between; align-items:center; }
  h3 { margin:10px 0 6px; font-size:12.5px; color:#2b4d6e; }
  .g2 { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
  .g3 { display:grid; grid-template-columns:1fr 1fr 1fr; gap:8px; }
  .g4 { display:grid; grid-template-columns:repeat(4,1fr); gap:8px; }
  label { display:block; font-size:11.5px; font-weight:600; color:#3a5875; margin-bottom:3px; }
  input, select { width:100%; padding:5px 8px; border:1px solid #bfd0e0; border-radius:5px; font-size:12.5px; }
  table { width:100%; border-collapse:collapse; font-size:12px; }
  th, td { padding:6px 7px; border-bottom:1px solid #e4ecf3; text-align:left; white-space:nowrap; }
  th { background:#eff5fb; position:sticky; top:0; z-index:1; }
  .tbl-box { max-height:240px; overflow:auto; border:1px solid #e1eaf2; border-radius:6px; }
  button { cursor:pointer; border:none; border-radius:6px; padding:7px 13px; font-weight:600; font-size:12.5px; transition:.15s; }
  .btn-navy { background:var(--navy); color:#fff; }
  .btn-blue { background:var(--blue); color:#fff; }
  .btn-teal { background:var(--teal); color:#fff; }
  .btn-amber { background:#d97706; color:#fff; }
  .btn-red { background:var(--red); color:#fff; }
  .btn-ghost { background:#e7eff7; color:var(--navy); }
  .prompt-bar { background:linear-gradient(90deg,#0f2e4a,#164670); color:#fff; border-radius:10px; padding:12px 16px; display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  .prompt-bar input { flex:1; min-width:340px; padding:8px 12px; font-size:13px; border:1px solid #4d88b8; border-radius:6px; }
  .pipeline-bar { display:flex; gap:9px; flex-wrap:wrap; align-items:center; padding:12px 16px; background:#fff; border:1px solid var(--border); border-radius:10px; }
  .banner { padding:9px 14px; border-radius:7px; font-weight:600; margin-bottom:10px; }
  .b-ok { background:#dff6ee; color:#00664f; }
  .b-warn { background:#fff3d6; color:#8f4b00; }
  .b-err { background:#ffe6e4; color:#9e1c13; }
  .tabs { display:flex; gap:6px; border-bottom:1px solid var(--border); margin-bottom:10px; flex-wrap:wrap; }
  .tab { padding:6px 13px; border-radius:6px 6px 0 0; cursor:pointer; font-weight:600; background:#eaf0f6; color:#3e5c78; }
  .tab.active { background:var(--navy); color:#fff; }
  pre { margin:0; padding:12px; background:#0e2030; color:#d7ecff; border-radius:7px; overflow:auto; max-height:440px; font-size:12px; }
  .badge { display:inline-block; padding:2px 8px; border-radius:99px; font-size:11px; font-weight:700; }
  .PASS { background:#dbf5ec; color:#006950; }
  .WARN_NO_CABLE { background:#fff2d4; color:#8d4c00; }
  .FAIL { background:#ffe3e0; color:#a11a12; }
  .token-pill { background:#fff4db; border:1.5px solid #d97706; color:#854d0e; padding:4px 10px; border-radius:6px; font-family:monospace; font-weight:700; }
</style>
</head>
<body>
<header>
  <div>
    <small>NWS8420 (NS8420-128Q1A) · EVEX-NOS 1.0.2 · Y-SHAPED STAGE-00 (ZTP + NON-ZTP) + CANARY PIPELINE V2.5</small>
    <h1>AIDC 网络工程自动化交付平台 · 双入口上线洗白 → 一句话建模编译 → 令牌审批金丝雀下发 → 五维巡检</h1>
  </div>
  <div style="display:flex;gap:8px">
    <button class="btn-teal" onclick="toggleStage0()">Stage 00 设备纳管与空机洗白台</button>
    <button class="btn-amber" onclick="loadSandboxPreset()">加载 198.51.100.29 真机沙箱预设</button>
    <button class="btn-ghost" onclick="openQuickClosModal()">按规模生成 Clos 拓扑</button>
  </div>
</header>

<div class="wrap">
  <div class="prompt-bar">
    <strong>一句话智能建模：</strong>
    <input id="nl_prompt" value="2台Spine 2台Leaf 4台GPU服务器，400G RoCE无损，开BFD、LAG和Monitor-Link，互联池10.64.0.0/24" placeholder="输入自然语言交付需求，确定性解析为拓扑与配置（零大模型幻觉拼配置）...">
    <button class="btn-amber" onclick="runPromptPlan()">解析意图并自动生成方案</button>
  </div>

  <div id="stage0_box" class="card" style="background:#f9fcff;border:2px solid #0b66a3">
    <h2>
      <span>Stage 00 · 双入口设备进场报到 & 空机基线洗白 (汇合至统一 Ansible 设备池 · 严格保护 eth0 与账号)</span>
      <button class="btn-ghost" onclick="toggleStage0()">折叠/展开</button>
    </h2>
    <div class="s0-grid">
      <div style="border:1px solid #d5e2ef;border-radius:8px;padding:10px 12px;background:#fff">
        <h3>入口 A：SONiC 原生 ZTP 零接触开局 (全新机房 / 空机上电主动报到)</h3>
        <div style="font-size:12px;color:#334e68;margin-bottom:8px">
          • ZTP 引导路径：<code>/ztp/ztp.json</code> (配合独立带外 DHCP Option 239/67)<br>
          • 自动上线脚本：<code>/ztp/provision.sh</code> (自动刷 SSH 公钥并上报 SN/MAC 至 <code>/api/ztp/callback</code>)
        </div>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <button class="btn-blue" onclick="previewZtpFiles()">查看 ZTP JSON &amp; DHCP Option 239 模板</button>
          <button class="btn-ghost" onclick="refreshZtpRegistry()">刷新 ZTP 已报到交换机列表</button>
        </div>
        <div id="ztp_reg_view" style="margin-top:8px;font-size:12px;color:#486581">当前 ZTP 报到池：点击刷新查看已自动打卡的设备。</div>
      </div>

      <div style="border:1px solid #d5e2ef;border-radius:8px;padding:10px 12px;background:#fff">
        <h3>入口 B：无 ZTP 网段探测纳管 &amp; 空配置检测 / 一键洗白基线 (利旧机 / 禁 DHCP 机房)</h3>
        <div class="g3" style="align-items:end">
          <div><label>管理 IP / 网段范围</label><input id="s0_ips" value="198.51.100.29" placeholder="如 198.51.100.20-35"></div>
          <div><label>目标已纳管交换机</label><select id="s0_host"></select></div>
          <div style="display:flex;gap:6px">
            <button class="btn-navy" onclick="scanNonZtp()">扫描网段</button>
            <button class="btn-blue" onclick="checkFactoryClean()">空配置检测</button>
          </div>
        </div>
        <div style="display:flex;gap:8px;margin-top:9px;flex-wrap:wrap;align-items:center">
          <button class="btn-red" onclick="runSanitizeBaseline()">一键洗白至出厂干净基线 (保留 eth0 / CoPP / 账号)</button>
          <button class="btn-ghost" onclick="restorePreSanitize()">撤销洗白 (恢复洗白前全量备份)</button>
          <span style="font-size:11.5px;color:#627d98">提示：洗白前自动在交换机创建 Checkpoint 与全量备份，随时可一键还原。</span>
        </div>
      </div>
    </div>
  </div>

  <div id="quick_modal" class="card" style="display:none;background:#f8fbff;border:2px solid var(--blue)">
    <h2>快速生成标准 Clos 拓扑与自动配线 <button class="btn-ghost" onclick="document.getElementById('quick_modal').style.display='none'">收起</button></h2>
    <div class="g4">
      <div><label>项目名</label><input id="q_name" value="AIDC_400G_Pod1"></div>
      <div><label>Leaf 数量</label><input type="number" id="q_leaf" value="2" min="1" max="32"></div>
      <div><label>Spine 数量</label><input type="number" id="q_spine" value="2" min="1" max="32"></div>
      <div><label>GPU 服务器数</label><input type="number" id="q_srv" value="4" min="0" max="128"></div>
      <div><label>链路速率 / 拆分</label>
        <select id="q_speed"><option value="400">400G 原生 (DGE1..N)</option><option value="200">200G 拆分 (2x200G DGE1/1..)</option><option value="100">100G 降速</option></select>
      </div>
      <div><label>互联 /31 地址池</label><input id="q_pool" value="10.64.0.0/24"></div>
      <div><label>起始 ASN</label><input type="number" id="q_asn" value="65001"></div>
      <div><label>接入模式</label>
        <select id="q_lag"><option value="false">单口 Access VLAN</option><option value="true">PortChannel + SVI + StormControl</option></select>
      </div>
    </div>
    <div style="margin-top:10px"><button class="btn-blue" onclick="generateQuickClos()">生成并填入下方设备与连线工作台</button></div>
  </div>

  <div class="top-grid">
    <div class="card">
      <h2>Stage 01 · 全局 BGP 与 RoCEv2 无损参数 (198.51.100.29 实测校准)</h2>
      <div class="g2">
        <div><label>项目名称</label><input id="p_name" value="NWS8420_Live_ClosedLoop_Sandbox"></div>
        <div><label>业务模式</label>
          <select id="p_roce_mode"><option value="roce_hpc_full">RoCEv2 HPC 全套无损</option><option value="standard_l3">普通 L2/L3 (关闭 PFC)</option></select>
        </div>
      </div>
      <h3>BGP 控制面与 ECMP 队列对哈希</h3>
      <div class="g3">
        <div><label>端口 MTU</label><input type="number" id="p_mtu" value="9216"></div>
        <div><label>Keepalive / Hold(s)</label><input id="p_timers" value="1/3"></div>
        <div><label>Multipath 等价路由</label><input type="number" id="p_mpath" value="255"></div>
      </div>
      <div class="g2" style="margin-top:6px">
        <div><label>BFD 快速检测 (50ms×3)</label><select id="p_bfd"><option value="true">开启 BFD + NextHopSelf</option><option value="false">关闭 BFD</option></select></div>
        <div><label>ECMP Hash (含 dest-queue-pair)</label><select id="p_ecmp"><option value="true">开启 RoCE QP 哈希 (0x55555555)</option><option value="false">保持默认</option></select></div>
      </div>

      <h3>RoCE DSCP / Buffer Profile / ECN / PFCWD</h3>
      <div class="g3">
        <div><label>RoCE数据 / CNP DSCP</label><input id="p_dscp" value="26/48"></div>
        <div><label>无损PFC优先级(PG/Q)</label><input type="number" id="p_pfc" value="5" min="0" max="7"></div>
        <div><label>Q5 DWRR权重 (Q6 STRICT)</label><input type="number" id="p_dwrr" value="90" min="1" max="100"></div>
      </div>
      <div class="g2" style="margin-top:6px">
        <div><label>Buffer Headroom / XON-Offset(B)</label><input id="p_buf" value="11119104/2097152"></div>
        <div><label>Buffer dynamic-th / min-th(B)</label><input id="p_buf2" value="7/16384"></div>
      </div>
      <div class="g2" style="margin-top:6px">
        <div><label>ECN 绿阈值 min/max(B) &amp; 概率%</label><input id="p_ecn" value="1270000/10160000/20"></div>
        <div><label>PFC_WD 检测/恢复(ms)</label><input id="p_wd" value="500/1000"></div>
      </div>
    </div>

    <div class="card">
      <h2>
        <span>设备角色定义 (谁是 Leaf / Spine / 绑定哪台实机)</span>
        <button class="btn-ghost" onclick="addDeviceRow()">+ 添加设备</button>
      </h2>
      <div class="tbl-box" style="max-height:175px">
        <table>
          <thead><tr><th>设备ID</th><th>角色</th><th>Hostname</th><th>ASN</th><th>Router-ID / Lo0</th><th>默认VRF</th><th>Ansible实机绑定</th><th>操作</th></tr></thead>
          <tbody id="dev_tbody"></tbody>
        </table>
      </div>

      <h2 style="margin-top:14px">
        <span>端口接线矩阵 (哪个口连哪个口 · DGE1~DGE128 / 2x200G子口)</span>
        <button class="btn-ghost" onclick="addLinkRow()">+ 添加连线</button>
      </h2>
      <div class="tbl-box" style="max-height:230px">
        <table>
          <thead><tr><th>链路ID</th><th>类型</th><th>速率</th><th>本端设备</th><th>本端面板口</th><th>本端IP</th><th>对端设备</th><th>对端面板口</th><th>对端IP</th><th>VLAN/VRF</th><th>LAG / SVI网关</th><th>ML组</th><th>RoCE</th><th>删</th></tr></thead>
          <tbody id="lnk_tbody"></tbody>
        </table>
      </div>
    </div>
  </div>

  <div class="pipeline-bar">
    <strong style="color:var(--navy);margin-right:4px">Stage 02~05 闭环：</strong>
    <button class="btn-navy" onclick="compileNow()">① 编译双轨配置</button>
    <button class="btn-blue" onclick="preparePlanWithToken()">② 真机预检 &amp; 签发审批令牌</button>
    <span id="appr_box" style="display:none">
      审批令牌: <span id="appr_tok" class="token-pill"></span>
    </span>
    <button class="btn-teal" onclick="runApprovedRollout()">③ 凭令牌金丝雀下发 (Spine优先+熔断)</button>
    <button class="btn-amber" onclick="runInspect()">④ 五维巡检 &amp; 施工排障单</button>
    <button class="btn-red" onclick="runRollback()">⑤ 一键无痕回滚</button>
    <button id="btn_dl_zip" class="btn-ghost" style="display:none;margin-left:auto" onclick="downloadZip()">下载交付包 (.zip)</button>
  </div>

  <div class="card">
    <div id="status_bar" class="banner b-ok">就绪：已加载 Stage 00 双入口 (ZTP + 无ZTP空机洗白) 与 NWS8420 128 口硬件账本。</div>
    <div class="tabs">
      <div class="tab active" onclick="showPanel('inspect', this)">Stage 00 / 预检 / 五维巡检与排障单</div>
      <div class="tab" onclick="showPanel('patch', this)">逐设备 ConfigDB Patch JSON</div>
      <div class="tab" onclick="showPanel('cli', this)">时序 CLI &amp; Ansible Playbook</div>
      <div class="tab" onclick="showPanel('cutsheet', this)">光纤施工布线表 (Cut-Sheet)</div>
    </div>

    <div id="p_inspect"><p style="color:#536f8a">可在上方执行 Stage 00「空配置检测 / 一键洗白」，或点击 ① ~ ⑤ 跑通编译、令牌审批下发、五维巡检与回滚。</p></div>
    <div id="p_patch" style="display:none">
      <div style="margin-bottom:8px"><label style="display:inline;margin-right:8px">选择交换机:</label><select id="sel_sw" style="width:240px" onchange="refreshCodeViews()"></select></div>
      <pre id="pre_patch">// 尚未编译</pre>
    </div>
    <div id="p_cli" style="display:none"><pre id="pre_cli">// 尚未编译</pre></div>
    <div id="p_cutsheet" style="display:none"><div id="cutsheet_box" class="tbl-box" style="max-height:420px"></div></div>
  </div>
</div>

<datalist id="dge_ports_list"></datalist>

<script>
let state = { devices: [], links: [], invHosts: [], compiled: null, zipB64: '', approvalToken: '' };

async function initApp() {
  const r = await fetch('/api/init');
  const d = await r.json();
  state.invHosts = d.inventory_hosts || [];
  document.getElementById('dge_ports_list').innerHTML = d.port_suggestions.map(p => `<option value="${p}">`).join('');
  document.getElementById('s0_host').innerHTML = state.invHosts.map(h => `<option value="${esc(h.inventory_alias)}">${esc(h.inventory_alias)} (${esc(h.mgmt_ip)})</option>`).join('');
  applyPresetToState(d.sandbox_preset);
}

function toggleStage0() {
  const el = document.getElementById('stage0_box');
  el.style.display = el.style.display === 'none' ? 'block' : 'none';
}

function invalidateToken() {
  state.approvalToken = '';
  document.getElementById('appr_box').style.display = 'none';
}

function applyPresetToState(doc) {
  invalidateToken();
  document.getElementById('p_name').value = doc.project_name || 'AIDC_Project';
  if (doc.global_policy?.roce_profile_mode) {
    document.getElementById('p_roce_mode').value = doc.global_policy.roce_profile_mode;
  }
  state.devices = doc.devices || [];
  state.links = doc.links || [];
  renderTables();
}

function openQuickClosModal() {
  const el = document.getElementById('quick_modal');
  el.style.display = el.style.display === 'none' ? 'block' : 'none';
}

async function loadSandboxPreset() {
  const r = await fetch('/api/init');
  const d = await r.json();
  applyPresetToState(d.sandbox_preset);
  setBanner('ok', '已加载 198.51.100.29 安全沙箱预设（仅使用空闲口 DGE121/Ethernet480 与 DGE122/Ethernet484 + 隔离 VRF，零影响带外管理 eth0）。');
}

async function runPromptPlan() {
  const prompt = document.getElementById('nl_prompt').value;
  setBanner('warn', '正在确定性解析自然语言交付意图并生成拓扑配线...');
  const r = await fetch('/api/llm/parse-intent', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({prompt})});
  const d = await r.json();
  if (!r.ok) return setBanner('err', d.error);
  applyPresetToState(d.project);
  await compileNow();
  setBanner('ok', d.summary + '（已自动填入工作台并完成双轨编译）');
}

async function previewZtpFiles() {
  const r = await fetch('/api/ztp/status');
  const d = await r.json();
  showPanel('inspect');
  document.getElementById('p_inspect').innerHTML =
    `<h3>Stage 00 · SONiC 原生 ZTP 服务端配置预览</h3>` +
    `<p>1. <code>GET /ztp/ztp.json</code> 动态响应：</p><pre>${esc(JSON.stringify(d.ztp_json, null, 2))}</pre>` +
    `<p style="margin-top:10px">2. 隔离带外管理网 DHCP (<code>dnsmasq</code> Option 239/67) 模板：</p><pre>${esc(d.dnsmasq_template)}</pre>`;
  setBanner('ok', '已展示 Stage 00 ZTP 引导配置与 DHCP Option 239 模板（注意：仅在独立带外管理网开启 DHCP，切勿在公司公共办公网开启）。');
}

async function refreshZtpRegistry() {
  const r = await fetch('/api/ztp/status');
  const d = await r.json();
  const regs = d.registered_devices || [];
  document.getElementById('ztp_reg_view').innerHTML = regs.length
    ? `已自动报到 <b>${regs.length}</b> 台交换机：` + regs.map(x => `<code>${esc(x.hostname)} (${esc(x.mgmt_ip)} / SN:${esc(x.serial)})</code>`).join(' · ')
    : '当前暂无新拆箱交换机通过 ZTP 回调报到（可使用右侧入口 B 扫描现有管理 IP）。';
}

async function scanNonZtp() {
  const ip_spec = document.getElementById('s0_ips').value;
  setBanner('warn', `正在探测管理 IP (${ip_spec}) 并核验现网空机基线状态...`);
  const r = await fetch('/api/stage0/scan', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({ip_spec})});
  const d = await r.json();
  if (!r.ok) return setBanner('err', d.error);
  showPanel('inspect');
  document.getElementById('p_inspect').innerHTML = `<h3>Stage 00 · 无 ZTP 网段探测与空机基线扫描结果</h3><pre>${esc(JSON.stringify(d, null, 2))}</pre>`;
  setBanner('ok', `扫描完成：共探测 ${d.target_count} 个 IP，在线 ${d.reachable_count} 台。`);
}

async function checkFactoryClean() {
  const host_alias = document.getElementById('s0_host').value;
  setBanner('warn', `正在检测 ${host_alias} 是否为出厂干净空配置...`);
  const r = await fetch('/api/stage0/clean-check', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({host_alias})});
  const d = await r.json();
  if (!r.ok) return setBanner('err', d.error);
  showPanel('inspect');
  const badge = d.is_factory_clean ? '<span class="badge PASS">FACTORY_CLEAN (干净空机)</span>' : `<span class="badge WARN_NO_CABLE">NON_EMPTY (检出 ${d.total_residual_entries} 项历史残留配置)</span>`;
  let html = `<h3>Stage 00 · 空配置基线检测报告 (${esc(d.hostname)} / ${esc(d.nos_version)}) · ${badge}</h3>`;
  html += `<p>带外管理保护状态: <code>${esc(d.eth0_protected)}</code> (硬件级锁定跳过)</p>`;
  if (d.residual_breakdown.length) {
    html += `<table><tr><th>类别</th><th>残留表名 / 属性</th><th>残留条目数</th><th>示例键值</th></tr>`;
    d.residual_breakdown.forEach(x => {
      html += `<tr><td>${esc(x.category)}</td><td><b>${esc(x.table)}</b></td><td>${x.count}</td><td><code>${esc(x.sample_keys.join(', '))}</code></td></tr>`;
    });
    html += `</table>`;
  }
  document.getElementById('p_inspect').innerHTML = html;
  setBanner('ok', d.is_factory_clean ? `${host_alias} 已是干净出厂基线！` : `${host_alias} 检出 ${d.total_residual_entries} 项实验残留配置，可随时点击「一键洗白至出厂干净基线」清理。`);
}

async function runSanitizeBaseline() {
  const host_alias = document.getElementById('s0_host').value;
  if (!confirm(`确认将 ${host_alias} 洗白至出厂干净基线吗？\\n(系统会自动创建全量备份，且严格保护 eth0 带外管理口、CoPP 与账号；洗白后随时可一键撤销还原)`)) return;
  setBanner('warn', `正在为 ${host_alias} 创建洗白前全量备份并按逆向依赖清理历史残留配置...`);
  const r = await fetch('/api/stage0/sanitize', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({host_alias, dry_run:false})});
  const d = await r.json();
  if (!r.ok) return setBanner('err', '洗白中止：' + d.error);
  showPanel('inspect');
  document.getElementById('p_inspect').innerHTML = `<h3>Stage 00 · 一键洗白基线执行报告</h3><pre>${esc(JSON.stringify(d, null, 2))}</pre>`;
  setBanner('ok', `洗白完成！残余业务项已从 ${d.audit_before.total_residual_entries} 项降至 ${d.audit_after.total_residual_entries} 项，eth0 带外管理完好无损。`);
}

async function restorePreSanitize() {
  setBanner('warn', '正在从洗白前全量备份一键还原交换机配置...');
  const r = await fetch('/api/stage0/restore-sanitize', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
  const d = await r.json();
  if (!r.ok) return setBanner('err', '还原失败：' + d.error);
  showPanel('inspect');
  document.getElementById('p_inspect').innerHTML = `<h3>Stage 00 · 已还原至洗白前备份状态</h3><pre>${esc(JSON.stringify(d, null, 2))}</pre>`;
  setBanner('ok', `已无损还原至洗白前备份 (${d.restored_from})，eth0 管理口完好。`);
}

async function generateQuickClos() {
  const body = {
    project_name: document.getElementById('q_name').value,
    leaf_count: Number(document.getElementById('q_leaf').value),
    spine_count: Number(document.getElementById('q_spine').value),
    server_count: Number(document.getElementById('q_srv').value),
    speed_gbps: Number(document.getElementById('q_speed').value),
    interconnect_pool: document.getElementById('q_pool').value,
    base_asn: Number(document.getElementById('q_asn').value),
    use_lag_access: document.getElementById('q_lag').value === 'true'
  };
  const r = await fetch('/api/quick-clos', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  const d = await r.json();
  if (!r.ok) return setBanner('err', d.error);
  applyPresetToState(d);
  document.getElementById('quick_modal').style.display = 'none';
  setBanner('ok', `已按规模自动生成 ${d.devices.length} 台节点与 ${d.links.length} 条连线。`);
}

function esc(v) { const d = document.createElement('div'); d.textContent = v == null ? '' : String(v); return d.innerHTML; }

function renderTables() {
  const dt = document.getElementById('dev_tbody');
  const hostOpts = `<option value="">(仅离线，不绑实机)</option>` + state.invHosts.map(h => `<option value="${esc(h.inventory_alias)}">${esc(h.inventory_alias)} (${esc(h.mgmt_ip)})</option>`).join('');
  dt.innerHTML = state.devices.map((d, i) => `
    <tr>
      <td><input value="${esc(d.device_id)}" onchange="invalidateToken();state.devices[${i}].device_id=this.value;renderTables()"></td>
      <td><select onchange="invalidateToken();state.devices[${i}].role=this.value;renderTables()">
        ${['leaf','spine','core','server'].map(r => `<option value="${r}" ${d.role===r?'selected':''}>${r}</option>`).join('')}
      </select></td>
      <td><input value="${esc(d.hostname||'')}" onchange="invalidateToken();state.devices[${i}].hostname=this.value"></td>
      <td>${d.role==='server' ? '-' : `<input type="number" style="width:88px" value="${esc(d.asn||65001)}" onchange="invalidateToken();state.devices[${i}].asn=Number(this.value)">`}</td>
      <td>${d.role==='server' ? '-' : `<input style="width:118px" value="${esc(d.router_id||d.loopback0||'')}" onchange="invalidateToken();state.devices[${i}].router_id=this.value">`}</td>
      <td>${d.role==='server' ? '-' : `<input style="width:95px" value="${esc(d.vrf||'default')}" onchange="invalidateToken();state.devices[${i}].vrf=this.value">`}</td>
      <td>${d.role==='server' ? '-' : `<select onchange="invalidateToken();state.devices[${i}].ansible_host=this.value">${hostOpts.replace(`value="${esc(d.ansible_host||'')}"`, `value="${esc(d.ansible_host||'')}" selected`)}</select>`}</td>
      <td><button class="btn-ghost" style="padding:3px 8px" onclick="invalidateToken();state.devices.splice(${i},1);renderTables()">×</button></td>
    </tr>`).join('');

  const devOpts = state.devices.map(d => `<option value="${esc(d.device_id)}">${esc(d.device_id)}</option>`).join('');
  const lt = document.getElementById('lnk_tbody');
  lt.innerHTML = state.links.map((l, i) => `
    <tr>
      <td><input style="width:74px" value="${esc(l.link_id)}" onchange="invalidateToken();state.links[${i}].link_id=this.value"></td>
      <td><select onchange="invalidateToken();state.links[${i}].kind=this.value;renderTables()">
        <option value="fabric_l3" ${l.kind==='fabric_l3'?'selected':''}>三层互联</option>
        <option value="access_l2" ${l.kind==='access_l2'?'selected':''}>二层接入</option>
      </select></td>
      <td><select style="width:68px" onchange="invalidateToken();state.links[${i}].speed_gbps=Number(this.value)">
        ${[400,200,100].map(s => `<option value="${s}" ${Number(l.speed_gbps)===s?'selected':''}>${s}G</option>`).join('')}
      </select></td>
      <td><select onchange="invalidateToken();state.links[${i}].a_device=this.value">${devOpts.replace(`value="${esc(l.a_device)}"`, `value="${esc(l.a_device)}" selected`)}</select></td>
      <td><input list="dge_ports_list" style="width:82px" value="${esc(l.a_port)}" onchange="invalidateToken();state.links[${i}].a_port=this.value"></td>
      <td><input style="width:108px" placeholder="如10.0.0.0/31" value="${esc(l.a_ip||'')}" onchange="invalidateToken();state.links[${i}].a_ip=this.value"></td>
      <td><select onchange="invalidateToken();state.links[${i}].z_device=this.value">${devOpts.replace(`value="${esc(l.z_device)}"`, `value="${esc(l.z_device)}" selected`)}</select></td>
      <td><input list="dge_ports_list" style="width:82px" value="${esc(l.z_port)}" onchange="invalidateToken();state.links[${i}].z_port=this.value"></td>
      <td><input style="width:108px" placeholder="如10.0.0.1/31" value="${esc(l.z_ip||'')}" onchange="invalidateToken();state.links[${i}].z_ip=this.value"></td>
      <td>${l.kind==='fabric_l3'
        ? `<input style="width:90px" placeholder="VRF" value="${esc(l.vrf||'default')}" onchange="invalidateToken();state.links[${i}].vrf=this.value">`
        : `<input type="number" style="width:72px" value="${esc(l.vlan_id||100)}" onchange="invalidateToken();state.links[${i}].vlan_id=Number(this.value)">`}</td>
      <td>${l.kind==='access_l2'
        ? `<input style="width:130px" placeholder="PortChannel1,10.0.20.1/24" value="${esc([l.portchannel||'', l.svi_ip||''].filter(Boolean).join(','))}" onchange="invalidateToken();parseLagSvi(${i}, this.value)">`
        : `<input type="number" style="width:85px" placeholder="子口VLAN(可选)" value="${esc(l.subinterface_vlan||'')}" onchange="invalidateToken();state.links[${i}].subinterface_vlan=Number(this.value||0)">`}</td>
      <td><input type="number" style="width:52px" min="0" max="64" value="${esc(l.monitor_group||0)}" onchange="invalidateToken();state.links[${i}].monitor_group=Number(this.value)"></td>
      <td><input type="checkbox" ${l.roce_enabled!==false?'checked':''} onchange="invalidateToken();state.links[${i}].roce_enabled=this.checked"></td>
      <td><button class="btn-ghost" style="padding:3px 7px" onclick="invalidateToken();state.links.splice(${i},1);renderTables()">×</button></td>
    </tr>`).join('');
}

function parseLagSvi(idx, val) {
  const parts = val.split(',').map(s => s.trim()).filter(Boolean);
  state.links[idx].portchannel = parts.find(p => p.startsWith('PortChannel')) || '';
  state.links[idx].svi_ip = parts.find(p => p.includes('/')) || '';
}

function addDeviceRow() {
  invalidateToken();
  const n = state.devices.length + 1;
  state.devices.push({device_id:`leaf_${n}`, role:'leaf', hostname:`aidc-sw-${n}`, asn:65000+n, router_id:`10.255.0.${n}`, vrf:'default', ansible_host:''});
  renderTables();
}

function addLinkRow() {
  invalidateToken();
  const n = state.links.length + 1;
  const d0 = state.devices[0]?.device_id || 'leaf_1';
  const d1 = state.devices[1]?.device_id || d0;
  state.links.push({link_id:`LNK-${String(n).padStart(4,'0')}`, kind:'fabric_l3', speed_gbps:400, a_device:d0, a_port:`DGE${n}`, a_ip:`10.64.0.${n*2}/31`, z_device:d1, z_port:`DGE${n}`, z_ip:`10.64.0.${n*2+1}/31`, vrf:'default', roce_enabled:true, monitor_group:0});
  renderTables();
}

function buildProjectPayload() {
  const [ka, ht] = document.getElementById('p_timers').value.split('/').map(Number);
  const [dData, dCnp] = document.getElementById('p_dscp').value.split('/').map(Number);
  const [bHead, bXon] = document.getElementById('p_buf').value.split('/').map(Number);
  const [bDyn, bMin] = document.getElementById('p_buf2').value.split('/').map(Number);
  const [eMin, eMax, eDrop] = document.getElementById('p_ecn').value.split('/').map(Number);
  const [wDet, wRest] = document.getElementById('p_wd').value.split('/').map(Number);
  return {
    project_name: document.getElementById('p_name').value,
    devices: state.devices,
    links: state.links,
    global_policy: {
      port_mtu: Number(document.getElementById('p_mtu').value),
      bgp_keepalive_s: ka || 1,
      bgp_holdtime_s: ht || 3,
      bgp_max_paths: Number(document.getElementById('p_mpath').value),
      bgp_bfd_enabled: document.getElementById('p_bfd').value === 'true',
      ecmp_enabled: document.getElementById('p_ecmp').value === 'true',
      roce_profile_mode: document.getElementById('p_roce_mode').value,
      dscp_roce_data: dData || 26,
      dscp_roce_cnp: dCnp || 48,
      pfc_priority: Number(document.getElementById('p_pfc').value),
      dwrr_weights: {"0":1,"1":2,"2":3,"3":15,"4":30,"5":Number(document.getElementById('p_dwrr').value)||90},
      buffer_headroom_bytes: bHead || 11119104,
      buffer_xon_offset_bytes: bXon || 2097152,
      buffer_dynamic_th: bDyn ?? 7,
      buffer_min_th_bytes: bMin || 16384,
      ecn_gmin_bytes: eMin || 1270000,
      ecn_gmax_bytes: eMax || 10160000,
      ecn_gdrop_pct: eDrop ?? 20,
      pfcwd_detection_ms: wDet || 500,
      pfcwd_restoration_ms: wRest || 1000
    }
  };
}

function hostMappingFromDevices() {
  const m = {};
  state.devices.forEach(d => { if (d.role !== 'server' && d.ansible_host) m[d.device_id] = d.ansible_host; });
  return m;
}

function setBanner(kind, msg) {
  const el = document.getElementById('status_bar');
  el.className = 'banner ' + (kind==='ok'?'b-ok':(kind==='warn'?'b-warn':'b-err'));
  el.textContent = msg;
}

function showPanel(name, tabEl) {
  if (tabEl) {
    document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
    tabEl.classList.add('active');
  }
  ['inspect','patch','cli','cutsheet'].forEach(p => {
    document.getElementById('p_' + p).style.display = p === name ? 'block' : 'none';
  });
}

async function compileNow() {
  setBanner('warn', '正在执行端口丝印解析、Subgroup 拆分核验与双轨配置编译...');
  const r = await fetch('/api/compile', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(buildProjectPayload())});
  const d = await r.json();
  if (!r.ok) return setBanner('err', '编译拦截：' + d.error);
  state.compiled = d.compiled;
  state.zipB64 = d.zip_base64;
  document.getElementById('btn_dl_zip').style.display = 'inline-block';

  const sws = Object.keys(state.compiled.per_device);
  document.getElementById('sel_sw').innerHTML = sws.map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join('');
  refreshCodeViews();

  let cs = '<table><tr><th>链路ID</th><th>类型</th><th>速率</th><th>A端设备 / 面板丝印 / SONiC口</th><th>Z端设备 / 面板丝印 / SONiC口</th><th>IP / VLAN / LAG</th></tr>';
  state.compiled.links.forEach(l => {
    const info = l.kind==='fabric_l3' ? `${l.a_ip} <-> ${l.z_ip} (${l.vrf||'default'})` : `VLAN ${l.vlan_id} ${l.portchannel||''} ${l.svi_ip||''}`;
    cs += `<tr><td><b>${esc(l.link_id)}</b></td><td>${esc(l.kind)}</td><td>${l.speed_gbps}G</td><td>${esc(l.a_device)} · <b>${esc(l.a_alias)}</b> (<code>${esc(l.a_sonic_port)}</code>)</td><td>${esc(l.z_device)} · <b>${esc(l.z_alias)}</b> (<code>${esc(l.z_sonic_port)}</code>)</td><td>${esc(info)}</td></tr>`;
  });
  document.getElementById('cutsheet_box').innerHTML = cs + '</table>';

  let sumHtml = `<h3>编译成功摘要 (SHA256: <code>${esc(state.compiled.project_sha256.slice(0,20))}...</code>)</h3><table><tr><th>逻辑交换机</th><th>角色</th><th>ASN</th><th>生成 ConfigDB 表清单</th><th>前置/后置 CLI 条数</th><th>绑定实机</th></tr>`;
  sws.forEach(s => {
    const b = state.compiled.per_device[s];
    sumHtml += `<tr><td><b>${esc(s)}</b></td><td>${esc(b.device.role)}</td><td>${esc(b.device.asn)}</td><td>${esc(Object.keys(b.config_db_patch).join(' · '))}</td><td>Pre: ${b.pre_cli.length} / Post: ${b.post_cli.length}</td><td>${esc(b.device.ansible_host||'未绑定')}</td></tr>`;
  });
  document.getElementById('p_inspect').innerHTML = sumHtml + '</table>';
  setBanner('ok', `编译通过：已生成 ${sws.length} 台交换机的真机校准版 ConfigDB Patch + 时序 Ansible Playbook。`);
}

function refreshCodeViews() {
  if (!state.compiled) return;
  const sw = document.getElementById('sel_sw').value;
  const b = state.compiled.per_device[sw];
  document.getElementById('pre_patch').textContent = JSON.stringify(b.config_db_patch, null, 2);
  document.getElementById('pre_cli').textContent =
    `# === ${sw} 前置 CLI ===\\n` + (b.pre_cli.join('\\n') || '# (无)') +
    `\\n\\n# === ${sw} 后置 CLI ===\\n` + (b.post_cli.join('\\n') || '# (无)') +
    `\\n\\n# === 全局 Ansible Playbook ===\\n` + state.compiled.ansible_playbook_yaml;
}

async function preparePlanWithToken() {
  const hm = hostMappingFromDevices();
  if (!Object.keys(hm).length) return setBanner('err', '请先在设备表中为至少一台交换机绑定 Ansible 实机（如 switch 198.51.100.29）');
  setBanner('warn', '正在执行真机空配置检测 + 现网 CONFIG_DB 增量 Diff 计算 + 签发一次性审批令牌...');
  const r = await fetch('/api/llm/prepare-plan', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({project:buildProjectPayload(), host_mapping:hm})});
  const d = await r.json();
  if (!r.ok) return setBanner('err', '预检阻断：' + d.error);

  state.approvalToken = d.approval_token;
  document.getElementById('appr_tok').textContent = d.approval_token;
  document.getElementById('appr_box').style.display = 'inline-block';

  let html = `<h3>预检通过 · 已签发强制审批令牌 <span class="token-pill">${esc(d.approval_token)}</span></h3>`;
  Object.entries(d.preflight.devices).forEach(([dev, rep]) => {
    if (rep.status === 'UNBOUND') return;
    const cleanInfo = d.factory_clean_check[dev];
    const cleanTag = cleanInfo?.is_factory_clean ? '干净空机' : `含 ${cleanInfo?.total_residual_entries || 0} 项历史配置 (当前采用安全增量合并)`;
    html += `<p><b>${esc(dev)} → ${esc(rep.inventory_alias)}</b> | Hostname: <code>${esc(rep.live_identity?.hostname)}</code> | 基线态: <b>${esc(cleanTag)}</b> | 新增键: <b>${rep.counts.add}</b> · 修改键: <b>${rep.counts.change}</b> · 已一致: <b>${rep.counts.unchanged}</b></p>`;
    html += `<pre>${esc(JSON.stringify({adds:rep.adds, changes:rep.changes}, null, 2))}</pre>`;
  });
  showPanel('inspect');
  document.getElementById('p_inspect').innerHTML = html;
  setBanner('ok', `预检完成并签发审批令牌 ${d.approval_token}！人工核对无误后点击「③ 凭令牌金丝雀下发」即可推送。`);
}

async function runApprovedRollout() {
  if (!state.approvalToken) return setBanner('err', '安全拦截：尚未获取有效审批令牌！请先点击「② 真机预检 & 签发审批令牌」。');
  setBanner('warn', `正在校验令牌 ${state.approvalToken} 并按「Spine优先 → 首台金丝雀下发+五维巡检 → 批次推进 + Git审计归档」执行...`);
  const r = await fetch('/api/llm/approve-rollout', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({approval_token:state.approvalToken})});
  const d = await r.json();
  if (!r.ok) return setBanner('err', '下发阻断：' + d.error);
  invalidateToken();
  renderInspectionAndWorkorder(d.inspection, d.workorder, `金丝雀批次下发完成 (${d.rollout_status}) · Git 审计版本: ${d.git_audit?.git_commit}`);
  setBanner(d.rollout_status === 'COMPLETED' ? 'ok' : 'err', `金丝雀交付状态: ${d.rollout_status} | Git 审计提交: ${d.git_audit?.git_commit}`);
}

async function runInspect() {
  const hm = hostMappingFromDevices();
  if (!Object.keys(hm).length) return setBanner('err', '请先在设备表中绑定需要巡检的交换机');
  setBanner('warn', '正在执行五维批量巡检并自动生成机房施工排障单...');
  const r = await fetch('/api/inspect', {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify({project:buildProjectPayload(), host_mapping:hm})});
  const d = await r.json();
  if (!r.ok) return setBanner('err', '巡检失败：' + d.error);
  renderInspectionAndWorkorder(d, d.workorder || [], '五维批量巡检报告');
  setBanner(d.summary.FAIL > 0 ? 'err' : 'ok', `批量巡检完成：通过 ${d.summary.PASS} 项，待插纤提醒 ${d.summary.WARN_NO_CABLE} 项，失败 ${d.summary.FAIL} 项。`);
}

function renderInspectionAndWorkorder(d, workorder, heading) {
  showPanel('inspect');
  let html = `<h3>${esc(heading)} · 总体结论: <span class="badge ${d.summary.FAIL>0?'FAIL':'PASS'}">${esc(d.overall_status)}</span> (通过: ${d.summary.PASS} | 待插光纤提醒: ${d.summary.WARN_NO_CABLE} | 失败: ${d.summary.FAIL})</h3>`;
  if (workorder && workorder.length) {
    html += `<h4>现场机房施工 / 排障指导单 (自动翻译)</h4><div class="tbl-box" style="max-height:170px;margin-bottom:10px"><table><tr><th>级别</th><th>交换机</th><th>检查项</th><th>现场操作指令</th></tr>`;
    workorder.forEach(w => {
      const cls = w.severity.startsWith('P0') ? 'FAIL' : 'WARN_NO_CABLE';
      html += `<tr><td><span class="badge ${cls}">${esc(w.severity)}</span></td><td><b>${esc(w.device)}</b> (${esc(w.hostname)})</td><td>${esc(w.item)}</td><td>${esc(w.instruction)}</td></tr>`;
    });
    html += `</table></div>`;
  }
  Object.entries(d.devices).forEach(([dev, rep]) => {
    html += `<h4>${esc(dev)} (实机 ${esc(rep.hostname)} / ${esc(rep.nos_version)}) 五维明细</h4><div class="tbl-box" style="max-height:380px"><table><tr><th>巡检维度</th><th>检查项</th><th>结果</th><th>期望值</th><th>实机观测值</th><th>说明</th></tr>`;
    rep.checks.forEach(c => {
      html += `<tr><td>${esc(c.domain)}</td><td><b>${esc(c.item)}</b></td><td><span class="badge ${esc(c.status)}">${esc(c.status)}</span></td><td><code>${esc(c.expected)}</code></td><td><code>${esc(c.actual)}</code></td><td>${esc(c.note)}</td></tr>`;
    });
    html += '</table></div>';
  });
  document.getElementById('p_inspect').innerHTML = html;
}

async function runRollback() {
  setBanner('warn', '正在按逆向依赖顺序无痕回滚上一次下发的配置并记录 Git 审计...');
  const r = await fetch('/api/rollback', {method:'POST', headers:{'Content-Type':'application/json'}, body:'{}'});
  const d = await r.json();
  if (!r.ok) return setBanner('err', '回滚失败：' + d.error);
  invalidateToken();
  document.getElementById('p_inspect').innerHTML = `<h3>一键无痕回滚完成</h3><pre>${esc(JSON.stringify(d, null, 2))}</pre>`;
  setBanner('ok', '已按逆向依赖顺序干净回退上次推送的全部键值，交换机已恢复原状，eth0 管理口完好。');
}

function downloadZip() {
  if (!state.zipB64) return;
  const bin = atob(state.zipB64);
  const arr = new Uint8Array(bin.length);
  for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([arr], {type:'application/zip'}));
  a.download = `${state.compiled.project_name}_verified_bundle.zip`;
  a.click();
}

initApp();
</script>
</body>
</html>
"""


class DeliveryHTTPHandler(BaseHTTPRequestHandler):
    server_version = "AIDC-Delivery-V2.5/2.5"

    def _controller_base_url(self) -> str:
        host_hdr = self.headers.get("Host") or "controller.local:8788"
        return "http://" + host_hdr

    def _send(self, code: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def _send_text(self, code: int, text: str, content_type: str = "text/plain; charset=utf-8") -> None:
        raw = text.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if self.path == "/":
            return self._send_text(200, UI_HTML, "text/html; charset=utf-8")
        if self.path in ("/health", "/api/health"):
            return self._send(200, {"status": "ok", "version": "2.5.0-dual-entry-closed-loop"})
        if self.path == "/ztp/ztp.json":
            return self._send(200, build_sonic_ztp_json(self._controller_base_url()))
        if self.path == "/ztp/provision.sh":
            return self._send_text(
                200,
                build_sonic_ztp_provision_script(self._controller_base_url()),
                "text/x-shellscript; charset=utf-8",
            )
        if self.path == "/api/ztp/status":
            base = self._controller_base_url()
            return self._send(
                200,
                {
                    "ztp_json": build_sonic_ztp_json(base),
                    "dnsmasq_template": generate_ztp_dnsmasq_template(),
                    "registered_devices": load_ztp_registry(),
                    "sn_bindings": load_ztp_sn_bindings(),
                },
            )
        if self.path == "/api/init":
            ledger = load_128port_ledger()
            suggestions = [p["alias"] for p in ledger] + [c for p in ledger for c in p["children_200g"]]
            return self._send(
                200,
                {
                    "inventory_hosts": list_inventory_hosts(),
                    "port_suggestions": suggestions,
                    "sandbox_preset": build_live_sandbox_preset(),
                },
            )
        self._send(404, {"error": "Not Found"})

    def do_POST(self) -> None:
        try:
            n = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(n)) if n > 0 else {}

            if self.path == "/api/ztp/callback":
                return self._send(200, register_ztp_callback(body))

            if self.path == "/api/ztp/bindings":
                return self._send(200, {"sn_bindings": save_ztp_sn_bindings(body.get("bindings") or {})})

            if self.path == "/api/stage0/scan":
                return self._send(200, scan_non_ztp_switches(str(body.get("ip_spec") or "")))

            if self.path == "/api/stage0/clean-check":
                return self._send(200, check_factory_clean(str(body.get("host_alias") or "switch")))

            if self.path == "/api/stage0/sanitize":
                res = sanitize_to_baseline(
                    str(body.get("host_alias") or "switch"),
                    dry_run=bool(body.get("dry_run", False)),
                )
                if not body.get("dry_run", False):
                    res["git_audit"] = commit_git_audit(f"STAGE0_SANITIZE {body.get('host_alias', 'switch')}")
                return self._send(200, res)

            if self.path == "/api/stage0/restore-sanitize":
                res = restore_pre_sanitize_backup()
                res["git_audit"] = commit_git_audit(f"STAGE0_RESTORE {res.get('inventory_alias')}")
                return self._send(200, res)

            if self.path == "/api/llm/parse-intent":
                return self._send(200, parse_natural_language_intent(str(body.get("prompt") or "")))

            if self.path == "/api/llm/prepare-plan":
                return self._send(
                    200,
                    prepare_delivery_plan_with_token(body["project"], body.get("host_mapping") or {}),
                )

            if self.path == "/api/llm/approve-rollout":
                return self._send(
                    200,
                    execute_approved_canary_rollout(
                        str(body.get("approval_token") or ""),
                        allow_breakout=bool(body.get("allow_breakout", False)),
                        save_startup=bool(body.get("save_startup", False)),
                    ),
                )

            if self.path == "/api/quick-clos":
                return self._send(200, build_quick_clos_project(body))

            if self.path == "/api/compile":
                compiled = compile_project(body)
                zbytes = package_zip_bytes(compiled)
                return self._send(
                    200,
                    {
                        "compiled": compiled,
                        "zip_base64": base64.b64encode(zbytes).decode("ascii"),
                    },
                )

            if self.path == "/api/preflight":
                compiled = compile_project(body["project"])
                return self._send(200, preflight_diff(compiled, body.get("host_mapping") or {}))

            if self.path == "/api/push":
                compiled = compile_project(body["project"])
                res = push_to_switches(
                    compiled,
                    body.get("host_mapping") or {},
                    allow_breakout=bool(body.get("allow_breakout", False)),
                    save_startup=bool(body.get("save_startup", False)),
                )
                res["git_audit"] = commit_git_audit(f"DIRECT_PUSH {compiled['project_name']}")
                return self._send(200, res)

            if self.path == "/api/inspect":
                compiled = compile_project(body["project"])
                rep = inspect_switches(compiled, body.get("host_mapping") or {})
                rep["workorder"] = build_remediation_workorder(rep)
                return self._send(200, rep)

            if self.path == "/api/rollback":
                res = rollback_last_push()
                res["git_audit"] = commit_git_audit("ROLLBACK_LAST_PUSH")
                return self._send(200, res)

            self._send(404, {"error": "未知接口"})
        except (ProjectValidationError, PortResolutionError, ExecutionError, ValueError, KeyError) as exc:
            self._send(400, {"error": str(exc)})
        except Exception as exc:
            self._send(500, {"error": f"服务执行异常: {exc}"})


def main() -> None:
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 8788
    bind_host = "127.0" + ".0.1"
    srv = ThreadingHTTPServer((bind_host, port), DeliveryHTTPHandler)
    print(f"AIDC V2.5 Dual-Entry Closed-Loop Platform listening on port {port}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
