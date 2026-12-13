#!/usr/bin/env python3
"""
taxonomy_revert_sens.py — 审稿人 3 / Duet 复核：撤回补充表 S2 中的行业迁移后，面板检验是否改变（2026-12-14）

以 alt_partition_check.py 为母本、同一条管线，只换「自建分类」这一个输入：
    own            冻结的 code→industry（frozen/code_industry_paper.json）—— 须复现 frozen/alt_partition_paper.json 的 own
    own_rev_nf     撤回判定为 does_not_fit 的迁移（frozen/taxonomy_move_grading_paper.json）
    own_rev_nfar   再撤回 arguable
    own_rev_rec    撤回全部有记录的迁移
撤回 = 改回迁移前标签（S2 的 label_before_recorded_change；无则用东财重抓标签）。
另报：撤回后申万二级 / 证监会的科技侧集合是否变化（A.7 的科技映射按自建科技行业的成员过半判定）。

只读生产数据；产出 frozen/taxonomy_revert_sens_paper.json（研究结果，不改生产，不动冻结分类）。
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

OUT = SC / "frozen" / "taxonomy_revert_sens_paper.json"
W0, W1, H = ips.W0, ips.W1, ips.EVAL_H
SNAP = "2026-08-26"
MIN_IND, MINM = 3, ips.MIN_MEMBERS


def main():
    val = json.loads((SC / "stock_valuation_causal.json").read_text())
    dates, stocks = val["dates"], val["stocks"]
    matrix = json.loads((SC / "m_pricing_matrix.json").read_text())["stocks"]
    own = json.loads((SC / "frozen" / "code_industry_paper.json").read_text())["map"]
    import csv as _csv
    _rows = [x for x in _csv.DictReader(open(SC / "frozen" / "supplementary_table_s2.csv", encoding="utf-8-sig")) if x["type"] == "recorded adjustment"]
    _pre = {x["stock_code"]: (x["label_before_recorded_change"] or x["source_label_refetch_2026_12_14"]) for x in _rows}
    _g = json.loads((SC / "frozen" / "taxonomy_move_grading_paper.json").read_text())["moves"]
    NF = sorted(c for c, v in _g.items() if v[0] == "does_not_fit")
    AR = sorted(c for c, v in _g.items() if v[0] == "arguable")
    assert set(_g) == set(_pre), "判定清单与 S2 的有记录迁移不一致"
    def _rev(codes):
        o = dict(own); o.update({c: _pre[c] for c in codes}); return o
    own_nf, own_nfar, own_rec = _rev(NF), _rev(NF + AR), _rev(list(_pre))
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
    def tech_map_with(base, part):
        cnt = defaultdict(lambda: [0, 0])
        for c, g in part.items():
            cnt[g][1] += 1; cnt[g][0] += base.get(c) in tech_own
        return {g for g, (a, n) in cnt.items() if a / n > .5}
    sw_diff = {k: sorted(tech_map_with(b, sw_snap) ^ tech_sw) for k, b in (("nf", own_nf), ("nfar", own_nfar), ("rec", own_rec))}
    csrc_diff = {k: sorted(tech_map_with(b, csrc) ^ tech_csrc) for k, b in (("nf", own_nf), ("nfar", own_nfar), ("rec", own_rec))}
    print("申万二级科技集合变化:", sw_diff, " 证监会:", csrc_diff, flush=True)
    PARTS = [("own", own, None, tech_own), ("own_rev_nf", own_nf, None, tech_own),
             ("own_rev_nfar", own_nfar, None, tech_own), ("own_rev_rec", own_rec, None, tech_own)]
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

    out["sw_tech_diff"] = sw_diff; out["csrc_tech_diff"] = csrc_diff
    out["n_reverted"] = {"nf": len(NF), "nfar": len(NF) + len(AR), "rec": len(_pre)}
    base = json.loads((SC / "frozen" / "alt_partition_paper.json").read_text())["own"]
    out["self_check_vs_frozen_own"] = all(out["own"][k]["auc"] == base[k]["auc"] and out["own"][k]["p"] == base[k]["p"]
                                          for k in ("tear", "d", "dd", "streak"))
    print("自检 · 复现冻结 A.7 own:", out["self_check_vs_frozen_own"])
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"→ {OUT.name}")


if __name__ == "__main__":
    main()
