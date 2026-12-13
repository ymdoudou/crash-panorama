#!/usr/bin/env python3
"""
coupling_null_sim.py — 无可预测性世界里，dd 的 AUC 还剩多少（FINR R2 审稿人 3 第 1 条）

━━ 审稿人要什么 ━━
「Please support the attribution with a controlled analysis, such as simulations
without return predictability, and report how the event samples differ.」
§5.6 说 dd 在两个共用参照物的事件口径下显著、在中性口径下不显著，并把差异
归因于耦合。审稿人指出三种口径改变的是被预测的目标本身，归因需要受控实验。

━━ 设计 ━━
把交易日整体重抽样（同一天所有股票一起抽，保留横截面相关），重建每只股票的
价格路径，再走一遍与 industry_panel_study.py 完全相同的
    成员股 250 日滚动回撤 → 行业中位 → 三种事件口径 → 样本行 → AUC → 循环移位检验
在这样的世界里，未来收益与过去独立，dd 没有任何真实预测力。
    iid    逐日独立抽样：只剩代数通道（事件定义与 dd 共用参照物）
    block  平稳 bootstrap，平均块长 20 日：代数通道 + 波动聚集通道
两者之差就是「深回撤时波动更大、任何门槛都更容易触发」那一部分。
每次模拟都跑论文原版的移位检验，因此同时得到该检验在零假设下的拒绝率。

━━ 单一定义 ━━
三个事件口径直接 import industry_panel_study 的 onsets / onsets_ret / onsets_jump，
不重写。样本行、标签、移位映射按该脚本逐行复刻（向量化），启动时两道自证：
  自证一  在论文所用的缓存面板上复算，三个口径的 n_events / n_sample / n_pos /
          dd 的 AUC、P95、p 必须与 frozen/industry_panel*_paper.json 逐位一致
  自证二  本脚本自己从个股价格建的面板，与缓存面板在窗内的偏差要报出来；
          模拟用的是前者，所以「真实数据」一行用前者重算，与模拟同一条管线

用法: python3 coupling_null_sim.py [--n-sim 200] [--workers 8] [--quick]
产出: stock_cache/coupling_null_sim.json
"""
import argparse
import json
import sys
import time
from collections import defaultdict
from datetime import datetime
from multiprocessing import Pool
from pathlib import Path

import numpy as np

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

import industry_panel_study as ips                          # noqa: E402
from price_accessor import PriceAccessor                    # noqa: E402

FZ = SCRIPT_DIR / "frozen"
OUT = SCRIPT_DIR / "coupling_null_sim.json"
MODES = ("dd", "return", "jump")
FROZEN_BY_MODE = {"return": "industry_panel_paper.json",
                  "dd": "industry_panel_dd_paper.json",
                  "jump": "industry_panel_jump_paper.json"}
W0, W1, H = ips.W0, ips.W1, ips.EVAL_H
LB, MINM = ips.DD_LOOKBACK, ips.MIN_MEMBERS


# ══════════════════════════ 静态输入（与价格无关） ══════════════════════════

def load_static():
    tc = json.loads((FZ / "t_causal_paper.json").read_text())["industries"]
    cls = json.loads((SCRIPT_DIR / "industry_classification.json").read_text())
    members = defaultdict(list)
    for c, v in cls.items():
        i = v.get("industry")
        if i in tc:
            members[i].append(c)
    tech = set(json.loads((FZ / "bw_paper.json").read_text())
               ["tech_industries"]["list"])
    return tc, dict(members), tech


def row_mask(tc, tech, axis):
    """(行业, 轴位置) 上 d 与 tear 都存在的格子 —— 与价格无关，模拟间不变。"""
    trad_ok = set()
    for d in axis:
        for ind, cell in tc.items():
            if ind in tech:
                continue
            if (cell.get("dates", {}).get(d) or {}).get("r") is not None:
                trad_ok.add(d)
                break
    ok = {}
    for ind, cell in tc.items():
        dts = cell.get("dates", {})
        ok[ind] = np.array([(dts.get(d) or {}).get("r") is not None and d in trad_ok
                            for d in axis], dtype=bool)
    return ok


# ══════════════════════════ 事件 → 样本行 → AUC ══════════════════════════

