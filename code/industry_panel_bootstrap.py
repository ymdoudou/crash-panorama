#!/usr/bin/env python3
"""
industry_panel_bootstrap.py — §5.6 面板的依赖稳健不确定性（FINR R2 审稿人 3 第 2、3 条）

━━ 审稿人要什么 ━━
  第 2 条  移位检验跨区制移动标签、把序列首尾接起来；Friedman/Wilcoxon 假定行业独立，
           Holm 只管多重比较不管依赖。要一个容纳时间结构与行业共同冲击的检验。
  第 3 条  AUC 的高低（排序表现）、对零假设的证据（p 值）、量与量之间的差异，是三件事。
           要报 AUC 的不确定性，直接检验配对差；科技组显著、传统组不显著不等于
           效应只在科技组，要直接比较两组。

━━ 设计 ━━
  A  平稳 block bootstrap（Politis & Romano 1994），重抽的单位是**交易日**：
     抽中某日就带上该日全部行业的行，所以行业间的共同冲击原样保留；
     块长（平均 20 日，敏感性 10/40）覆盖 10 日前瞻窗造成的标签重叠与事件聚集。
     每次重抽重算全部 AUC 与 tear⊥dd 等残差量（残差在重抽样本内重估）。
     报：各量 AUC 的 95% 百分位区间；配对差的区间与双侧 bootstrap p；
         科技 − 传统 的组间差区间。
  B  分区制循环移位：以 2025-01-01 为界，两段**各自**循环移位，标签不跨区制、
     不把窗末接到窗首。与 industry_panel_study 的移位检验同一统计量与 p 公式。

样本不重建：读 industry_panel_study.py --dump-rows 的产物（与表 5.6 同一批行），
启动时自证 4 个量的 AUC 与冻结件逐位一致。

用法: python3 industry_panel_bootstrap.py [--rows industry_panel_rows.json] [--b 2000]
产出: stock_cache/industry_panel_bootstrap.json
"""
import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
from coupling_null_sim import avg_rank, auc_from_rank   # noqa: E402

FZ = SCRIPT_DIR / "frozen"
OUT = SCRIPT_DIR / "industry_panel_bootstrap.json"
BASE = ("tear", "d", "streak", "dd")
RESID = (("tear⊥dd", "tear", "dd"), ("d⊥dd", "d", "dd"),
         ("streak⊥dd", "streak", "dd"), ("dd⊥tear", "dd", "tear"))
PAIRS = (("tear", "dd"), ("tear", "d"), ("d", "dd"), ("d", "streak"),
         ("tear", "streak"))
REGIME_BREAK = "2025-01-01"


def resid(y_, x_):
    """秩回归残差，与 industry_panel_study.resid_on 同法（序秩，非平均秩）。"""
    ry = np.argsort(np.argsort(y_, kind="stable"), kind="stable").astype(float)
    rx = np.argsort(np.argsort(x_, kind="stable"), kind="stable").astype(float)
    mx, my = rx.mean(), ry.mean()
    sxx = ((rx - mx) ** 2).sum()
    b = ((rx - mx) * (ry - my)).sum() / sxx if sxx else 0.0
    return ry - (my + b * (rx - mx))


def aucs(V, y, idx=None):
    """全部候选量的 AUC。idx 给定时在该行子集（可重复）上算，残差量就地重估。"""
    if idx is not None:
        V = {k: v[idx] for k, v in V.items()}
        y = y[idx]
    out = {k: auc_from_rank(avg_rank(V[k]), y) for k in BASE}
    for nm, a, b in RESID:
        out[nm] = auc_from_rank(avg_rank(resid(V[a], V[b])), y)
    return out


def stationary_days(n, L, rng):
    """长度 n 的平稳 bootstrap 日序列（循环取，块长几何分布、均值 L）。"""
    out = np.empty(n, dtype=np.int64)
    out[0] = rng.integers(n)
    jump = rng.random(n) < 1.0 / L
    starts = rng.integers(n, size=n)
    for s in range(1, n):
        out[s] = starts[s] if jump[s] else (out[s - 1] + 1) % n
    return out


