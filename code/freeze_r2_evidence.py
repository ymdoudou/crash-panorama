#!/usr/bin/env python3
"""
freeze_r2_evidence.py — 把 FINR R2（审稿人 3）新做的证据冻结进 frozen/

与 freeze_industry_panel.py 同一规矩：不改、不重跑 paper_freeze.py；只**新增**文件；
写盘前后对既有冻结文件做 sha256 比对，动了一个字节就失败。

两类文件：
  结论 JSON   研究脚本的产出，原样拷贝。带 window 的须等于冻结窗
              （onset 评估的 window 是冻结 gate 序列的首末交易日，单独核对）
  快照数据    外部取得、带日期的输入（申万分类变动历史、交易所退市名单），
              论文的替代划分与幸存者检验靠它们复算，故随冻结区一起封存

用法: python3 stock_cache/freeze_r2_evidence.py [--check]
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from gate_params import P                                   # noqa: E402

FZ = SCRIPT_DIR / "frozen"
W0, W1 = P("eval_w0"), P("eval_w1")

# (源, 冻结名, 用途)
RESULTS = [
    ("coupling_null_sim.json", "coupling_null_sim_paper.json", "第1条 无可预测性模拟（合并 3 周）"),
    ("coupling_null_sim_gap0.json", "coupling_null_sim_gap0_paper.json", "第1条 同上，合并间隔 0"),
    ("coupling_identity.json", "coupling_identity_paper.json", "第1条 对数恒等式精度"),
    ("industry_panel_bootstrap.json", "industry_panel_bootstrap_paper.json", "第2/3条 按日 bootstrap 与分区制移位"),
    ("shift_test_calibration.json", "shift_test_calibration_paper.json", "第2条 两种移位检验的水平"),
    ("onset_vs_peak_eval.json", "onset_eval_paper.json", "第6条 起点 vs 最深日、LOEO 机会水平、§7 AUC 移位 p"),
    ("cap_price_decomp.json", "cap_price_decomp_paper.json", "第5条 cap 价格/非价格分解"),
    ("cap_sensitivity_full.json", "cap_sensitivity_full_paper.json", "第5条 42 格完整网格（含面板）"),
    ("info_contract_check.json", "info_contract_paper.json", "第4条 追溯修订、迟报、名册"),
    ("alt_partition_check.json", "alt_partition_paper.json", "第4条 替代划分（证监会、申万二级快照/时点）"),
    ("ew_common_period_eval.json", "ew_common_period_paper.json", "R3 第三轮第3条 ew_base/ew_full 共同预报日比较与按日 bootstrap"),
]
SNAPSHOTS = [
    ("sw_clf_hist_snapshot_20261212.json", "sw_clf_hist_paper.json", "申万分类变动历史（2026-12-12 取得）"),
    ("delist_snapshot_20261212.json", "delist_paper.json", "沪深终止上市名单（2026-12-12 取得）"),
]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="只比对，不写盘")
    a = ap.parse_args()
    print(f"═══ 冻结 R2 证据　窗口 {W0} ~ {W1} ═══")
    OWN = {d for _, d, _ in RESULTS + SNAPSHOTS}
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
              for p in FZ.glob("*.json") if p.name not in OWN}
    gate = json.loads((FZ / "gate_paper.json").read_text())["daily"]
    gwin = [gate[0]["date"], gate[-1]["date"]]

    out = {}
    for src_n, dst_n, desc in RESULTS:
        src = SCRIPT_DIR / src_n
        if not src.exists():
            raise SystemExit(f"✗ 缺 {src_n}（{desc}）")
        d = json.loads(src.read_text())
        w = d.get("window") or (d.get("design") or {}).get("window")
        if w and list(w) not in ([W0, W1], gwin):
            raise SystemExit(f"✗ {src_n} 的窗口 {w} 与冻结窗不符")
        if d.get("self_check") is False:
            raise SystemExit(f"✗ {src_n} 自检未通过，不冻结")
        out[dst_n] = src.read_text()
        print(f"  {desc:<36} {src_n:<34} {len(out[dst_n]) // 1024:>5} KB  window {w}")
    for src_n, dst_n, desc in SNAPSHOTS:
        src = SCRIPT_DIR / src_n
        if not src.exists():
            raise SystemExit(f"✗ 缺 {src_n}（{desc}）")
        out[dst_n] = src.read_text()
        print(f"  {desc:<36} {src_n:<34} {len(out[dst_n]) // 1024:>5} KB")

    if a.check:
        same = all((FZ / k).exists() and (FZ / k).read_text() == v for k, v in out.items())
        print(f"\n  --check：frozen/ {'已是当前取值' if same else '与当前取值不一致'}")
        return 0
    for k, v in out.items():
        (FZ / k).write_text(v, encoding="utf-8")
    after = {p.name: hashlib.sha256(p.read_bytes()).hexdigest()
             for p in FZ.glob("*.json") if p.name not in OWN}
    changed = [k for k in before if before[k] != after.get(k)]
    if changed:
        raise SystemExit(f"✗ 既有冻结文件被改动：{changed} —— 本脚本只许新增")
    print(f"\n  → frozen/ 新增 {len(out)} 份，既有文件零改动")
    return 0


if __name__ == "__main__":
    sys.exit(main())
