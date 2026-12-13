#!/usr/bin/env python3
"""
coupling_identity_check.py — Δdd = r(1+dd) 在实际计算里有多精确（FINR R2 审稿人 3 第 1 条）

━━ 审稿人的三个技术点 ━━
  ① dd 用 250 日滚动峰值：区间内没有新高，不保证参照峰值不变（旧峰会滑出窗口）
  ② 行业 dd 与行业收益都取成员中位数：个股恒等式取中位后一般不再精确
  ③ 时序：恒等式里的 dd 属于事件区间的起点，预测量却在其前最多 10 日观测

━━ 精确形式 ━━
个股 j，dd_t = P_t / M_t − 1，M_t = 过去 250 个有收盘日的最高收盘。对任意 t0 < t1：
    log(1+dd_t1) − log(1+dd_t0) = log(1+r) − log(M_t1 / M_t0)        （恒成立）
    Δdd = r(1+dd_t0)  ⟺  M_t1 = M_t0
峰值项 log(M_t1/M_t0) > 0 是区间内创新高，< 0 是旧峰滑出窗口。

━━ 本脚本测什么 ━━
  A  个股周度区间：峰值项非零的比例，拆成「新高」与「滑出」；
     Δdd 精确值与 r(1+dd) 近似的偏差
  B  行业层（论文的实际口径）：
     Δ(中位 dd) 与 100·r_w·(1+中位dd/100) 的偏差，r_w 为中位日收益的周复合（即
     onsets_ret 用的周收益）；以及两条规则对「周度 Δdd ≤ −5」逐周判定的一致率
  C  时序：预测日 t 的 dd 与 t+k 日 dd 的 Spearman（k = 1..10），即耦合能否
     穿过 10 日前瞻窗传到预测日

周的划分与 industry_panel_study.onsets 相同：每 ISO 周最后一个交易日。
产出: stock_cache/coupling_identity.json
"""
import json
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import industry_panel_study as ips                          # noqa: E402
import coupling_null_sim as cns                             # noqa: E402

OUT = SCRIPT_DIR / "coupling_identity.json"
W0, W1, LB = ips.W0, ips.W1, ips.DD_LOOKBACK


def q(a, ps=(50, 90, 99)):
    a = np.asarray(a, dtype=float)
    return {f"p{p}": round(float(np.percentile(a, p)), 4) for p in ps}