def boot(V, y, day, tech, L, B, seed):
    rng = np.random.default_rng(seed)
    ud = np.unique(day)
    rows_of = [np.nonzero(day == d)[0] for d in ud]
    reps = {"all": [], "tech": [], "trad": []}
    for _ in range(B):
        sel = stationary_days(len(ud), L, rng)
        idx = np.concatenate([rows_of[k] for k in sel])
        reps["all"].append(aucs(V, y, idx))
        t = tech[idx]
        reps["tech"].append(aucs(V, y, idx[t]))
        reps["trad"].append(aucs(V, y, idx[~t]))
    return reps


def ci(a):
    a = np.asarray([x for x in a if x is not None], float)
    return [round(float(np.percentile(a, 2.5)), 4), round(float(np.percentile(a, 97.5)), 4)]


def pboot(a):
    """差值为 0 的双侧 bootstrap p：2·min(P(Δ*≤0), P(Δ*≥0))，截到 1。"""
    a = np.asarray(a, float)
    return round(float(min(1.0, 2 * min(np.mean(a <= 0), np.mean(a >= 0)))), 4)


def summarize(point, reps):
    out = {"auc": {}, "pairs": {}, "tech_minus_trad": {}}
    for g in ("all", "tech", "trad"):
        out["auc"][g] = {k: {"est": round(point[g][k], 4),
                             "ci95": ci([r[k] for r in reps[g]]),
                             "se": round(float(np.std([r[k] for r in reps[g]], ddof=1)), 4)}
                         for k in point[g]}
    for a, b in PAIRS:
        d = [r[a] - r[b] for r in reps["all"]]
        out["pairs"][f"{a}-{b}"] = {"est": round(point["all"][a] - point["all"][b], 4),
                                    "ci95": ci(d), "p": pboot(d)}
    for k in point["all"]:
        d = [rt[k] - rr[k] for rt, rr in zip(reps["tech"], reps["trad"])]
        out["tech_minus_trad"][k] = {"est": round(point["tech"][k] - point["trad"][k], 4),
                                     "ci95": ci(d), "p": pboot(d)}
    return out


def regime_maps(day, dates, nshift=160):
    """两段各自循环移位的映射（目标行 ← 源行）。段内复刻 industry_panel_study.shifted 的
    组内循环；day 为轴位置，dates 为 {轴位置: 日期}。"""
    ud = np.unique(day)
    seg = np.array([dates[d] >= REGIME_BREAK for d in ud])
    segs = [ud[~seg], ud[seg]]
    pos_in = {}
    for s_, arr in enumerate(segs):
        for a_, d in enumerate(arr):
            pos_in[d] = (s_, a_)
    rows_of = {d: np.nonzero(day == d)[0] for d in ud}
    n0, n1 = len(segs[0]), len(segs[1])
    shifts = [(int(round(k * n0 / (nshift + 1))), int(round(k * n1 / (nshift + 1))))
              for k in range(1, nshift + 1)]
    maps = []
    for s0, s1 in shifts:
        m = np.empty(len(day), dtype=np.int64)
        for d in ud:
            s_, a_ = pos_in[d]
            n_, sh = (n0, s0) if s_ == 0 else (n1, s1)
            src = segs[s_][(a_ + sh) % n_]
            dr, sr = rows_of[d], rows_of[src]
            m[dr] = sr[np.arange(len(dr)) % len(sr)]
        maps.append(m)
    return maps, (n0, n1)


