#!/usr/bin/env python3
"""
ew_common_period_eval.py — §7.4 ew_base 与 ew_full 在共同预报日上的比较（FINR R3 第三轮 第 3 条）

━━ 审稿人要什么 ━━
  原文把 0.8726 − 0.8749 的差读成「17000 对里约 39 对」，但两者的预报样本不同：
  ew_base 390 日（50 正 / 340 负），ew_full 只有 361 日（p_cover 起算晚）。
  要么删掉这个解释，要么在共同期间上比较。

━━ 设计 ━━
  样本与 gen_paper_doc.score() 完全同口径：冻结 gate 序列的交易日轴，剔除落在任一事件区间
  内的日子；标签 = 未来 10 个交易日内有 SEVERE 事件开始。共同样本 = ew_base 与 ew_full
  同时有值的预报日。
  不确定性用 §5.6 同一个平稳 bootstrap（industry_panel_bootstrap.stationary_days，
  重抽单位为预报日，平均块长 20，敏感性 10/40，2000 次），每次在重抽样本上同时算两者
  AUC 与差值；报 95% 百分位区间与双侧 bootstrap p（同 pboot）。
  重抽样本正例或负例不足 5 时 AUC 记为缺失（与 _auc 同门槛），缺失次数照实写出。

启动自证：各自样本上的 AUC 须逐位等于论文表 31 的 0.8726 / 0.8749。

用法: python3 stock_cache/ew_common_period_eval.py [--b 2000]
产出: stock_cache/ew_common_period_eval.json（研究结果，不改生产）
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from industry_panel_bootstrap import stationary_days, ci, pboot   # noqa: E402

FZ = SCRIPT_DIR / "frozen"
OUT = SCRIPT_DIR / "ew_common_period_eval.json"
EVAL_H = 10
EXPECT = {"ew_base": 0.8726, "ew_full": 0.8749}


def _load(name, key):
    d = json.loads((FZ / name).read_text())
    return d[key] if isinstance(d, dict) else d


def auc(pred, lab):
    """与 gen_paper_doc._auc 同法（并列记半），正负例少于 5 返回 None。"""
    pred, lab = np.asarray(pred, float), np.asarray(lab, bool)
    P, N = pred[lab], pred[~lab]
    if len(P) < 5 or len(N) < 5:
        return None
    Ps = np.sort(P)
    lo = np.searchsorted(Ps, N, "left")
    hi = np.searchsorted(Ps, N, "right")
    t = (lo + 0.5 * (hi - lo)).sum()
    return 1 - t / (len(P) * len(N))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--b", type=int, default=2000)
    args = ap.parse_args()

    gate = sorted(_load("gate_paper.json", "daily"), key=lambda r: r["date"])
    ew = {r["date"]: r for r in _load("ew_paper.json", "daily")}
    eps = _load("episodes_paper.json", "episodes")
    G = [r["date"] for r in gate]
    gi = {d: i for i, d in enumerate(G)}
    ep_in = {d for d in G for e in eps if e["start"] <= d <= e["end"]}
    sev = sorted(gi[e["start"]] for e in eps
                 if e["tier"] == "SEVERE" and e["start"] in gi)

    rows = []
    for i, d in enumerate(G):
        if d in ep_in:
            continue
        e = ew.get(d) or {}
        rows.append({"date": d, "ew_base": e.get("ew_base"), "ew_full": e.get("ew_full"),
                     "y": any(i < s <= i + EVAL_H for s in sev)})

    own = {}
    for k in ("ew_base", "ew_full"):
        r = [x for x in rows if x[k] is not None]
        a = round(auc([x[k] for x in r], [x["y"] for x in r]), 4)
        own[k] = {"auc": a, "n": len(r), "pos": sum(x["y"] for x in r)}
        if a != EXPECT[k]:
            raise SystemExit(f"自证失败：{k} 各自样本 AUC {a} ≠ 论文 {EXPECT[k]}")

    com = [x for x in rows if x["ew_base"] is not None and x["ew_full"] is not None]
    yb = np.array([x["y"] for x in com])
    vb = np.array([x["ew_base"] for x in com])
    vf = np.array([x["ew_full"] for x in com])
    pt = {"ew_base": auc(vb, yb), "ew_full": auc(vf, yb)}
    n_pos = int(yb.sum())
    common = {"n": len(com), "pos": n_pos, "neg": len(com) - n_pos,
              "pairs": n_pos * (len(com) - n_pos),
              "first_date": com[0]["date"], "last_date": com[-1]["date"],
              "auc": {k: round(v, 4) for k, v in pt.items()},
              "diff_full_minus_base": round(pt["ew_full"] - pt["ew_base"], 4)}

    boot = {}
    for L in (20, 10, 40):
        rng = np.random.default_rng(20261217 + L)
        d, miss = [], 0
        for _ in range(args.b):
            idx = stationary_days(len(com), L, rng)
            a, b = auc(vf[idx], yb[idx]), auc(vb[idx], yb[idx])
            if a is None or b is None:
                miss += 1
                continue
            d.append(a - b)
        boot[str(L)] = {"ci95": ci(d), "p": pboot(d), "n_valid": len(d), "n_missing": miss,
                        "se": round(float(np.std(d, ddof=1)), 4)}

    ew_full_first = min(d for d, r in ew.items() if r.get("ew_full") is not None)
    sev_eps = [e for e in eps if e["tier"] == "SEVERE"]
    out = {
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "window": [G[0], G[-1]],
        "label": f"SEVERE start within {EVAL_H} trading days; days inside any episode excluded",
        "own_sample": own,
        "common": common,
        "bootstrap": {"unit": "forecast day", "B": args.b, "main_block": 20, "by_block": boot,
                      "ci": "percentile 95%", "p": "2*min(P(D*<=0), P(D*>=0))"},
        "coverage": {
            "ew_full_first_date": ew_full_first,
            "severe_starts_before_ew_full": [e["start"] for e in sev_eps
                                             if e["start"] < ew_full_first],
        },
    }
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=2))
    print(json.dumps({k: out[k] for k in ("own_sample", "common", "bootstrap", "coverage")},
                     ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
