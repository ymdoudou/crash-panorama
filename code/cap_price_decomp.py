#!/usr/bin/env python3
"""
cap_price_decomp.py — 审稿人 3 第 5 条：cap 的价格贡献与盈利/增长贡献分开

━━ 问题 ━━
    implied_base_j(Q) = PE_j(D(Q)) / R(g_j(Q))
    base_i(Q)         = P50_j implied_base_j(Q)
    cap_i(Q)          = base_i(Q) × R(g_P75,i(Q))
PE_j(D) = mcap_j(D) / 利润TTM_j —— cap 对 D(Q) 当日的价格是一次齐次的：
所有成分股价格乘同一个因子，cap 也乘这个因子。所以 cap 的换季位移
（cap_shift 的原料）不能全归于「盈利兑现」，§6.7 那样写过头了。

━━ 分解 ━━
cap_shift 比较的是季度表里相邻的两季 (prev, Q)。对每个行业：
    Δlog cap = log cap(Q) − log cap(prev)
    反事实 base_cf(Q) = P50_j { PE_j(D(Q)) × P_j(D(prev)) / P_j(D(Q)) / R(g_j(Q)) }
               —— 盈利与增长取 Q 的，价格冻结在 D(prev)（除权不除息价）
    价格贡献   = log base(Q) − log base_cf(Q)      （R 在两者间约掉）
    非价格贡献 = Δlog cap − 价格贡献              （盈利水平、增长视野、样本构成）
年报 Q4 与次年 Q1 的生效日同为 05-01，故 Q4→Q1 这一步价格贡献恒为 0：
cap_shift 在每年 05-01 的那一跳纯粹来自盈利与增长，09-01、11-01 两跳才含价格。

━━ 自检 ━━
本脚本按 base_builder 的规则独立重算 base_i(Q)，须与 historical_cap.json 的 base 一致；
再用 historical_cap.json 的 cap 重算 cap_shift，须与 cap_accessor.cap_shift 一致。
数据是**当前**的盈利面板（财报按最新口径），不是封存时刻的 —— 封存从未记录
逐股 base 分量。与冻结的 gate_paper.cap_shift 的差异一并报告（第 4 条要用）。

产出 stock_cache/cap_price_decomp.json（研究结果，不改生产）。
"""
import bisect
import json
import math
import os
import statistics
import sys
from collections import defaultdict
from pathlib import Path

SC = Path(__file__).resolve().parent
os.chdir(SC.parent)
sys.path.insert(0, str(SC.parent)); sys.path.insert(0, str(SC))

from valuation_math import extract_quarterly_profits          # noqa: E402
from base_builder import _R_PE, _sqq_at, _pct, regime_date, STMT_PERIODS, MAX_QUARTERS, MIN_STOCKS  # noqa: E402
from cap_accessor import CapAccessor                           # noqa: E402
from price_accessor import PriceAccessor                       # noqa: E402

OUT = SC / "cap_price_decomp.json"
W0, W1 = "2024-01-01", "2026-08-26"


