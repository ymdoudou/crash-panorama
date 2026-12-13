#!/usr/bin/env python3
"""
base_builder.py — 研究链路的逐季度 base（T_v5 地基）

━━ 为什么存在 ━━
T / MKR / BI / short_tool 这"四件套"共享同一个估值地基。地基的核心是行业 cap：

    cap(ind, Q) = base_ref(ind, Q) × R(sqq_P75(ind, Q))

`R(Q)` 早已逐季度（historical_cap_builder），但 `base` 一直是**单期冻结值** ——
`views/cap_derivation_data.json` 生成于 2026-08-19，2020 年的 cap 用的是 2026 年
横截面推出的 base。而且 PS 侧的 base 从未进入 T/MKR 链路：`historical_cap_builder`
只读 `cap_deriv["pe"]`，`ps` 段那 110 个行业的 base 只喂给了生产系统的前瞻定价。

本脚本把两件事一起补上：base 逐季度、PE 与 PS 同时产出。

━━ 与生产链路的分工 ━━
生产系统（m_pricing_matrix）的 cap 是人工分析后标定的常量表 + 7 档阶梯 + override，
目的是与行业估值实务对齐 —— 那是有意的人工判断，本脚本不触碰、不覆盖。

本脚本只产出**研究口径**：连续值、不分层、不 override。两条链路共享方法论
（implied_base 的定义），但各自标定、各自落盘。

━━ 口径 ━━
    implied_base_i(Q) = V_i(D(Q)) / R( sqq_i(Q) )       个股「零增长等价估值」
    base_ref(ind, Q)  = P50{ implied_base_i }           研究口径（T_v5）
    base_p25(ind, Q)  = P25{ implied_base_i }           生产口径同义值，仅供对照

  PE 侧: V = PE_TTM,  R = R_PE(4季视野),  sqq 基于扣非利润单季序列
  PS 侧: V = PS_TTM,  R = R_PS(6季视野),  sqq 基于毛利润单季序列（缺则营收）

  D(Q) = 该季度的 regime 生效日（法定披露截止日次日）：
         Q1→05-01  Q2→09-01  Q3→11-01  Q4→次年05-01
  取 D(Q) 当日（或其后首个交易日）的 V —— 保证 base(Q) 在 D(Q) 当天即可知，无前视。

━━ 为什么研究口径是 P50 而非 P25 ━━
base 取 P25 时 cap 落在行业 PE 中位数的 0.68 倍处，d 恒正、H ≡ 0.92，广度统计量
落不到有判别力的区间 —— T_v4 正是靠 R_floor 把它抬回来的，代价是引入闭环并抹平
cap 的行业间差异。取 P50 使 cap 与行业 PE 中位数同量级，R_floor 得以整个删除。
详见 views/t_structural_design.html 第 8 节。

输出: stock_cache/base_ref_history.json
用法:
    python3 stock_cache/base_builder.py
    python3 stock_cache/base_builder.py --min-stocks 5
"""

import argparse
import bisect
import json
import os
import statistics
import sys
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
PARENT_DIR = SCRIPT_DIR.parent
os.chdir(PARENT_DIR)
sys.path.insert(0, str(PARENT_DIR))
sys.path.insert(0, str(SCRIPT_DIR))

from valuation_math import (                                    # noqa: E402
    calc_smooth_qq,
    extract_quarterly_gross_profits,
    extract_quarterly_profits,
    extract_quarterly_revenue,
)

BJT = ZoneInfo("Asia/Shanghai")
STOCK_VAL_PATH = SCRIPT_DIR / "stock_valuation_causal.json"
MATRIX_PATH = SCRIPT_DIR / "m_pricing_matrix.json"
OUT_PATH = SCRIPT_DIR / "base_ref_history.json"

STMT_PERIODS = 40       # 读取的报告期上限（约 10 年）
MAX_QUARTERS = 32       # 产出的季度数上限（约 8 年）
MIN_STOCKS = 3          # 行业内至少几只有效样本才出 base
PS_HORIZON = 6          # R_PS 的前瞻季度数

# regime 生效日 = 法定披露截止日次日。(年偏移, 月日后缀)
REGIME_EFFECTIVE = {1: (0, "-05-01"), 2: (0, "-09-01"),
                    3: (0, "-11-01"), 4: (1, "-05-01")}

SUB_PARENTS = ("半导体", "光通信", "光学光电子")


