#!/usr/bin/env python3
"""
shift_test_calibration.py — 两种移位检验在已知零假设下的实际水平（FINR R2 审稿人 3 第 2 条）

━━ 问题 ━━
审稿人质疑：移位检验把标签跨区制移动、把窗末接到窗首，零分布可能不对。
我们有两种检验：
    global  论文原版：整条日期轴循环移位（industry_panel_study）
    regime  以 2025-01-01 为界两段各自循环移位（industry_panel_bootstrap.regime_maps）
它们给 dd 的结论不同（中性口径下 p 0.1975 vs 0.0248），必须先知道谁的水平对。

━━ 办法 ━━
沿用 coupling_null_sim 的零假设世界（交易日整体重抽样）造出中性口径的标签，
预测量取**真实**的 tear、d、dd 序列。真实序列与合成标签的时间顺序毫无关系，
所以真 AUC 按构造等于 0.5，名义 5% 下的拒绝率就是检验的实际水平。
同一批世界里两种检验都跑，可直接比较。

用法: python3 shift_test_calibration.py [--n-sim 300] [--workers 9]
产出: stock_cache/shift_test_calibration.json
"""
import argparse
import json
import sys
import time
from datetime import datetime
from multiprocessing import Pool
from pathlib import Path

import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import industry_panel_study as ips                          # noqa: E402
import coupling_null_sim as cns                             # noqa: E402
from industry_panel_bootstrap import regime_maps            # noqa: E402

OUT = SCRIPT_DIR / "shift_test_calibration.json"
PRED = ("tear", "d", "dd_real")
_G = {}


def _init(state):
    _G.update(state)


def pval(rk, y, maps):
    obs = round(cns.auc_from_rank(rk, y), 4)
    null = np.round([cns.auc_from_rank(rk, y[m]) for m in maps], 4)
    return float((np.sum(null >= obs) + 1) / (len(null) + 1)), obs


def one(args):
    kind, seed = args
    g = _G
    rng = np.random.default_rng(seed)
    D = cns.draw_dates(len(g["cal"]), kind, rng)
    Cs, Rs = cns.synth_closes(g["C"], g["R"], D, rng)
    dd, rp = cns.industry_panels(g["cal"], g["codes"], Cs, Rs, g["members"],
                                 g["keep_dd"], g["keep_ret"])
    ev = cns.events("return", dd, rp)
    dp, v, y, t, ik = cns.build_rows(ev, dd, g["mask"], g["tech"], g["axis"])
    names = sorted(dd)
    out = {"kind": kind, "seed": seed}
    for nm in PRED:
        pv = np.array([g["placebo"][nm][names[k]][i] for k, i in zip(ik, dp)])
        ok = ~np.isnan(pv)
        dp_, y_, pv_ = dp[ok], y[ok], pv[ok]
        mg, _ = cns.shift_maps(dp_, np.arange(len(y_)))
        mr, _ = regime_maps(dp_, {i: g["axis"][i] for i in np.unique(dp_)})
        rk = cns.avg_rank(pv_)
        pg, a = pval(rk, y_, mg)
        pr, _ = pval(rk, y_, mr)
        out[nm] = {"auc": a, "p_global": pg, "p_regime": pr}
    # 合成世界自己的 dd（含机械通道，真 AUC 不是 0.5）—— 只作对照
    mg, _ = cns.shift_maps(dp, np.arange(len(y)))
    mr, _ = regime_maps(dp, {i: g["axis"][i] for i in np.unique(dp)})
    rk = cns.avg_rank(v)
    pg, a = pval(rk, y, mg)
    pr, _ = pval(rk, y, mr)
    out["dd_sim"] = {"auc": a, "p_global": pg, "p_regime": pr}
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n-sim", type=int, default=300)
    ap.add_argument("--workers", type=int, default=9)
    a = ap.parse_args()
    t0 = time.time()
    tc, members, tech = cns.load_static()
    dd_c = json.loads(ips.CACHE.read_text())
    axis = sorted({d for v in dd_c.values() for d in v if cns.W0 <= d <= cns.W1})
    mask = cns.row_mask(tc, tech, axis)
    cal, codes, C, kd, kr = cns.load_prices(members)
    R = cns.returns_matrix(C)
    state = {"cal": cal, "codes": codes, "C": C, "R": R, "members": members,
             "keep_dd": kd, "keep_ret": kr, "mask": mask, "tech": tech, "axis": axis,
             "placebo": cns.placebo_series(tc, tech, dd_c, axis)}
    jobs = [(k, 3000 + 2 * i + (0 if k == "iid" else 1))
            for k in ("iid", "block") for i in range(a.n_sim)]
    sims = []
    with Pool(a.workers, initializer=_init, initargs=(state,)) as pool:
        for k, r in enumerate(pool.imap_unordered(one, jobs), 1):
            sims.append(r)
            if k % max(1, len(jobs) // 10) == 0:
                print(f"    {k}/{len(jobs)}  {time.time() - t0:.0f}s", flush=True)
    summ = {}
    print("\n  ═══ 名义 5% 下的实际拒绝率（真实预测量 × 合成标签，真 AUC = 0.5）═══")
    for kind in ("iid", "block"):
        S = [s for s in sims if s["kind"] == kind]
        summ[kind] = {}
        for nm in PRED + ("dd_sim",):
            pg = np.array([s[nm]["p_global"] for s in S])
            pr = np.array([s[nm]["p_regime"] for s in S])
            summ[kind][nm] = {"n_sim": len(S),
                              "reject_global": round(float(np.mean(pg <= .05)), 4),
                              "reject_regime": round(float(np.mean(pr <= .05)), 4),
                              "auc_mean": round(float(np.mean([s[nm]["auc"] for s in S])), 4)}
            x = summ[kind][nm]
            print(f"  {kind:<5} {nm:<8} 全局移位 {x['reject_global']:.1%}   "
                  f"分区制移位 {x['reject_regime']:.1%}   AUC 均值 {x['auc_mean']}")
    OUT.write_text(json.dumps({
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "purpose": "size of the global and within-regime circular-shift tests under "
                   "a known null (real predictors vs labels from no-predictability worlds)",
        "event_mode": "return", "regime_break": "2025-01-01",
        "summary": summ, "sims": sims}, ensure_ascii=False, indent=1))
    print(f"\n  → {OUT.name}  用时 {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