def events(mode, dd, rp):
    if mode == "dd":
        ev = {ind: ips.onsets(v) for ind, v in dd.items()}
    elif mode == "return":
        ev = {ind: ips.onsets_ret(rp.get(ind, {}), ips.RET_THR) for ind in dd}
    else:
        ev = {ind: ips.onsets_jump(rp.get(ind, {}), 24, 0.01) for ind in dd}
    return {k: [e for e in v if W0 <= e["date"] <= W1] for k, v in ev.items()}


def build_rows(ev, dd, mask, tech, axis):
    """复刻 industry_panel_study.main 的样本行：剔事件当周，标签为未来 H 日内有事件开始。
    返回 (day_pos, ddv, y, is_tech, ind_id) 五个等长数组，行序 = 行业升序 × 轴升序。"""
    pos = {d: i for i, d in enumerate(axis)}
    n_ax = len(axis)
    P, V, Y, T, I = [], [], [], [], []
    for k, ind in enumerate(sorted(dd)):
        m = mask.get(ind)
        if m is None:
            continue
        ev_idx = sorted(pos[e["date"]] for e in ev.get(ind, []) if e["date"] in pos)
        inside = np.zeros(n_ax, dtype=bool)
        lab = np.zeros(n_ax, dtype=bool)
        for j in ev_idx:
            inside[max(0, j - 4): j + 1] = True
            lab[max(0, j - H): j] = True           # i < j <= i+H  ⟺  j-H <= i < j
        ddser = dd[ind]
        ddv = np.array([ddser.get(d, np.nan) for d in axis], dtype=float)
        keep = m & ~inside & ~np.isnan(ddv)
        ii = np.nonzero(keep)[0]
        P.append(ii); V.append(ddv[ii]); Y.append(lab[ii])
        T.append(np.full(len(ii), ind in tech)); I.append(np.full(len(ii), k))
    cat = np.concatenate
    return cat(P), cat(V), cat(Y), cat(T), cat(I)


def avg_rank(v):
    o = np.argsort(v, kind="mergesort")
    sv = v[o]
    r = np.empty(len(v))
    r[o] = np.arange(1, len(v) + 1)
    # 并列取平均秩
    _, start, cnt = np.unique(sv, return_index=True, return_counts=True)
    tied = cnt > 1
    for s, c in zip(start[tied], cnt[tied]):
        r[o[s:s + c]] = s + (c + 1) / 2
    return r


def auc_from_rank(rk, y):
    n1 = int(y.sum()); n0 = len(y) - n1
    if n1 == 0 or n0 == 0:
        return None
    return (rk[y].sum() - n1 * (n1 + 1) / 2) / (n1 * n0)