def main():
    tc, members, tech = cns.load_static()
    cal, codes, C, keep_dd, keep_ret = cns.load_prices(members)
    print(f"═══ 恒等式精确度 ═══  个股 {len(codes)}，日历 {len(cal)} 日")

    # 周末日（窗内）
    wk_last = {}
    for i, d in enumerate(cal):
        wk_last[ips.isoweek(d)] = i
    wk_idx = [i for w, i in sorted(wk_last.items()) if W0 <= cal[i] <= W1]

    # ── A 个股 ──
    in_dd = [j for j, c in enumerate(codes) if c in keep_dd]
    newpk = slide = flat = 0
    err_pp, err_pp_flat = [], []
    for j in in_dd:
        ii = np.nonzero(~np.isnan(C[:, j]))[0]
        if len(ii) < 2:
            continue
        x = C[ii, j]
        pad = np.concatenate([np.full(LB - 1, -np.inf), x])
        M = np.lib.stride_tricks.sliding_window_view(pad, LB).max(axis=1)
        pos = {g: k for k, g in enumerate(ii)}
        # 该股在每个周末日的位置（停牌周取不到就跳过）
        ks = [pos[i] for i in wk_idx if i in pos]
        for k0, k1 in zip(ks[:-1], ks[1:]):
            dd0, dd1 = x[k0] / M[k0] - 1, x[k1] / M[k1] - 1
            r = x[k1] / x[k0] - 1
            e = (dd1 - dd0 - r * (1 + dd0)) * 100
            if M[k1] > M[k0] * (1 + 1e-12):
                newpk += 1
            elif M[k1] < M[k0] * (1 - 1e-12):
                slide += 1
            else:
                flat += 1
                err_pp_flat.append(abs(e))
            err_pp.append(abs(e))
    tot = newpk + slide + flat
    A = {"stock_weeks": tot,
         "share_peak_unchanged": round(flat / tot, 4),
         "share_new_peak": round(newpk / tot, 4),
         "share_old_peak_dropped": round(slide / tot, 4),
         "abs_err_pp_all": q(err_pp),
         "abs_err_pp_when_unchanged_max": round(float(max(err_pp_flat)), 10)}
    print(f"  A 个股周：峰值不变 {A['share_peak_unchanged']:.1%}  新高 "
          f"{A['share_new_peak']:.1%}  滑出 {A['share_old_peak_dropped']:.1%}；"
          f"峰值不变时最大偏差 {A['abs_err_pp_when_unchanged_max']:.1e} pp")

    # ── B 行业层（用论文的缓存面板）──
    dd = json.loads(ips.CACHE.read_text())
    rp = json.loads(ips.RET_CACHE.read_text())
    errs, agree, n_ev_dd, n_ev_rule, n_both = [], 0, 0, 0, 0
    ev_err = []
    for ind, ser in dd.items():
        r = rp.get(ind, {})
        byw = defaultdict(list)
        for d in ser:
            byw[ips.isoweek(d)].append(d)
        weeks = sorted(byw)
        for w0, w1 in zip(weeks[:-1], weeks[1:]):
            d0, d1 = max(byw[w0]), max(byw[w1])
            if not (W0 <= d1 <= W1):
                continue
            days = [d for d in r if d0 < d <= d1]
            if not days:
                continue
            rw = float(np.prod([1 + r[d] for d in days]) - 1)
            exact = ser[d1] - ser[d0]
            approx = 100 * rw * (1 + ser[d0] / 100)
            errs.append(abs(exact - approx))
            a_ev = exact <= ips.TIER_SEVERE
            b_ev = approx <= ips.TIER_SEVERE
            agree += a_ev == b_ev
            n_ev_dd += a_ev
            n_ev_rule += b_ev
            n_both += a_ev and b_ev
            if a_ev:
                ev_err.append(exact - approx)
    nB = len(errs)
    B = {"industry_weeks": nB,
         "abs_err_pp": q(errs),
         "corr_exact_vs_approx": None,
         "weekly_classification_agreement": round(agree / nB, 4),
         "weeks_dd_rule": int(n_ev_dd), "weeks_return_rule": int(n_ev_rule),
         "weeks_both": int(n_both),
         "share_dd_rule_weeks_reproduced": round(n_both / n_ev_dd, 4),
         "err_on_dd_rule_weeks_pp": q(np.abs(ev_err)),
         "err_on_dd_rule_weeks_mean_signed_pp": round(float(np.mean(ev_err)), 4)}
    print(f"  B 行业周 {nB}：|Δdd − 100·r(1+dd)| 中位 {B['abs_err_pp']['p50']} pp，"
          f"p99 {B['abs_err_pp']['p99']} pp")
    print(f"    逐周判定一致 {B['weekly_classification_agreement']:.2%}；"
          f"Δdd 规则 {n_ev_dd} 周中有 {n_both} 周（{B['share_dd_rule_weeks_reproduced']:.1%}）"
          f"被 r ≤ −5%/(1+dd) 复现，后者共 {n_ev_rule} 周")

    # ── C 时序 ──
    axis = sorted({d for v in dd.values() for d in v if W0 <= d <= W1})
    from scipy.stats import spearmanr
    Cres = {}
    for k in (1, 2, 5, 10):
        a_, b_ = [], []
        for ser in dd.values():
            vals = [ser.get(d) for d in axis]
            for i in range(len(axis) - k):
                if vals[i] is not None and vals[i + k] is not None:
                    a_.append(vals[i]); b_.append(vals[i + k])
        Cres[f"k{k}"] = round(float(spearmanr(a_, b_).correlation), 4)
    print(f"  C dd(t) 与 dd(t+k) 的 Spearman：{Cres}")

    OUT.write_text(json.dumps({
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "identity": "log(1+dd_t1) - log(1+dd_t0) = log(1+r) - log(M_t1/M_t0), exact; "
                    "Δdd = r(1+dd_t0) iff M_t1 = M_t0",
        "window": [W0, W1], "dd_lookback": LB, "week": "last trading day of ISO week",
        "A_stock": A, "B_industry_median": B, "C_persistence_spearman": Cres,
    }, ensure_ascii=False, indent=1))
    print(f"  → {OUT.name}")


if __name__ == "__main__":
    main()
