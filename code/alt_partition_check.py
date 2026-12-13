#!/usr/bin/env python3
"""
alt_partition_check.py — 审稿人 3 第 4 条：替代行业划分下的敏感性检验（主口径仍是自建分类）

四个划分，同一条管线（定义见 csrc_partition_check.py 的说明，本脚本是它的推广）：
    own       自建分类（2026-08-26 快照）—— 论文主口径，按同一管线重建作对照基线
    csrc      证监会行业分类（84 类，快照）
    sw2       申万二级（131 类），2026-08-26 时点的归属套用全部历史 —— 与自建同一种「快照」处理
    sw2_pit   申万二级，**逐日按当时有效的归属**（stock_industry_clf_hist_sw 的变动历史）：
              m 与回撤/收益面板按 t 日归属聚合，cap(Q) 按 D(Q) 日归属聚合
              —— 第 4 条要的「历史归属」的直接检验：快照与时点归属差多少

科技侧映射一律机械：某行业成员按个数过半落在论文科技行业（bw_paper）里即记为科技（按快照计算）。

自检：own 与 csrc 两个静态划分须复现 csrc_partition_check.json 的面板 AUC 与 p。
申万分类历史快照存 sw_clf_hist_snapshot_20261212.json（akshare 2026-12-12 取得）。

产出 stock_cache/alt_partition_check.json（研究结果，不改生产）。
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
from coupling_null_sim import load_prices, returns_matrix, dd_matrix, shift_maps, evaluate  # noqa: E402
from onset_vs_peak_eval import auc_shift                                  # noqa: E402

OUT = SC / "alt_partition_check.json"
W0, W1, H = ips.W0, ips.W1, ips.EVAL_H
SNAP = "2026-08-26"
MIN_IND, MINM = 3, ips.MIN_MEMBERS


def main():
    val = json.loads((SC / "stock_valuation_causal.json").read_text())
    dates, stocks = val["dates"], val["stocks"]
    matrix = json.loads((SC / "m_pricing_matrix.json").read_text())["stocks"]
    own = {s["code"]: s["industry"] for s in matrix if s.get("industry")}
    codes_all = sorted(own)
    cls = json.loads((SC / "industry_classification.json").read_text())
    csrc = {c: cls[c]["csrc_industry"] for c in own if c in cls and cls[c].get("csrc_industry")}
    swh = defaultdict(list)
    for r in json.loads((SC / "sw_clf_hist_snapshot_20261212.json").read_text())["rows"]:
        swh[r["symbol"]].append((r["start_date"], r["industry_code"][:4]))
    for c in swh:
        swh[c].sort()

    def sw_at(c, d):
        xs = swh.get(c)
        if not xs:
            return None
        k = bisect.bisect_right([x[0] for x in xs], d) - 1
        return xs[k][1] if k >= 0 else None
    sw_snap = {c: sw_at(c, SNAP) for c in own if sw_at(c, SNAP)}
    tech_own = set(json.loads((SC / "frozen" / "bw_paper.json").read_text())["tech_industries"]["list"])

    def tech_map(part):
        cnt = defaultdict(lambda: [0, 0])
        for c, g in part.items():
            cnt[g][1] += 1
            cnt[g][0] += own.get(c) in tech_own
        return ({g for g, (a, n) in cnt.items() if a / n > .5},
                {g: {"n": n, "tech_share": round(a / n, 3)} for g, (a, n) in cnt.items()})

    # 划分 = (名字, 静态 dict 或 None, 时点函数 或 None, 科技集合)
    tech_csrc, map_csrc = tech_map(csrc)
    tech_sw, map_sw = tech_map(sw_snap)
    PARTS = [("own", own, None, tech_own), ("csrc", csrc, None, tech_csrc),
             ("sw2", sw_snap, None, tech_sw), ("sw2_pit", None, sw_at, tech_sw)]
    print(f"科技行业数：自建 {len(tech_own)} / 证监会 {len(tech_csrc)} / 申万二级 {len(tech_sw)}")

    def label_of(part, fn, c, d):
        return part.get(c) if part is not None else fn(c, d)

    # ── 逐股季度记录（与划分无关）──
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
    recs = defaultdict(list)
    for code in codes_all:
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

    # PE 矩阵（窗内）
    wi0, wi1 = bisect.bisect_left(dates, W0), bisect.bisect_right(dates, W1)
    axis_v = dates[wi0:wi1]
    PE = np.full((len(axis_v), len(codes_all)), np.nan)
    for j, c in enumerate(codes_all):
        e = stocks.get(c)
        if not e:
            continue
        for t in range(len(axis_v)):
            k = wi0 + t - e["i0"]
            if 0 <= k < len(e["pe"]):
                x = e["pe"][k]
                if x is not None and 0 < x < 2000:
                    PE[t, j] = x

    # 价格（全体一次）
    cal, pcodes, C, keep_dd, keep_ret = load_prices({"all": codes_all})
    R = returns_matrix(C)
    D = dd_matrix(C)
    pcol = {c: j for j, c in enumerate(pcodes)}
    eps = json.loads((SC / "frozen" / "episodes_paper.json").read_text())["episodes"]
    gate = json.loads((SC / "frozen" / "gate_paper.json").read_text())["daily"]
    gaxis = [r["date"] for r in gate]

    def run(name, part, fn, tech):
        # 每个日期轴上的归属矩阵（整数 id）
        inds = sorted({label_of(part, fn, c, d) for c in codes_all for d in (W0, SNAP)
                       if label_of(part, fn, c, d)} |
                      ({v for v in part.values()} if part is not None else set()))
        iid = {g: k for k, g in enumerate(inds)}

        def lab_matrix(day_list, cols):
            M = np.full((len(day_list), len(cols)), -1, dtype=np.int32)
            for j, c in enumerate(cols):
                if part is not None:
                    g = part.get(c)
                    if g is not None:
                        M[:, j] = iid[g]
                else:
                    xs = swh.get(c)
                    if not xs:
                        continue
                    for t, d in enumerate(day_list):
                        k = bisect.bisect_right([x[0] for x in xs], d) - 1
                        if k >= 0 and xs[k][1] in iid:
                            M[t, j] = iid[xs[k][1]]
            return M
        # cap
        caps = defaultdict(dict)
        for lab, rows in recs.items():
            by = defaultdict(list)
            for code, b, g in rows:
                gl = label_of(part, fn, code, qd[lab])
                if gl is not None:
                    by[gl].append((b, g))
            for gl, xs in by.items():
                if len(xs) >= MIN_IND:
                    caps[gl][lab] = (_pct(sorted(b for b, _ in xs), .5) *
                                     _R_PE(_pct(sorted(g for _, g in xs), .75)))
        qorder = {gl: sorted(caps[gl], key=lambda q: (qd[q], q)) for gl in caps}
        # m → d
        Mv = lab_matrix(axis_v, codes_all)
        dser = {}
        for gl, k in iid.items():
            if gl not in caps:
                continue
            sub = np.where(Mv == k, PE, np.nan)
            ok = (~np.isnan(sub)).sum(1) >= MIN_IND
            qs, qds = qorder[gl], [qd[q] for q in qorder[gl]]
            ser = {}
            for t in np.nonzero(ok)[0]:
                day = axis_v[t]
                i = bisect.bisect_right(qds, day) - 1
                if i < 0:
                    continue
                # 并列生效日取较晚季度：qorder 已按 (生效日, 季度) 排，取 ≤day 的最后一个即是
                ser[day] = float(np.nanmedian(sub[t])) / caps[gl][qs[i]] - 1
            if ser:
                dser[gl] = ser
        # 面板：dd / 收益中位
        Mp = lab_matrix(cal, pcodes)
        kd = np.array([c in keep_dd for c in pcodes]); kr = np.array([c in keep_ret for c in pcodes])
        dd, rp = {}, {}
        for gl, k in iid.items():
            if gl not in dser:
                continue
            for src, keep, out, nd in ((D, kd, dd, 3), (R, kr, rp, 6)):
                sub = np.where((Mp == k) & keep[None, :], src, np.nan)
                ok = (~np.isnan(sub)).sum(1) >= MINM
                if ok.any():
                    med = np.nanmedian(sub[ok], axis=1)
                    out[gl] = {cal[i]: round(float(v), nd) for i, v in zip(np.nonzero(ok)[0], med)}
        ev = {gl: [e for e in ips.onsets_ret(rp.get(gl, {}), ips.RET_THR) if W0 <= e["date"] <= W1]
              for gl in dd}
        axis = sorted({x for v in dd.values() for x in v if W0 <= x <= W1})
        pos = {x: i for i, x in enumerate(axis)}
        trad_med = {}
        for x in axis:
            vs = [s[x] for g, s in dser.items() if g not in tech and x in s]
            if vs:
                trad_med[x] = st.median(vs)
        rows = []
        for gl in sorted(dd):
            ev_idx = sorted(pos[e["date"]] for e in ev[gl] if e["date"] in pos)
            inside = set()
            for j in ev_idx:
                inside.update(range(j - 4, j + 1))
            streak = 0
            for i, x in enumerate(axis):
                dv = dser[gl].get(x)
                streak = streak + 1 if (dv is not None and dv > 0) else 0
                if dv is None or i in inside or x not in trad_med or dd[gl].get(x) is None:
                    continue
                rows.append((i, dv, dv - trad_med[x], streak, dd[gl][x],
                             any(i < j <= i + H for j in ev_idx)))
        P = np.array([r[0] for r in rows]); Y = np.array([r[5] for r in rows])
        maps, _ = shift_maps(P, np.arange(len(P)))
        res = {"n_ind_d": len(dser), "n_ind": len(dd), "n_tech": sum(1 for g in dd if g in tech),
               "n_events": sum(len(v) for v in ev.values())}
        for k, col in (("tear", 2), ("d", 1), ("dd", 4), ("streak", 3)):
            res[k] = evaluate(np.array([r[col] for r in rows], float), Y, P, maps=maps)
        gap = {}
        for x in gaxis:
            t_ = [s[x] for g, s in dser.items() if g in tech and x in s]
            r_ = [s[x] for g, s in dser.items() if g not in tech and x in s]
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
        print(f"\n[{name}] d 行业 {res['n_ind_d']}，面板行业 {res['n_ind']}（科技 {res['n_tech']}） 事件 {res['n_events']}")
        for k in ("tear", "d", "dd", "streak"):
            print(f"   {k:<7} AUC {res[k]['auc']}  P95 {res[k]['p95']}  p {res[k]['p']}  n={res[k]['n']} pos={res[k]['n_pos']}")
        print(f"   gap 预报 AUC {res['gap_forecast']['auc']}  p {res['gap_forecast']['p']}   gap>0 {res['gap_pos_pct']}", flush=True)
        return res

    out = {"tech_mapping": {"csrc": map_csrc, "sw2": map_sw},
           "tech_sets": {"csrc": sorted(tech_csrc), "sw2": sorted(tech_sw)},
           "sw2_changed_in_window": sum(1 for c in own if sw_at(c, W0) and sw_at(c, SNAP)
                                         and sw_at(c, W0) != sw_at(c, SNAP))}
    for name, part, fn, tech in PARTS:
        out[name] = run(name, part, fn, tech)

    # 自检：静态划分复现 csrc_partition_check
    prev = json.loads((SC / "csrc_partition_check.json").read_text())
    chk = {}
    for name, key in (("own", "own_rebuilt"), ("csrc", "csrc")):
        chk[name] = all(out[name][k]["auc"] == prev[key][k]["auc"] and out[name][k]["p"] == prev[key][k]["p"]
                        for k in ("tear", "d", "dd", "streak"))
    out["self_check_vs_csrc_script"] = chk
    print("\n自检 · 复现 csrc_partition_check:", chk)
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"→ {OUT.name}")


if __name__ == "__main__":
    main()