def shift_maps(day_pos, row_order_key):
    """复刻 shifted()：按日期分组，第 a 个日期取第 (a+sh) 个日期的标签，组内行按 t % 源组行数循环。
    by_i 的组内行序 = 原 rows 中的出现顺序（行业升序），row_order_key 即全局行号。"""
    o = np.lexsort((row_order_key, day_pos))
    dp = day_pos[o]
    ia, start, cnt = np.unique(dp, return_index=True, return_counts=True)
    a_of = np.repeat(np.arange(len(ia)), cnt)
    t_in = np.arange(len(dp)) - np.repeat(start, cnt)
    step = max(1, len(ia) // 150)
    maps = []
    for sh in range(1, len(ia), step):
        src = (a_of + sh) % len(ia)
        src_row_sorted = start[src] + t_in % cnt[src]
        m = np.empty(len(dp), dtype=np.int64)
        m[o] = o[src_row_sorted]                     # 目标行 ← 源行
        maps.append(m)
    return maps, step


def evaluate(ddv, y, day_pos, sub=None, maps=None):
    """AUC、P95、p，口径与 industry_panel_study 相同（p 为 (#≥obs+1)/(N+1)）。"""
    if sub is not None:
        ddv, y, day_pos = ddv[sub], y[sub], day_pos[sub]
    rk = avg_rank(ddv)
    obs = auc_from_rank(rk, y)
    if maps is None:
        maps, _ = shift_maps(day_pos, np.arange(len(y)))
    null = np.array([auc_from_rank(rk, y[m]) for m in maps])
    obs4 = round(obs, 4)
    null4 = np.round(null, 4)
    p = (np.sum(null4 >= obs4) + 1) / (len(null4) + 1)
    p95 = float(np.sort(null4)[int(len(null4) * .95)])
    return {"auc": obs4, "p95": round(p95, 4), "p": round(float(p), 4),
            "n_perm": len(maps), "n": int(len(y)), "n_pos": int(y.sum())}


def run_modes(dd, rp, mask, tech, axis, groups=("all",), placebo=None):
    """placebo: {名: {行业名: 轴长数组}}。占位预测量取自真实数据，与模拟世界的标签
    在时间上独立，真实 AUC 精确为 0.5，所以它们的拒绝率就是移位检验的实际水平。"""
    out = {}
    names = sorted(dd)
    for mode in MODES:
        ev = events(mode, dd, rp)
        dp, v, y, t, ik = build_rows(ev, dd, mask, tech, axis)
        res = {"n_events": sum(len(e) for e in ev.values()),
               "n_event_weeks": len({e["week"] for es in ev.values() for e in es})}
        for g in groups:
            sub = None if g == "all" else (t if g == "tech" else ~t)
            res[g] = evaluate(v, y, dp, sub)
        if placebo:
            maps, _ = shift_maps(dp, np.arange(len(y)))
            res["placebo"] = {}
            for nm, by_ind in placebo.items():
                pv = np.array([by_ind[names[k]][i] for k, i in zip(ik, dp)])
                ok = ~np.isnan(pv)
                if ok.all():
                    res["placebo"][nm] = evaluate(pv, y, dp, maps=maps)
                else:          # 占位量有缺口时子样本另算映射
                    res["placebo"][nm] = evaluate(pv, y, dp, sub=ok)
        out[mode] = res
    return out


def placebo_series(tc, tech, dd_real, axis):
    """真实的 tear、d、dd 逐行业轴长数组（缺为 nan）。"""
    trad_med = {}
    for d in axis:
        vs = [(c.get("dates", {}).get(d) or {}).get("r") for i, c in tc.items()
              if i not in tech]
        vs = [x - 1 for x in vs if x is not None]
        if vs:
            trad_med[d] = float(np.median(vs))
    out = {"tear": {}, "d": {}, "dd_real": {}}
    for ind in dd_real:
        dts = tc.get(ind, {}).get("dates", {})
        dv = np.array([((dts.get(d) or {}).get("r") or np.nan) - 1 for d in axis])
        tm = np.array([trad_med.get(d, np.nan) for d in axis])
        out["d"][ind] = dv
        out["tear"][ind] = dv - tm
        out["dd_real"][ind] = np.array([dd_real[ind].get(d, np.nan) for d in axis])
    return out


# ══════════════════════════ 个股价格 → 行业面板 ══════════════════════════

def load_prices(members):
    """全日历 × 成员股的收盘矩阵（split_adjusted，截至 W1）与入选条件。"""
    pa = PriceAccessor()
    series, keep_dd, keep_ret = {}, set(), set()
    for codes in members.values():
        for c in codes:
            try:
                ser = pa.split_adjusted(c)
            except Exception:
                ser = None
            if not ser:
                continue
            # 入选门槛按完整序列长度，与 build_dd_panel / build_ret_panel 一致
            if len(ser) >= LB // 2:
                keep_dd.add(c)
            if len(ser) >= 60:
                keep_ret.add(c)
            s = [(r["date"], r["close"]) for r in ser
                 if r.get("close") and r["close"] > 0 and r["date"] <= W1]
            if s:
                series[c] = s
    cal = sorted({d for s in series.values() for d, _ in s})
    ci = {d: i for i, d in enumerate(cal)}
    codes = sorted(series)
    C = np.full((len(cal), len(codes)), np.nan)
    for j, c in enumerate(codes):
        for d, cl in series[c]:
            C[ci[d], j] = cl
    return cal, codes, C, keep_dd, keep_ret


def returns_matrix(C):
    """逐股在自身相邻两个有收盘的日子之间的收益（停牌跨越记在复牌日），与 build_ret_panel 同。"""
    R = np.full(C.shape, np.nan)
    for j in range(C.shape[1]):
        ii = np.nonzero(~np.isnan(C[:, j]))[0]
        if len(ii) > 1:
            R[ii[1:], j] = C[ii[1:], j] / C[ii[:-1], j] - 1
    return R


def dd_matrix(C):
    """逐股相对自身过去 250 个有收盘日的最高收盘的回撤（%），与 build_dd_panel 同。"""
    D = np.full(C.shape, np.nan)
    for j in range(C.shape[1]):
        ii = np.nonzero(~np.isnan(C[:, j]))[0]
        if not len(ii):
            continue
        x = C[ii, j]
        pad = np.concatenate([np.full(LB - 1, -np.inf), x])
        pk = np.lib.stride_tricks.sliding_window_view(pad, LB).max(axis=1)
        D[ii, j] = (x / pk - 1) * 100
    return D


def industry_panels(cal, codes, C, R, members, keep_dd, keep_ret):
    D = dd_matrix(C)
    col = {c: j for j, c in enumerate(codes)}
    dd, rp = {}, {}
    for ind, mem in members.items():
        jd = [col[c] for c in mem if c in col and c in keep_dd]
        jr = [col[c] for c in mem if c in col and c in keep_ret]
        if jd:
            sub = D[:, jd]
            ok = (~np.isnan(sub)).sum(axis=1) >= MINM
            med = np.full(len(cal), np.nan)
            if ok.any():
                med[ok] = np.nanmedian(sub[ok], axis=1)
            dd[ind] = {cal[i]: round(float(med[i]), 3) for i in np.nonzero(ok)[0]}
        if jr:
            sub = R[:, jr]
            ok = (~np.isnan(sub)).sum(axis=1) >= MINM
            med = np.full(len(cal), np.nan)
            if ok.any():
                med[ok] = np.nanmedian(sub[ok], axis=1)
            rp[ind] = {cal[i]: round(float(med[i]), 6) for i in np.nonzero(ok)[0]}
    return dd, rp


# ══════════════════════════ 零假设世界 ══════════════════════════

def draw_dates(T, kind, rng, block=20):
    """合成日 s 取真实日 D[s] 的整行收益。iid：逐日独立；block：平稳 bootstrap。"""
    if kind == "iid":
        return rng.integers(1, T, size=T)              # 第 0 日无收益
    D = np.empty(T, dtype=np.int64)
    D[0] = rng.integers(1, T)
    restart = rng.random(T) < 1.0 / block
    for s in range(1, T):
        D[s] = rng.integers(1, T) if restart[s] else (D[s - 1] % (T - 1)) + 1
    return D


def synth_closes(C, R, D, rng):
    """保留每只股票的真实交易日历；在它有收盘的日子上换成抽到的那天的收益。
    抽到的那天它恰好没有收益时，从它自己的收益池里独立补抽一个。"""
    obs = ~np.isnan(C)
    Rs = R[D, :]
    first = obs & (np.cumsum(obs, axis=0) == 1)
    need = obs & ~first & np.isnan(Rs)
    if need.any():
        for j in np.nonzero(need.any(axis=0))[0]:
            pool = R[:, j][~np.isnan(R[:, j])]
            k = need[:, j]
            Rs[k, j] = rng.choice(pool, size=int(k.sum())) if len(pool) else 0.0
    L = np.where(obs & ~first, np.log1p(np.where(np.isnan(Rs), 0.0, Rs)), 0.0)
    S = np.exp(np.cumsum(L, axis=0))
    Cs = np.where(obs, S, np.nan)
    return Cs, returns_matrix(Cs)


_G = {}


def _init(state):
    _G.update(state)
    # spawn 下子进程重新 import ips，合并间隔要在这里再设一次
    ips.MERGE_GAP = state.get("merge_gap", ips.MERGE_GAP)


def one_sim(args):
    kind, seed = args
    g = _G
    rng = np.random.default_rng(seed)
    D = draw_dates(len(g["cal"]), kind, rng)
    Cs, Rs = synth_closes(g["C"], g["R"], D, rng)
    dd, rp = industry_panels(g["cal"], g["codes"], Cs, Rs, g["members"],
                             g["keep_dd"], g["keep_ret"])
    res = run_modes(dd, rp, g["mask"], g["tech"], g["axis"], placebo=g["placebo"])
    return {"kind": kind, "seed": seed,
            **{m: {"auc": r["all"]["auc"], "p": r["all"]["p"],
                   "p95": r["all"]["p95"], "n_events": r["n_events"],
                   "n_event_weeks": r["n_event_weeks"],
                   "placebo": {k: {"auc": x["auc"], "p": x["p"]}
                               for k, x in r["placebo"].items()}}
               for m, r in res.items()}}


# ══════════════════════════ 真实数据：事件样本怎么不同 ══════════════════════════

def event_overlap(dd, rp, mask, tech, axis):
    evs = {m: events(m, dd, rp) for m in MODES}
    keys = {m: {(ind, e["week"]) for ind, es in ev.items() for e in es}
            for m, ev in evs.items()}
    out = {"pairs": {}, "profile": {}}
    for a, b in (("dd", "return"), ("dd", "jump"), ("return", "jump")):
        A, B = keys[a], keys[b]
        out["pairs"][f"{a}|{b}"] = {"n_a": len(A), "n_b": len(B), "both": len(A & B),
                                    "jaccard": round(len(A & B) / len(A | B), 4)}
    for m, ev in evs.items():
        dds, wrs = [], []
        for ind, es in ev.items():
            r = rp.get(ind, {})
            for e in es:
                # 事件日前一周末的 dd：事件开始时它站在哪里
                prev = [d for d in dd[ind] if d < e["date"]]
                wk = [d for d in r if ips.isoweek(d) == e["week"]]
                if prev:
                    dds.append(dd[ind][max(prev)])
                if wk:
                    wrs.append(float(np.prod([1 + r[d] for d in wk]) - 1))
        out["profile"][m] = {"n": sum(len(e) for e in ev.values()),
                             "dd_before_median": round(float(np.median(dds)), 2),
                             "dd_before_iqr": [round(float(q), 2) for q in np.percentile(dds, [25, 75])],
                             "week_ret_median": round(float(np.median(wrs)), 4),
                             "share_week_ret_le_-5pct": round(float(np.mean(np.array(wrs) <= -0.05)), 4)}
    return out


# ══════════════════════════ 主流程 ══════════════════════════

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n-sim", type=int, default=200, help="每种零假设的模拟次数")
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--quick", action="store_true", help="每种只跑 4 次，检查管线")
    # 2026-12-12 加：合并规则是第二条机械通道，--merge-gap 0 量化它。
    # 非默认间隔时自证一必然对不上冻结件（冻结件按 3 周合并），故只在默认间隔下做。
    ap.add_argument("--merge-gap", type=int, default=ips.MERGE_GAP,
                    help=f"事件合并间隔（周），默认 {ips.MERGE_GAP} 与论文一致")
    ap.add_argument("--out", default=None, help="输出路径（默认 coupling_null_sim.json）")
    a = ap.parse_args()
    out_path = Path(a.out) if a.out else OUT
    default_gap = a.merge_gap == ips.MERGE_GAP
    ips.MERGE_GAP = a.merge_gap
    t0 = time.time()

    tc, members, tech = load_static()
    print(f"═══ 耦合的无可预测性模拟 ═══  行业 {len(members)}，成员股 "
          f"{sum(len(v) for v in members.values())}")

    # ── 自证一：缓存面板上逐位复现冻结结果 ──
    dd_c = json.loads(ips.CACHE.read_text())
    rp_c = json.loads(ips.RET_CACHE.read_text())
    axis = sorted({d for v in dd_c.values() for d in v if W0 <= d <= W1})
    mask = row_mask(tc, tech, axis)
    real_c = run_modes(dd_c, rp_c, mask, tech, axis, groups=("all", "tech", "trad"))
    bad = []
    gname = {"all": "全部", "tech": "科技", "trad": "传统"}
    for m in MODES:
        fz = json.loads((FZ / FROZEN_BY_MODE[m]).read_text())
        if fz["n_events"] != real_c[m]["n_events"]:
            bad.append(f"{m} n_events {real_c[m]['n_events']} ≠ {fz['n_events']}")
        for g, gz in gname.items():
            want = fz["result"][gz]
            got = real_c[m][g]
            for k_w, k_g in (("n", "n"), ("n_pos", "n_pos")):
                if want[k_w] != got[k_g]:
                    bad.append(f"{m}/{g} {k_w} {got[k_g]} ≠ {want[k_w]}")
            mw = want["metrics"]["dd"]
            for k_w, k_g in (("auc", "auc"), ("null_p95", "p95"), ("p", "p")):
                if abs(mw[k_w] - got[k_g]) > 1e-9:
                    bad.append(f"{m}/{g} dd {k_w} {got[k_g]} ≠ {mw[k_w]}")
        print(f"  自证一 {m:<6} 事件 {real_c[m]['n_events']:>4}  dd AUC "
              f"{real_c[m]['all']['auc']:.4f}  P95 {real_c[m]['all']['p95']:.4f}  "
              f"p {real_c[m]['all']['p']:.4f}")
    if bad and not default_gap:
        print(f"  （合并间隔 {a.merge_gap} ≠ 冻结件的 3，自证一不适用，跳过）")
        bad = []
    if bad:
        raise SystemExit("✗ 自证一失败，复刻与生产不一致：\n    " + "\n    ".join(bad))
    print("  ✓ 自证一：三口径 × 三组的事件数、样本数、阳性数、dd 的 AUC/P95/p 与冻结件逐位一致")

    # ── 自证二：自建面板与缓存面板的偏差 ──
    cal, codes, C, keep_dd, keep_ret = load_prices(members)
    R = returns_matrix(C)
    dd_s, rp_s = industry_panels(cal, codes, C, R, members, keep_dd, keep_ret)
    diff_dd = [abs(dd_s[i][d] - v) for i, s in dd_c.items() for d, v in s.items()
               if W0 <= d <= W1 and d in dd_s.get(i, {})]
    miss_dd = sum(1 for i, s in dd_c.items() for d in s
                  if W0 <= d <= W1 and d not in dd_s.get(i, {}))
    diff_rp = [abs(rp_s[i][d] - v) for i, s in rp_c.items() for d, v in s.items()
               if W0 <= d <= W1 and d in rp_s.get(i, {})]
    rebuilt = {"dd_cells": len(diff_dd), "dd_missing": miss_dd,
               "dd_exact_share": round(float(np.mean(np.array(diff_dd) < 1e-9)), 4),
               "dd_absdiff_p99": round(float(np.percentile(diff_dd, 99)), 4),
               "dd_absdiff_max": round(float(max(diff_dd)), 4),
               "ret_cells": len(diff_rp),
               "ret_exact_share": round(float(np.mean(np.array(diff_rp) < 1e-9)), 4),
               "ret_absdiff_max": round(float(max(diff_rp)), 6)}
    print(f"  自证二：自建面板与缓存 dd 一致 {rebuilt['dd_exact_share']:.1%}"
          f"（p99 偏差 {rebuilt['dd_absdiff_p99']} pp，缺 {miss_dd} 格），"
          f"收益一致 {rebuilt['ret_exact_share']:.1%}")
    real_s = run_modes(dd_s, rp_s, mask, tech, axis)
    for m in MODES:
        print(f"    自建面板 {m:<6} dd AUC {real_s[m]['all']['auc']:.4f}"
              f"（冻结 {real_c[m]['all']['auc']:.4f}）  p {real_s[m]['all']['p']:.4f}")
    overlap = event_overlap(dd_c, rp_c, mask, tech, axis)
    print(f"  事件样本重合（Jaccard）：" + "  ".join(
        f"{k} {v['jaccard']}" for k, v in overlap["pairs"].items()))
    print(f"  准备用时 {time.time() - t0:.0f}s")

    # ── 模拟 ──
    n = 4 if a.quick else a.n_sim
    jobs = [(k, 1000 * (i + 1) + (0 if k == "iid" else 7))
            for k in ("iid", "block") for i in range(n)]
    state = {"cal": cal, "codes": codes, "C": C, "R": R, "members": members,
             "keep_dd": keep_dd, "keep_ret": keep_ret, "mask": mask,
             "tech": tech, "axis": axis,
             "placebo": placebo_series(tc, tech, dd_c, axis),
             "merge_gap": a.merge_gap}
    sims = []
    t1 = time.time()
    with Pool(a.workers, initializer=_init, initargs=(state,)) as pool:
        for k, r in enumerate(pool.imap_unordered(one_sim, jobs), 1):
            sims.append(r)
            if k % max(1, len(jobs) // 20) == 0 or k == len(jobs):
                print(f"    {k}/{len(jobs)}  {time.time() - t1:.0f}s", flush=True)

    summ = {}
    for kind in ("iid", "block"):
        S = [s for s in sims if s["kind"] == kind]
        summ[kind] = {}
        for m in MODES:
            au = np.array([s[m]["auc"] for s in S])
            pv = np.array([s[m]["p"] for s in S])
            summ[kind][m] = {
                "n_sim": len(S),
                "auc_mean": round(float(au.mean()), 4),
                "auc_sd": round(float(au.std(ddof=1)), 4) if len(S) > 1 else None,
                "auc_p2_5": round(float(np.percentile(au, 2.5)), 4),
                "auc_p97_5": round(float(np.percentile(au, 97.5)), 4),
                "share_auc_ge_real": round(float(np.mean(au >= real_s[m]["all"]["auc"])), 4),
                "reject_rate_5pct": round(float(np.mean(pv <= 0.05)), 4),
                "n_events_mean": round(float(np.mean([s[m]["n_events"] for s in S])), 1),
                "n_event_weeks_mean": round(float(np.mean([s[m]["n_event_weeks"] for s in S])), 1),
                "placebo": {nm: {
                    "auc_mean": round(float(np.mean([s[m]["placebo"][nm]["auc"] for s in S])), 4),
                    "auc_sd": round(float(np.std([s[m]["placebo"][nm]["auc"] for s in S], ddof=1)), 4) if len(S) > 1 else None,
                    "reject_rate_5pct": round(float(np.mean([s[m]["placebo"][nm]["p"] <= 0.05 for s in S])), 4)}
                    for nm in S[0][m]["placebo"]}}
    print("\n  ═══ 汇总：零假设世界里 dd 的 AUC（真实数据为对照）═══")
    for m in MODES:
        print(f"  {m:<6} 真实 {real_s[m]['all']['auc']:.4f}"
              + "".join(f"  | {k} 均值 {summ[k][m]['auc_mean']:.4f}"
                        f" [{summ[k][m]['auc_p2_5']:.4f}, {summ[k][m]['auc_p97_5']:.4f}]"
                        f" 拒绝率 {summ[k][m]['reject_rate_5pct']:.0%}"
                        for k in ("iid", "block")))
    print("\n  ═══ 移位检验的实际水平：真实预测量 × 模拟标签（真 AUC = 0.5，名义 5%）═══")
    for m in MODES:
        for nm in summ["iid"][m]["placebo"]:
            print(f"  {m:<6} {nm:<8}" + "".join(
                f"  | {k} AUC 均值 {summ[k][m]['placebo'][nm]['auc_mean']:.4f}"
                f" sd {summ[k][m]['placebo'][nm]['auc_sd']}"
                f" 拒绝率 {summ[k][m]['placebo'][nm]['reject_rate_5pct']:.0%}"
                for k in ("iid", "block")))

    out_path.write_text(json.dumps({
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "purpose": "FINR R2 reviewer 3 comment 1: dd's AUC under each event "
                   "definition in worlds without return predictability",
        "design": {"window": [W0, W1], "h": H, "dd_lookback": LB,
                   "min_members": MINM, "ret_thr": ips.RET_THR,
                   "tier_severe": ips.TIER_SEVERE, "jump_w": 24, "jump_eta": 0.01,
                   "null_iid": "trading dates resampled jointly across stocks, iid",
                   "null_block": "stationary bootstrap of dates, mean block 20",
                   "stock_calendar": "each stock keeps its own trading days; a "
                                     "missing return on the drawn date is replaced "
                                     "by an independent draw from its own returns",
                   "n_sim_each": n, "quick": a.quick, "merge_gap_weeks": a.merge_gap},
        "selfcheck_frozen": "passed" if default_gap else "not applicable (merge gap differs from frozen)",
        "real_cached": real_c, "real_rebuilt": real_s, "rebuilt_vs_cache": rebuilt,
        "event_overlap": overlap, "summary": summ, "sims": sims,
    }, ensure_ascii=False, indent=1))
    print(f"\n  → {out_path.name}  总用时 {time.time() - t0:.0f}s")


if __name__ == "__main__":
    main()