def main():
    val = json.loads((SC / "stock_valuation_causal.json").read_text())
    dates, stocks = val["dates"], val["stocks"]
    matrix = json.loads((SC / "m_pricing_matrix.json").read_text())["stocks"]
    ind_of = {s["code"]: s["industry"] for s in matrix if s.get("industry")}
    hc = json.loads((SC / "historical_cap.json").read_text())
    HC = hc["pe"]
    pa = PriceAccessor()

    def value_at(code, d):
        e = stocks.get(code)
        if not e:
            return None, None
        arr = e["pe"]
        k = bisect.bisect_left(dates, d) - e["i0"]
        for step in range(10):
            kk = k + step
            if kk >= len(arr):
                break
            if kk >= 0 and arr[kk] is not None:
                return arr[kk], dates[kk + e["i0"]]
        return None, None

    pcache = {}

    def price_on(code, d):
        """d 当日或其后首个交易日的除权不除息收盘。"""
        if code not in pcache:
            try:
                ser = pa.split_adjusted(code) or []
            except Exception:
                ser = []
            pcache[code] = ([r["date"] for r in ser if r.get("close")],
                            [r["close"] for r in ser if r.get("close")])
        ds, cs = pcache[code]
        k = bisect.bisect_left(ds, d)
        return cs[k] if k < len(ds) and ds[k] <= max(d, ds[k]) else None

    # ind → Q → [(code, v, r, vdate)]
    rec = defaultdict(lambda: defaultdict(list))
    for i, code in enumerate(ind_of):
        if i and i % 1000 == 0:
            print(f"  {i}/{len(ind_of)} …", flush=True)
        if code not in stocks:
            continue
        qp = extract_quarterly_profits(code, limit=STMT_PERIODS)
        if len(qp) < 5:
            continue
        for si in range(min(len(qp) - 4, MAX_QUARTERS)):
            q = qp[si]
            lab = f"{q['year']}Q{q['qn']}"
            d = regime_date(q["year"], q["qn"])
            if d > dates[-1]:
                continue
            s = _sqq_at(qp, lab)
            if s is None:
                continue
            r = _R_PE(s)
            if r <= 0:
                continue
            v, vd = value_at(code, d)
            if not v or v <= 0:
                continue
            rec[ind_of[code]][lab].append((code, v, r, vd))

    # 自检 ①：base 重算
    n_cmp = n_eq = 0
    worst = 0.0
    for ind, byq in rec.items():
        for lab, rows in byq.items():
            if len(rows) < MIN_STOCKS or ind not in HC or lab not in HC[ind]:
                continue
            b = round(_pct(sorted(v / r for _, v, r, _ in rows), 0.50), 3)
            n_cmp += 1
            dev = abs(b / HC[ind][lab]["base"] - 1)
            worst = max(worst, dev)
            n_eq += dev < 1e-3
    print(f"自检 · base 重算 vs historical_cap: {n_eq}/{n_cmp} 一致（<0.1%），最大偏差 {worst:.2%}")

    # 分解：季度表相邻两季
    quarters = hc["quarters"] if isinstance(hc["quarters"], list) else eval(hc["quarters"])
    rd = hc["regime_dates"] if isinstance(hc["regime_dates"], dict) else eval(hc["regime_dates"])
    cells = []
    for ind, byq in HC.items():
        for a, b in zip(quarters, quarters[1:]):
            if a not in byq or b not in byq or b not in rec.get(ind, {}):
                continue
            rows = rec[ind][b]
            if len(rows) < MIN_STOCKS:
                continue
            base = _pct(sorted(v / r for _, v, r, _ in rows), 0.50)
            cf, rets = [], []
            for code, v, r, vd in rows:
                p1, p0 = price_on(code, vd), price_on(code, rd[a])
                if not p1 or not p0:
                    continue
                cf.append(v * p0 / p1 / r)
                rets.append(math.log(p1 / p0))
            if len(cf) < MIN_STOCKS:
                continue
            base_cf = _pct(sorted(cf), 0.50)
            tot = math.log(byq[b]["cap"] / byq[a]["cap"])
            pr = math.log(base / base_cf)
            cells.append({"ind": ind, "prev": a, "q": b, "d_prev": rd[a], "d_q": rd[b],
                          "total": tot, "price": pr, "nonprice": tot - pr,
                          "ind_ret": statistics.median(rets), "n": len(cf)})
    print(f"分解格子 {len(cells)} 个（行业 × 相邻季度）")

    # 自检 ②：cap_shift 由 historical_cap 重算 = cap_accessor
    ca = CapAccessor()
    gate = json.loads((SC / "frozen" / "gate_paper.json").read_text())["daily"]
    mism, rev = 0, []
    for r in gate:
        live = ca.cap_shift(r["date"])
        q = ca.applicable_quarter(r["date"])
        if q is None or live is None:
            continue
        i = quarters.index(q) if q in quarters else None
        if i is None or i == 0:
            continue
        rs = sorted(HC[n][quarters[i]]["cap"] / HC[n][quarters[i - 1]]["cap"] - 1
                    for n in HC if quarters[i] in HC[n] and quarters[i - 1] in HC[n]
                    and HC[n][quarters[i - 1]]["cap"] > 0)
        mine = rs[len(rs) // 2]
        mism += abs(mine - live) > 1e-9
        if r.get("cap_shift") is not None:
            rev.append((r["date"], q, r["cap_shift"], live))
    print(f"自检 · cap_shift 重算 vs cap_accessor: 不一致 {mism} 天")

    # 冻结 vs 当前：cap_shift 被追溯改写了多少（按季度去重）
    byq = {}
    for d, q, fz, lv in rev:
        byq.setdefault(q, (d, fz, lv))
    revisions = [{"q": q, "first_day": d, "frozen": round(fz, 5), "live": round(lv, 5),
                  "diff": round(lv - fz, 5)} for q, (d, fz, lv) in sorted(byq.items())]

    # 汇总：窗口内实际生效的换季（cap_shift 在窗口里取到的那几跳）
    inwin = [c for c in cells if W0 <= c["d_q"] <= W1]
    def share(cs):
        T = [c["total"] for c in cs]; Pp = [c["price"] for c in cs]
        vt = statistics.pvariance(T)
        mt, mp = statistics.fmean(T), statistics.fmean(Pp)
        cov = sum((t - mt) * (p - mp) for t, p in zip(T, Pp)) / len(T)
        return {"n": len(cs), "price_share_cov": round(cov / vt, 3) if vt else None,
                "corr_price_total": round(cov / math.sqrt(vt * statistics.pvariance(Pp)), 3)
                if vt and statistics.pvariance(Pp) else None,
                "mean_abs_total": round(statistics.fmean(abs(t) for t in T), 4),
                "mean_abs_price": round(statistics.fmean(abs(p) for p in Pp), 4),
                "mean_abs_nonprice": round(statistics.fmean(abs(c["nonprice"]) for c in cs), 4)}
    summary = {"all_in_window": share(inwin)}
    for lab, pred in (("into_Q1", lambda c: c["q"].endswith("Q1")),
                      ("into_Q2", lambda c: c["q"].endswith("Q2")),
                      ("into_Q3", lambda c: c["q"].endswith("Q3"))):
        cs = [c for c in inwin if pred(c)]
        if cs:
            summary[lab] = share(cs)
    # 逐跳（行业中位）：cap_shift 是跨行业中位的 cap 比值，这里给同口径的中位分解
    steps = []
    for (a, b) in sorted({(c["prev"], c["q"]) for c in inwin}, key=lambda x: x[1]):
        cs = [c for c in inwin if c["q"] == b]
        steps.append({"prev": a, "q": b, "d_prev": cs[0]["d_prev"], "d_q": cs[0]["d_q"],
                      "n_ind": len(cs),
                      "med_total": round(statistics.median(c["total"] for c in cs), 4),
                      "med_price": round(statistics.median(c["price"] for c in cs), 4),
                      "med_nonprice": round(statistics.median(c["nonprice"] for c in cs), 4),
                      "med_ind_ret": round(statistics.median(c["ind_ret"] for c in cs), 4)})

    print("\n窗口内换季（行业中位，log）:")
    print(f"  {'prev→Q':<16}{'生效':<12}{'行业':>4}{'Δlog cap':>10}{'价格':>9}{'非价格':>9}{'行业收益':>10}")
    for s in steps:
        print(f"  {s['prev']+'→'+s['q']:<16}{s['d_q']:<12}{s['n_ind']:>4}{s['med_total']:>10.4f}"
              f"{s['med_price']:>9.4f}{s['med_nonprice']:>9.4f}{s['med_ind_ret']:>10.4f}")
    print("\n方差份额（cov(价格,总)/var(总)）:", json.dumps(summary, ensure_ascii=False))
    print("\ncap_shift 冻结 vs 当前:")
    for r in revisions:
        print(f"  {r}")

    # 预报力来自哪一半：三条按季常数的日序列 —— 总、纯价格、纯非价格（各取行业中位），
    # 在 §7 的同一样本（冻结窗、剔除事件日、标签 = 10 日内 SEVERE 起点）上算 AUC 与穷举移位 p。
    from onset_vs_peak_eval import auc_shift, H
    eps = json.loads((SC / "frozen" / "episodes_paper.json").read_text())["episodes"]
    axis = [r["date"] for r in gate]
    qof = {d: ca.applicable_quarter(d) for d in axis}
    eff = sorted({q for q in qof.values() if q})
    per_q = {}
    for q in eff:
        cs = [c for c in cells if c["q"] == q]
        if not cs:
            continue
        per_q[q] = {k: statistics.median(math.exp(c[k]) - 1 for c in cs)
                    for k in ("total", "price", "nonprice")}
        per_q[q]["n_ind"] = len(cs)
        per_q[q]["live_cap_shift"] = ca.cap_shift(next(d for d in axis if qof[d] == q))
    inside = {d for d in axis for e in eps if e["start"] <= d <= e["end"]}
    st = [axis.index(e["start"]) for e in eps if e["tier"] == "SEVERE" and e["start"] in axis]
    fc_i = [i for i, d in enumerate(axis) if d not in inside]
    fc_l = [any(i < s_ <= i + H for s_ in st) for i in fc_i]
    auc = {}
    for k in ("total", "price", "nonprice"):
        v = [per_q[qof[d]][k] if qof[d] in per_q else float("nan") for d in axis]
        auc[k] = auc_shift(axis, v, fc_i, fc_l)
    v = [r.get("cap_shift") if r.get("cap_shift") is not None else float("nan") for r in gate]
    auc["frozen_cap_shift"] = auc_shift(axis, v, fc_i, fc_l)
    print("\n生效季度的三条分量（行业中位）:")
    for q, x in per_q.items():
        print(f"  {q}: 总 {x['total']:+.4f}  价格 {x['price']:+.4f}  非价格 {x['nonprice']:+.4f}  (cap_accessor {x['live_cap_shift']:+.4f}, {x['n_ind']} 行业)")
    print("预报 AUC（§7 同口径）:")
    for k, a in auc.items():
        print(f"  {k:<17} {a['auc']}  p={a['p']}  n={a['n']}")

    OUT.write_text(json.dumps({
        "effective_quarters": {q: {k: (round(v, 5) if isinstance(v, float) else v) for k, v in x.items()}
                               for q, x in per_q.items()},
        "forecast_auc": auc,
        "window": [W0, W1], "self_check": {"base_eq": n_eq, "base_cmp": n_cmp,
                                           "base_worst": round(worst, 5),
                                           "cap_shift_mismatch_days": mism},
        "summary": summary, "steps": steps, "cap_shift_revisions": revisions,
        "cells": [{k: (round(v, 5) if isinstance(v, float) else v) for k, v in c.items()}
                  for c in cells if W0 <= c["d_q"] <= W1],
        "note": "当前盈利面板（最新财报口径）、当前行业映射；价格为除权不除息收盘。",
    }, ensure_ascii=False, indent=1))
    print(f"\n→ {OUT.name}")


if __name__ == "__main__":
    main()