def _R_PE(sqq_pct):
    """4 季度增长累积系数。零增长公司值 base，增速 g 的同行公司值 base×R(g)。"""
    g = sqq_pct / 100.0
    return (1 + (1 + g) + (1 + g) ** 2 + (1 + g) ** 3) / 4


def _R_PS(sqq_pct):
    """6 季度增长累积系数 —— PS 的前瞻视野比 PE 长。"""
    g = sqq_pct / 100.0
    return sum((1 + g) ** k for k in range(PS_HORIZON)) / PS_HORIZON


def regime_date(year, qn):
    off, suf = REGIME_EFFECTIVE[qn]
    return f"{year + off}{suf}"


def _pct(sorted_vals, p):
    n = len(sorted_vals)
    return sorted_vals[min(int(n * p), n - 1)]


# 敏感性扫描的分位网格。含生产取值（base 0.50、sqq 0.75）以便自证：
# 网格里的 base_q50 必须与 base 逐项相等，R_q75 必须与 R 逐项相等。
SCAN_BASE_Q = (0.25, 0.35, 0.40, 0.50, 0.60, 0.65, 0.75)
SCAN_SQQ_Q = (0.50, 0.60, 0.65, 0.75, 0.85, 0.90)


def _sqq_at(quarters, label):
    """该季度及更早的报告期算出的平滑季环比。只用 ≤Q 的信息。"""
    idx = next((i for i, q in enumerate(quarters)
                if f"{q['year']}Q{q['qn']}" == label), None)
    if idx is None or len(quarters) - idx < 5:
        return None
    return calc_smooth_qq(quarters[idx:]).get("smooth_qq_pct")


