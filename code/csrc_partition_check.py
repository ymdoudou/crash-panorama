#!/usr/bin/env python3
"""
csrc_partition_check.py — 审稿人 3 第 4 条：换一个合理的行业划分，结论还在不在

━━ 替代划分 ━━
证监会行业分类（industry_classification.json 的 csrc_industry，个股级，官方口径，
与自建分类同一接口取得、此前只作交叉参照、从未进入演算）。它是监管口径、
不经我们任何手工修正，正好回答「自建分类是否左右了结论」。

━━ 同一条管线跑两遍 ━━
为了比较公平，自建划分也**按同一条管线重建**一次，而不是拿冻结结果去比：
    m_i(t)   = 行业内 PE_TTM 中位（0 < PE < 2000，≥3 只）            —— t_causal_builder 同法
    cap_i(Q) = P50{ PE_j(D(Q)) / R(g_j) } × R(P75 g)，≥3 只           —— base_builder 同法，R 全部自算
    d_i(t)   = m_i(t) / cap_i(Q(t)) − 1，Q(t) = 生效日 ≤ t 的最晚季度（并列取较晚季度）
    tear_i   = d_i − median{d_j : j 传统}                              —— industry_panel_study 同法
    gap(t)   = median{d 科技} − median{d 传统}                         —— §5 的撕裂
    面板     成员股 250 日回撤中位 dd、收益中位、周收益 ≤ −5% 事件（≥8 只），剔事件当周，
             标签 = 未来 10 日内事件开始；AUC + 论文原版循环移位 p
科技侧的映射：证监会行业里，成员股按个数**过半**落在论文科技行业（bw_paper）里的记为科技。
映射规则是机械的、可审计的，逐行业的占比一并落盘。

产出 stock_cache/csrc_partition_check.json（研究结果，不改生产）。
"""
import bisect
import json
import os
import statistics as st
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

SC = Path(__file__).resolve().parent
os.chdir(SC.parent)
sys.path.insert(0, str(SC.parent)); sys.path.insert(0, str(SC))

from valuation_math import extract_quarterly_profits                      # noqa: E402
from base_builder import _R_PE, _sqq_at, _pct, regime_date, STMT_PERIODS, MAX_QUARTERS  # noqa: E402
import industry_panel_study as ips                                        # noqa: E402
from coupling_null_sim import (load_prices, returns_matrix, industry_panels,  # noqa: E402
                               avg_rank, auc_from_rank, shift_maps, evaluate)
from onset_vs_peak_eval import auc_shift                                  # noqa: E402

OUT = SC / "csrc_partition_check.json"
W0, W1, H = ips.W0, ips.W1, ips.EVAL_H
MIN_IND = 3


