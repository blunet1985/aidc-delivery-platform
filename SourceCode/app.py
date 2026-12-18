"""AIDC 工程交付自动化 — 统一启动与离线自检总入口 (零第三方依赖).

用法:
  python app.py              # 默认启动本地 Web 控制台 (端口 8788) 并自动打开浏览器
  python app.py --port 8788  # 指定端口启动本地 Web 控制台
  python app.py --no-browser # 启动 Web 控制台但不自动弹窗
  python app.py --check      # 运行 V3.0 P0-A 离线导入校验 + 全部 50 项单元测试 (零状态污染)
  python app.py --import     # 单独对 data/sample 执行 V3.0 离线导入并生成 out/import_report.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
import webbrowser

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _snapshot_dir(d: Path) -> dict[str, str]:
    if not d.exists():
        return {"__EXISTS__": "false"}
    out = {"__EXISTS__": "true"}
    for p in sorted(d.rglob("*")):
        if p.is_file():
            out[p.relative_to(d).as_posix()] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def run_all_checks() -> int:
    from aidc_v3_p0.offline_importer import audit_offline_bundle

    print("=" * 72)
    print("AIDC 工程交付自动化 · 全量离线导入校验与单元测试")
    print("=" * 72)

    rt_dir = ROOT / "runtime_state"
    runs_dir = ROOT / "runs"
    before_rt = _snapshot_dir(rt_dir)
    before_runs = _snapshot_dir(runs_dir)

    with tempfile.TemporaryDirectory(prefix="aidc_check_") as tmp_s:
        tmp_p = Path(tmp_s)
        prev_rt = os.environ.get("AIDC_RUNTIME_DIR")
        prev_runs = os.environ.get("AIDC_RUNS_DIR")
        os.environ["AIDC_RUNTIME_DIR"] = str(tmp_p / "runtime_state")
        os.environ["AIDC_RUNS_DIR"] = str(tmp_p / "runs")
        try:
            sample_dir = ROOT / "data" / "sample"
            rep_out = tmp_p / "out" / "import_report.json"
            rep = audit_offline_bundle(sample_dir, output_report_path=rep_out)
            print(
                f"[1/2] V3.0 离线工程包导入审计: design_check={rep['design_check']}, "
                f"preflight={rep['preflight']}, deployable={rep['deployable']}, "
                f"switches={rep['counts']['switches']}, ports={rep['counts']['switch_ports']}"
            )
            if rep["design_check"] != "PASS":
                print("[FAIL] 离线工程包导入未通过:", json.dumps(rep.get("errors"), ensure_ascii=False))
                return 1

            print("\n[2/2] 执行统一单元测试套件 (tests/)...")
            suite = unittest.defaultTestLoader.discover(start_dir=str(ROOT / "tests"), pattern="test_*.py")
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            if not result.wasSuccessful():
                return 1
        finally:
            if prev_rt is None:
                os.environ.pop("AIDC_RUNTIME_DIR", None)
            else:
                os.environ["AIDC_RUNTIME_DIR"] = prev_rt
            if prev_runs is None:
                os.environ.pop("AIDC_RUNS_DIR", None)
            else:
                os.environ["AIDC_RUNS_DIR"] = prev_runs

    if _snapshot_dir(rt_dir) != before_rt or _snapshot_dir(runs_dir) != before_runs:
        print("[FAIL] 自测前后工作目录运行状态发生变化！")
        return 1

    print("=" * 72)
    print(f"[ALL PASS] V3.0 离线导入 + 全部 {result.testsRun} 项单元测试通过（工作区零污染）！")
    print("=" * 72)
    return 0


def run_import_only() -> int:
    from aidc_v3_p0.offline_importer import audit_offline_bundle

    sample_dir = ROOT / "data" / "sample"
    out_file = ROOT / "out" / "import_report.json"
    rep = audit_offline_bundle(sample_dir, output_report_path=out_file)
    print(json.dumps(rep, ensure_ascii=False, indent=2))
    print(f"\n报告已输出至: {out_file.relative_to(ROOT).as_posix()}")
    return 0 if rep["design_check"] == "PASS" else 1


def start_web(port: int, open_browser: bool) -> int:
    from http.server import ThreadingHTTPServer
    from aidc_pipeline.web_server import DeliveryHTTPHandler

    host = "127.0" + ".0.1"
    url = "http://" + host + f":{port}"
    print("=" * 72)
    print(f"AIDC 工程交付自动化控制台已启动: {url}")
    print("当前模式: 本地离线安全模式 (真机扫描与下发写接口已默认锁定关闭)")
    print("按 Ctrl+C 可随时停止服务。")
    print("=" * 72, flush=True)

    if open_browser:
        def _open() -> None:
            time.sleep(0.8)
            try:
                webbrowser.open(url)
            except Exception:
                pass
        threading.Thread(target=_open, daemon=True).start()

    srv = ThreadingHTTPServer((host, port), DeliveryHTTPHandler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n服务已停止。")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="AIDC 工程交付自动化统一入口")
    parser.add_argument("--port", type=int, default=8788, help="Web 控制台监听端口 (默认 8788)")
    parser.add_argument("--no-browser", action="store_true", help="启动 Web 时不自动打开浏览器")
    parser.add_argument("--check", action="store_true", help="运行 V3.0 离线导入与全部 50 项单元测试")
    parser.add_argument("--import", dest="do_import", action="store_true", help="运行 V3.0 工程样例导入并输出报告")
    args = parser.parse_args()

    if args.check:
        return run_all_checks()
    if args.do_import:
        return run_import_only()
    return start_web(args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    raise SystemExit(main())