def regime_shift(V, y, day, dates):
    """两段各自循环移位。"""
    maps, (n0, n1) = regime_maps(day, dates)
    out = {}
    cand = dict(V)
    for nm, a, b in RESID:
        cand[nm] = resid(V[a], V[b])
    for k, v in cand.items():
        rk = avg_rank(v)
        obs = round(auc_from_rank(rk, y), 4)
        null = np.round([auc_from_rank(rk, y[m]) for m in maps], 4)
        out[k] = {"auc": obs, "p95": round(float(np.sort(null)[int(len(null) * .95)]), 4),
                  "p": round(float((np.sum(null >= obs) + 1) / (len(null) + 1)), 4)}
    return {"break": REGIME_BREAK, "n_days": [n0, n1], "n_perm": len(maps), "metrics": out}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", default=str(SCRIPT_DIR / "industry_panel_rows.json"))
    ap.add_argument("--b", type=int, default=2000)
    ap.add_argument("--blocks", default="20,10,40", help="平均块长，第一个为主口径")
    a = ap.parse_args()
    t0 = time.time()

    R = json.loads(Path(a.rows).read_text())
    if R["design"]["event_mode"] != "return":
        raise SystemExit("✗ 样本行不是中性口径（event_mode=return）")
    full = [r for r in R["rows"] if r["dd"] is not None and r["tear"] is not None]
    y = np.array([r["y"] for r in full])
    day = np.array([r["i"] for r in full])
    tech = np.array([r["tech"] for r in full])
    dates = {r["i"]: r["date"] for r in full}
    V = {k: np.array([r[k] for r in full], float) for k in BASE}

    point = {"all": aucs(V, y), "tech": aucs({k: v[tech] for k, v in V.items()}, y[tech]),
             "trad": aucs({k: v[~tech] for k, v in V.items()}, y[~tech])}
    fz = json.loads((FZ / "industry_panel_paper.json").read_text())["result"]
    bad = [f"{g}/{k} {round(point[g][k], 4)} ≠ {fz[gz]['metrics'][k]['auc']}"
           for g, gz in (("all", "全部"), ("tech", "科技"), ("trad", "传统"))
           for k in point[g] if abs(round(point[g][k], 4) - fz[gz]["metrics"][k]["auc"]) > 1e-9]
    if bad:
        raise SystemExit("✗ 样本行与冻结件不一致：\n    " + "\n    ".join(bad))
    print(f"═══ 面板 bootstrap ═══  n={len(y)} 阳性 {int(y.sum())} 交易日 {len(np.unique(day))}")
    print("  ✓ 自证：8 个量 × 3 组的 AUC 与 frozen/industry_panel_paper.json 逐位一致")

    res = {}
    for j, L in enumerate(int(x) for x in a.blocks.split(",")):
        B = a.b if j == 0 else max(500, a.b // 4)
        t1 = time.time()
        reps = boot(V, y, day, tech, L, B, seed=20261205 + L)
        res[f"L{L}"] = {"block_mean": L, "B": B, **summarize(point, reps)}
        s = res[f"L{L}"]
        print(f"\n  ── 平均块长 {L}，B={B}（{time.time() - t1:.0f}s）──")
        for k in BASE + ("tear⊥dd",):
            x = s["auc"]["all"][k]
            print(f"    {k:<9} AUC {x['est']:.4f}  95% [{x['ci95'][0]:.4f}, {x['ci95'][1]:.4f}]  se {x['se']}")
        for k, x in s["pairs"].items():
            print(f"    Δ {k:<12} {x['est']:+.4f}  95% [{x['ci95'][0]:+.4f}, {x['ci95'][1]:+.4f}]  p {x['p']}")
        for k in BASE:
            x = s["tech_minus_trad"][k]
            print(f"    科技−传统 {k:<7} {x['est']:+.4f}  95% [{x['ci95'][0]:+.4f}, {x['ci95'][1]:+.4f}]  p {x['p']}")

    rs = regime_shift(V, y, day, dates)
    print(f"\n  ── 分区制循环移位（界 {REGIME_BREAK}，两段 {rs['n_days']} 日，{rs['n_perm']} 次）──")
    fzm = fz["全部"]["metrics"]
    for k, x in rs["metrics"].items():
        print(f"    {k:<9} AUC {x['auc']:.4f}  P95 {x['p95']:.4f}  p {x['p']:.4f}"
              f"   ｜原检验 P95 {fzm[k]['null_p95']:.4f} p {fzm[k]['p']:.4f}")

    OUT.write_text(json.dumps({
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "purpose": "FINR R2 reviewer 3 comments 2-3: dependence-robust uncertainty "
                   "for the Section 5.6 panel",
        "design": {"rows": Path(a.rows).name, "n": int(len(y)), "n_pos": int(y.sum()),
                   "n_days": int(len(np.unique(day))),
                   "bootstrap": "stationary bootstrap over trading days, all industries "
                                "of a drawn day kept together; residual quantities "
                                "re-estimated within each replicate",
                   "ci": "percentile 95%", "p_pair": "2*min(P(D*<=0), P(D*>=0))"},
        "point": point, "bootstrap": res, "regime_shift": rs,
    }, ensure_ascii=False, indent=1))
    print(f"\n  → {OUT.name}  用时 {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