def build(min_stocks=MIN_STOCKS):
    t0 = datetime.now()
    print("═══ 逐季度 base 构建器（研究口径）═══")

    if not STOCK_VAL_PATH.exists():
        sys.exit(f"缺 {STOCK_VAL_PATH.name} —— 先跑 python3 stock_cache/t_causal_builder.py")
    val = json.loads(STOCK_VAL_PATH.read_text())
    dates, stocks = val["dates"], val["stocks"]
    print(f"  逐股估值: {len(stocks)} 只 × {len(dates)} 天 "
          f"({dates[0]} ~ {dates[-1]})")

    matrix = json.loads(MATRIX_PATH.read_text())["stocks"]
    ind_of = {s["code"]: s["industry"] for s in matrix if s.get("industry")}
    sub_of = {s["code"]: s["sub_industry"] for s in matrix
              if s.get("industry") in SUB_PARENTS and s.get("sub_industry")}
    print(f"  行业映射: {len(ind_of)} 只，其中子行业标注 {len(sub_of)} 只")

    def value_at(code, d, key):
        """该股在 ≥d 的首个有值交易日的 pe / ps。"""
        e = stocks.get(code)
        if not e:
            return None
        arr = e[key]
        k = bisect.bisect_left(dates, d) - e["i0"]
        for step in range(10):          # 容忍长假：向后找最多 10 个交易日
            kk = k + step
            if kk >= len(arr):
                break
            if kk >= 0 and arr[kk] is not None:
                return arr[kk]
        return None

    # ind -> Q -> [implied_base]
    acc = {"pe": defaultdict(lambda: defaultdict(list)),
           "ps": defaultdict(lambda: defaultdict(list))}
    sub_acc = {"pe": defaultdict(lambda: defaultdict(list)),
               "ps": defaultdict(lambda: defaultdict(list))}
    # ind -> Q -> [sqq]  —— cap 的另一半因子 R(sqq_P75)。
    # PE 侧 historical_cap_pe.json 已有权威的 R(Q)，本文件产出仅供交叉核对；
    # PS 侧此前完全没有 R 序列，由这里首次给出。
    sqq_acc = {"pe": defaultdict(lambda: defaultdict(list)),
               "ps": defaultdict(lambda: defaultdict(list))}
    sub_sqq = {"pe": defaultdict(lambda: defaultdict(list)),
               "ps": defaultdict(lambda: defaultdict(list))}
    n_used = n_skip = 0

    codes = list(ind_of)
    for i, code in enumerate(codes):
        if i and i % 1000 == 0:
            print(f"    {i}/{len(codes)} …", flush=True)
        if code not in stocks:
            n_skip += 1
            continue
        qp = extract_quarterly_profits(code, limit=STMT_PERIODS)
        if len(qp) < 5:
            n_skip += 1
            continue
        qg = extract_quarterly_gross_profits(code, limit=STMT_PERIODS)
        qr = extract_quarterly_revenue(code, limit=STMT_PERIODS)
        gp_src = qg if len(qg) >= 5 else qr

        ind, sub = ind_of[code], sub_of.get(code)
        used = False
        for si in range(min(len(qp) - 4, MAX_QUARTERS)):
            q = qp[si]
            label = f"{q['year']}Q{q['qn']}"
            d = regime_date(q["year"], q["qn"])
            if d > dates[-1]:
                continue

            for kind, quarters, rfn, vkey in (
                    ("pe", qp, _R_PE, "pe"),
                    ("ps", gp_src, _R_PS, "ps")):
                if not quarters:
                    continue
                s = _sqq_at(quarters, label)
                if s is None:
                    continue
                sqq_acc[kind][ind][label].append(s)
                if sub:
                    sub_sqq[kind][sub][label].append(s)
                r = rfn(s)
                if r <= 0:
                    continue
                v = value_at(code, d, vkey)
                if not v or v <= 0:
                    continue
                acc[kind][ind][label].append(v / r)
                if sub:
                    sub_acc[kind][sub][label].append(v / r)
                used = True
        if used:
            n_used += 1

    print(f"  参与演算 {n_used} 只，跳过 {n_skip} 只")

    def collapse(a):
        out = {}
        for name, byq in a.items():
            series = {}
            for lab, vals in byq.items():
                if len(vals) < min_stocks:
                    continue
                v = sorted(vals)
                e = {"n": len(v),
                     "base": round(_pct(v, 0.50), 3),      # 研究口径
                     "base_p25": round(_pct(v, 0.25), 3)}  # 对照
                # 敏感性网格（2026-11-19 加，只增不改）。
                # FINR 审稿人 2 指「指标对参数选择高度敏感」，而 §6.3 当时
                # 只对比了 P50 与 P25 一个备选并承认「这个选择决定 T 是否成立」——
                # 那是承认，不是依据。把全部备选分位一并落盘，
                # 让扫描脚本按 cap = base_q × R_q 重算，不必重跑整条链。
                for q in SCAN_BASE_Q:
                    e[f"base_q{int(q * 100):02d}"] = round(_pct(v, q), 3)
                series[lab] = e
            if series:
                out[name] = series
        return out

    def collapse_sqq(a, rfn):
        """行业内 sqq 的 P75 → R。与 historical_cap_builder 同法。"""
        out = {}
        for name, byq in a.items():
            series = {}
            for lab, vals in byq.items():
                if len(vals) < min_stocks:
                    continue
                v = sorted(vals)
                p75 = round(_pct(v, 0.75), 1)
                e = {"n": len(v), "sqq_p75": p75, "R": round(rfn(p75), 3)}
                for q in SCAN_SQQ_Q:            # 同上，增长视界侧的网格
                    pq = round(_pct(v, q), 1)
                    e[f"sqq_q{int(q * 100):02d}"] = pq
                    e[f"R_q{int(q * 100):02d}"] = round(rfn(pq), 3)
                series[lab] = e
            if series:
                out[name] = series
        return out

    ind_pe, ind_ps = collapse(acc["pe"]), collapse(acc["ps"])
    sub_pe, sub_ps = collapse(sub_acc["pe"]), collapse(sub_acc["ps"])
    r_pe, r_ps = collapse_sqq(sqq_acc["pe"], _R_PE), collapse_sqq(sqq_acc["ps"], _R_PS)
    rsub_pe = collapse_sqq(sub_sqq["pe"], _R_PE)
    rsub_ps = collapse_sqq(sub_sqq["ps"], _R_PS)

    # 与 historical_cap_pe.json 的权威 R(Q) 交叉核对（PE 侧）
    hc_path = SCRIPT_DIR / "historical_cap_pe.json"
    if hc_path.exists():
        hc = json.loads(hc_path.read_text())
        devs = []
        for name, e in hc.get("industries", {}).items():
            mine = r_pe.get(name, {})
            for h in e.get("history", []):
                m = mine.get(h["quarter"])
                if m and h.get("R"):
                    devs.append(abs(m["R"] - h["R"]) / h["R"] * 100)
        if devs:
            devs.sort()
            n = len(devs)
            print(f"  R(Q) 交叉核对 vs historical_cap_pe.json ({n} 个行业·季度): "
                  f"中位偏差 {devs[n // 2]:.1f}%  P90 {devs[int(n * .9)]:.1f}%")

    quarters = sorted({q for grp in (ind_pe, ind_ps) for s in grp.values() for q in s})
    regimes = {}
    for q in quarters:
        y, qn = int(q[:4]), int(q[-1])
        regimes[q] = regime_date(y, qn)

    payload = {
        "generated_at": datetime.now(BJT).strftime("%Y-%m-%d %H:%M"),
        "contract": "causal: base(ind,Q) 只依赖 ≤D(Q) 的信息。"
                    "implied_base = V(D(Q)) / R(sqq(Q))；报告期按 NOTICE_DATE ≤ D(Q) 取；"
                    "V 来自 stock_valuation_causal.json（未复权价 × 还原股本）",
        "scope": "研究口径（T/MKR/BI/short_tool）。连续值，不分层、不 override。"
                 "生产系统 m_pricing_matrix 的 cap 是人工标定常量表，与本文件无关。",
        "params": {"min_stocks": min_stocks, "stmt_periods": STMT_PERIODS,
                   "max_quarters": MAX_QUARTERS, "ps_horizon": PS_HORIZON,
                   "pe_horizon": 4},
        "fields": {"base": "P50(implied_base) —— T_v5 使用",
                   "base_p25": "P25(implied_base) —— 生产口径同义值，仅供对照",
                   "n": "该行业该季度的有效样本数",
                   "R_pe": "R(sqq_P75) —— 仅供与 historical_cap_pe.json 交叉核对，"
                           "PE 的权威 R 仍以该文件为准",
                   "R_ps": "R_PS(sqq_gp_P75) —— PS 侧首次给出，无既有来源"},
        "quarters": quarters,
        "regime_dates": regimes,
        "industries_pe": ind_pe,
        "industries_ps": ind_ps,
        "sub_industries_pe": sub_pe,
        "sub_industries_ps": sub_ps,
        "R_pe": r_pe,
        "R_ps": r_ps,
        "R_sub_pe": rsub_pe,
        "R_sub_ps": rsub_ps,
    }
    OUT_PATH.write_text(json.dumps(payload, ensure_ascii=False))

    print(f"\n  输出: {OUT_PATH.name} ({OUT_PATH.stat().st_size / 1024:.0f} KB)")
    print(f"  季度: {len(quarters)} 期 ({quarters[0]} ~ {quarters[-1]})")
    print(f"  行业: PE {len(ind_pe)} / PS {len(ind_ps)}   "
          f"子行业: PE {len(sub_pe)} / PS {len(sub_ps)}")

    for tag, grp in (("PE", ind_pe), ("PS", ind_ps)):
        ratios, covs = [], []
        for name, s in grp.items():
            covs.append(len(s))
            for v in s.values():
                if v["base_p25"] > 0:
                    ratios.append(v["base"] / v["base_p25"])
        if ratios:
            ratios.sort()
            n = len(ratios)
            print(f"  {tag}: 行业季度覆盖中位 {sorted(covs)[len(covs) // 2]} 期   "
                  f"base/base_p25 中位 {ratios[n // 2]:.2f} "
                  f"[P10 {ratios[n // 10]:.2f}, P90 {ratios[int(n * .9)]:.2f}]")

    latest = quarters[-1]
    print(f"\n  最新季 {latest} 抽样:")
    print(f"    {'行业':<12}{'PE n':>6}{'base':>9}{'p25':>9}{'PS n':>6}{'base':>9}")
    for name in ("半导体", "银行", "医疗服务", "食品饮料", "光伏设备"):
        a = ind_pe.get(name, {}).get(latest)
        b = ind_ps.get(name, {}).get(latest)
        print(f"    {name:<12}"
              f"{a['n'] if a else 0:>6}{a['base'] if a else 0:>9}{a['base_p25'] if a else 0:>9}"
              f"{b['n'] if b else 0:>6}{b['base'] if b else 0:>9}")

    print(f"  用时 {(datetime.now() - t0).total_seconds():.1f}s")
    return payload


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--min-stocks", type=int, default=MIN_STOCKS,
                    help="行业内最少有效样本数（默认 3）")
    args = ap.parse_args()
    build(args.min_stocks)