def main():
    val = json.loads((SC / "stock_valuation_causal.json").read_text())
    dates, stocks = val["dates"], val["stocks"]
    matrix = json.loads((SC / "m_pricing_matrix.json").read_text())["stocks"]
    own = {s["code"]: s["industry"] for s in matrix if s.get("industry")}
    cls = json.loads((SC / "industry_classification.json").read_text())
    csrc = {c: cls[c]["csrc_industry"] for c in own
            if c in cls and cls[c].get("csrc_industry")}
    tech_own = set(json.loads((SC / "frozen" / "bw_paper.json").read_text())
                   ["tech_industries"]["list"])
    print(f"自建 {len(set(own.values()))} 类 / 证监会 {len(set(csrc.values()))} 类，"
          f"有证监会标签 {len(csrc)}/{len(own)} 只")

    # 证监会侧的科技映射：成员过半在自建科技行业
    cnt = defaultdict(lambda: [0, 0])
    for c, g in csrc.items():
        cnt[g][1] += 1
        cnt[g][0] += own.get(c) in tech_own
    tech_csrc = {g for g, (a, n) in cnt.items() if a / n > 0.5}
    mapping = {g: {"n": n, "tech_share": round(a / n, 3), "tech": g in tech_csrc}
               for g, (a, n) in sorted(cnt.items(), key=lambda x: -x[1][0] / x[1][1])}
    print(f"证监会科技行业 {len(tech_csrc)} 个: {sorted(tech_csrc)}")

    # ── 逐股输入（与划分无关，算一次）──
    wi0, wi1 = bisect.bisect_left(dates, W0), bisect.bisect_right(dates, W1)
    axis_v = dates[wi0:wi1]

    def value_at(code, d):
        e = stocks.get(code)
        if not e:
            return None
        arr = e["pe"]
        k = bisect.bisect_left(dates, d) - e["i0"]
        for step in range(10):
            kk = k + step
            if kk >= len(arr):
                break
            if kk >= 0 and arr[kk] is not None:
                return arr[kk]
        return None

    recs = defaultdict(list)          # Q -> [(code, v/r, g)]
    for code in own:
        if code not in stocks:
            continue
        qp = extract_quarterly_profits(code, limit=STMT_PERIODS)
        if len(qp) < 5:
            continue
        for si in range(min(len(qp) - 4, MAX_QUARTERS)):
            q = qp[si]
            lab = f"{q['year']}Q{q['qn']}"
            D = regime_date(q["year"], q["qn"])
            if D > W1 or D < "2023-05-01":
                continue
            g = _sqq_at(qp, lab)
            if g is None:
                continue
            r = _R_PE(g)
            v = value_at(code, D)
            if r <= 0 or not v or v <= 0:
                continue
            recs[lab].append((code, v / r, g))
    qd = {lab: regime_date(int(lab[:4]), int(lab[-1])) for lab in recs}
    qorder = sorted(qd, key=lambda q: (qd[q], q))

    def build_d(part):
        caps = defaultdict(dict)
        for lab, rows in recs.items():
            by = defaultdict(list)
            for code, b, g in rows:
                if code in part:
                    by[part[code]].append((b, g))
            for ind, xs in by.items():
                if len(xs) >= MIN_IND:
                    caps[ind][lab] = (_pct(sorted(b for b, _ in xs), .5) *
                                      _R_PE(_pct(sorted(g for _, g in xs), .75)))
        mem = defaultdict(list)
        for c, i in part.items():
            if c in stocks:
                mem[i].append(c)
        d = {}
        for ind, codes in mem.items():
            if ind not in caps:
                continue
            arrs = []
            for c in codes:
                e = stocks[c]
                a = np.full(len(axis_v), np.nan)
                for t in range(len(axis_v)):
                    k = wi0 + t - e["i0"]
                    if 0 <= k < len(e["pe"]) and e["pe"][k] is not None and 0 < e["pe"][k] < 2000:
                        a[t] = e["pe"][k]
                arrs.append(a)
            A = np.vstack(arrs)
            ok = (~np.isnan(A)).sum(0) >= MIN_IND
            ser = {}
            for t in np.nonzero(ok)[0]:
                day = axis_v[t]
                avail = [q for q in qorder if qd[q] <= day and q in caps[ind]]
                if not avail:
                    continue
                q = max(avail, key=lambda x: (qd[x], x))
                m = float(np.nanmedian(A[:, t]))
                ser[day] = m / caps[ind][q] - 1
            if ser:
                d[ind] = ser
        return d, dict(mem)

    d_own, mem_own = build_d(own)
    d_csrc, mem_csrc = build_d(csrc)
    print(f"d 序列：自建 {len(d_own)} 行业 / 证监会 {len(d_csrc)} 行业")

    # 自检：自建划分重建的 d 与冻结 d（t_causal_paper 的 r−1）对照
    fz = json.loads((SC / "frozen" / "t_causal_paper.json").read_text())["industries"]
    diffs = []
    for ind, ser in d_own.items():
        F = (fz.get(ind) or {}).get("dates") or {}
        for day, v in ser.items():
            r = (F.get(day) or {}).get("r")
            if r is not None:
                diffs.append(abs(v - (r - 1)))
    diffs.sort()
    selfchk = {"n": len(diffs), "median_abs": round(diffs[len(diffs) // 2], 5),
               "p90_abs": round(diffs[int(.9 * len(diffs))], 5),
               "share_within_0.01": round(sum(x <= .01 for x in diffs) / len(diffs), 4)}
    print("自检 · 自建重建 d vs 冻结 r−1:", selfchk)

    # ── 价格面板（两个划分共用一次价格加载）──
    allmem = defaultdict(list)
    for tag, mem in (("O", mem_own), ("C", mem_csrc)):
        for ind, codes in mem.items():
            allmem[tag + ind] = codes
    cal, codes, C, keep_dd, keep_ret = load_prices(allmem)
    R = returns_matrix(C)

    eps = json.loads((SC / "frozen" / "episodes_paper.json").read_text())["episodes"]
    gate = json.loads((SC / "frozen" / "gate_paper.json").read_text())["daily"]
    gaxis = [r["date"] for r in gate]

    def panel(dser, mem, tech, label):
        dd, rp = industry_panels(cal, codes, C, R, mem, keep_dd, keep_ret)
        dd = {k: v for k, v in dd.items() if k in dser}
        ev = {ind: [e for e in ips.onsets_ret(rp.get(ind, {}), ips.RET_THR)
                    if W0 <= e["date"] <= W1] for ind in dd}
        axis = sorted({x for v in dd.values() for x in v if W0 <= x <= W1})
        pos = {x: i for i, x in enumerate(axis)}
        trad_med = {}
        for x in axis:
            vs = [s[x] for i, s in dser.items() if i not in tech and x in s]
            if vs:
                trad_med[x] = st.median(vs)
        rows = []
        for ind in sorted(dd):
            ev_idx = sorted(pos[e["date"]] for e in ev[ind] if e["date"] in pos)
            inside = set()
            for j in ev_idx:
                inside.update(range(j - 4, j + 1))
            streak = 0
            for i, x in enumerate(axis):
                dv = dser[ind].get(x)
                streak = streak + 1 if (dv is not None and dv > 0) else 0
                if dv is None or i in inside or x not in trad_med or dd[ind].get(x) is None:
                    continue
                rows.append((i, dv, dv - trad_med[x], streak, dd[ind][x],
                             any(i < j <= i + H for j in ev_idx), ind in tech))
        P = np.array([r[0] for r in rows]); Y = np.array([r[5] for r in rows])
        maps, _ = shift_maps(P, np.arange(len(P)))
        res = {"n_ind": len(dd), "n_tech": sum(1 for i in dd if i in tech),
               "n_events": sum(len(v) for v in ev.values())}
        for k, col in (("tear", 2), ("d", 1), ("dd", 4), ("streak", 3)):
            res[k] = evaluate(np.array([r[col] for r in rows], float), Y, P, maps=maps)
        # gap：§5 的撕裂，市场级 SEVERE 起点的预报 AUC
        gap = {}
        for x in gaxis:
            t_ = [s[x] for i, s in dser.items() if i in tech and x in s]
            r_ = [s[x] for i, s in dser.items() if i not in tech and x in s]
            if t_ and r_:
                gap[x] = st.median(t_) - st.median(r_)
        inside_g = {x for x in gaxis for e in eps if e["start"] <= x <= e["end"]}
        stt = [gaxis.index(e["start"]) for e in eps if e["tier"] == "SEVERE" and e["start"] in gaxis]
        fi = [i for i, x in enumerate(gaxis) if x not in inside_g]
        fl = [any(i < s_ <= i + H for s_ in stt) for i in fi]
        res["gap_forecast"] = auc_shift(gaxis, [gap.get(x, np.nan) for x in gaxis], fi, fl)
        by = defaultdict(list)
        for x, v in gap.items():
            by[x[:4]].append(v > 0)
        res["gap_pos_pct"] = {y: round(100 * sum(v) / len(v), 1) for y, v in sorted(by.items())}
        print(f"\n[{label}] 行业 {res['n_ind']}（科技 {res['n_tech']}） 事件 {res['n_events']}")
        for k in ("tear", "d", "dd", "streak"):
            print(f"   {k:<7} AUC {res[k]['auc']}  P95 {res[k]['p95']}  p {res[k]['p']}  n={res[k]['n']} pos={res[k]['n_pos']}")
        print(f"   gap 预报 AUC {res['gap_forecast']['auc']}  p {res['gap_forecast']['p']}   gap>0 占比 {res['gap_pos_pct']}")
        return res

    out = {"self_check_own_rebuild": selfchk, "csrc_tech_mapping": mapping,
           "own_rebuilt": panel(d_own, mem_own, tech_own, "自建划分·重建"),
           "csrc": panel(d_csrc, mem_csrc, tech_csrc, "证监会划分")}
    fr = json.loads((SC / "frozen" / "industry_panel_paper.json").read_text())
    g = (fr.get("result") or {}).get("全部") or {}
    out["frozen_reference"] = {k: (g.get("metrics") or {}).get(k, {}).get("auc")
                               for k in ("tear", "d", "dd", "streak")}
    print("\n冻结参照（自建，论文）:", out["frozen_reference"])
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"→ {OUT.name}")


if __name__ == "__main__":
    main()
