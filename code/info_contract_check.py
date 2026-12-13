#!/usr/bin/env python3
"""
info_contract_check.py — 审稿人 3 第 4 条：历史信息契约与冻结、回溯构造的输入

审稿人指出：§6.1 要求历史值不随分析日前进而改变、不按当前名册重建历史，
但成员快照定在 2026-08-26，cap 随新财报追溯修订。冻结与校验和只证明
「这份数据可复现」，不证明「每个输入在每个历史预测日都已可得」。

本脚本量化三件事，结果决定论文怎么改口径：

  A 追溯修订   冻结副本 frozen/t_causal_paper.json（2026-08-28）vs 当前 t_causal.json，
               窗内逐 (行业, 日) 比较 m（行业 PE 中位）、cap、d = m/cap − 1。
               修订来源：新财报带来的上年同期重述、TTM 重算、成分股估值补全。
  B 迟报       逐股逐季比较财报 NOTICE_DATE 与该季 cap 的生效日 D(Q)（法定截止次日）。
               D(Q) 当天就用到的 base(Q) 若含迟报公司，即用了当日尚未公开的信息。
               再按「只用 NOTICE_DATE ≤ D(Q) 的公司」重算 base 与 R，给出 cap 偏差。
               UPDATE_DATE > NOTICE_DATE 的比例一并给出：存储值是最新版次，原始值不可恢复。
  C 名册       当前定价矩阵的个股中，窗口内有估值的、窗口开始后才有估值的（新上市）；
               窗口内停止出值的（退市或长期停牌）。退市股是否在宇宙内，决定有无幸存者偏差。

产出 stock_cache/info_contract_check.json（研究结果，不改生产）。
"""
import bisect
import json
import os
import statistics
import sys
from collections import defaultdict
from pathlib import Path

SC = Path(__file__).resolve().parent
os.chdir(SC.parent)
sys.path.insert(0, str(SC.parent)); sys.path.insert(0, str(SC))

from valuation_math import extract_quarterly_profits, STMT_DIR      # noqa: E402
from base_builder import _R_PE, _sqq_at, _pct, regime_date, MIN_STOCKS  # noqa: E402

OUT = SC / "info_contract_check.json"
W0, W1 = "2024-01-01", "2026-08-26"
QUARTERS = ["2023Q3", "2023Q4", "2024Q1", "2024Q2", "2024Q3", "2024Q4",
            "2025Q1", "2025Q2", "2025Q3", "2025Q4", "2026Q1"]
NAME = {1: "一季报", 2: "中报", 3: "三季报", 4: "年报"}


def rel(a, b):
    return abs(a / b - 1) if b else None


def part_a():
    fz = json.loads((SC / "frozen" / "t_causal_paper.json").read_text())["industries"]
    lv = json.loads((SC / "t_causal.json").read_text())["industries"]
    st = {"m": [], "cap": [], "d_pp": []}
    n = flips = only_f = only_l = 0
    byq_cap = defaultdict(list)
    for ind, v in fz.items():
        L = (lv.get(ind) or {}).get("dates") or {}
        for d, a in (v.get("dates") or {}).items():
            if not (W0 <= d <= W1) or a.get("cap") is None or a.get("m") is None:
                continue
            b = L.get(d)
            if not b or b.get("cap") is None or b.get("m") is None:
                only_f += 1
                continue
            n += 1
            st["m"].append(rel(b["m"], a["m"]))
            st["cap"].append(rel(b["cap"], a["cap"]))
            da, db = a["m"] / a["cap"] - 1, b["m"] / b["cap"] - 1
            st["d_pp"].append(abs(db - da) * 100)
            flips += (da > 0) != (db > 0)
            byq_cap[d[:7]].append(rel(b["cap"], a["cap"]))
    for ind, v in lv.items():
        F = (fz.get(ind) or {}).get("dates") or {}
        for d, b in (v.get("dates") or {}).items():
            if W0 <= d <= W1 and b.get("cap") is not None and (d not in F or F[d].get("cap") is None):
                only_l += 1

    def summ(x, tol):
        x = sorted(x)
        return {"n": len(x), "share_unchanged": round(sum(v <= tol for v in x) / len(x), 4),
                "median": round(statistics.median(x), 5),
                "p95": round(x[int(.95 * len(x))], 5), "max": round(x[-1], 5)}
    out = {"n_cells": n, "only_frozen": only_f, "only_live": only_l,
           "m_rel": summ(st["m"], 1e-6), "cap_rel": summ(st["cap"], 1e-6),
           "d_pp": summ(st["d_pp"], 1e-4), "sign_flips": flips,
           "sign_flip_share": round(flips / n, 5)}
    print("A 追溯修订（冻结 08-28 vs 当前）:", json.dumps(out, ensure_ascii=False))
    return out


def notice_map(code):
    """{'2025Q2': ('2025-08-30', '2026-08-29')} —— 披露日与最后更新日。"""
    p = STMT_DIR / f"{code}_profit.json"
    if not p.exists():
        return {}
    try:
        rows = json.loads(p.read_text())
    except Exception:
        return {}
    out = {}
    for r in rows:
        nm = r.get("REPORT_DATE_NAME", "")
        for qn, s in NAME.items():
            if nm.endswith(s):
                nd, ud = r.get("NOTICE_DATE"), r.get("UPDATE_DATE")
                out[f"{nm[:4]}Q{qn}"] = ((nd if isinstance(nd, str) else "")[:10],
                                         (ud if isinstance(ud, str) else "")[:10])
    return out


def part_b_c():
    val = json.loads((SC / "stock_valuation_causal.json").read_text())
    dates, stocks = val["dates"], val["stocks"]
    matrix = json.loads((SC / "m_pricing_matrix.json").read_text())["stocks"]
    ind_of = {s["code"]: s["industry"] for s in matrix if s.get("industry")}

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

    late = defaultdict(lambda: [0, 0])          # Q -> [迟报数, 有披露日的总数]
    upd = [0, 0]                                 # [更新晚于披露, 总]
    full = defaultdict(lambda: defaultdict(list))   # ind -> Q -> [(v/r, sqq, late)]
    for code, ind in ind_of.items():
        if code not in stocks:
            continue
        nm = notice_map(code)
        qp = extract_quarterly_profits(code, limit=40)
        if len(qp) < 5:
            continue
        labs = {f"{q['year']}Q{q['qn']}" for q in qp}
        for lab in QUARTERS:
            if lab not in labs:
                continue
            y, qn = int(lab[:4]), int(lab[-1])
            D = regime_date(y, qn)
            nd, ud = nm.get(lab, ("", ""))
            if nd:
                late[lab][1] += 1
                late[lab][0] += nd > D
                upd[1] += 1
                upd[0] += bool(ud) and ud > nd
            s = _sqq_at(qp, lab)
            if s is None:
                continue
            r = _R_PE(s)
            v = value_at(code, D)
            if r <= 0 or not v or v <= 0:
                continue
            full[ind][lab].append((v / r, s, bool(nd) and nd > D))

    # as-of 重算：剔除 D(Q) 之后才披露的公司
    devs = defaultdict(list)
    n_cells = n_aff = 0
    for ind, byq in full.items():
        for lab, rows in byq.items():
            if len(rows) < MIN_STOCKS:
                continue
            asof = [x for x in rows if not x[2]]
            if len(asof) < MIN_STOCKS:
                continue
            n_cells += 1
            if len(asof) == len(rows):
                devs[lab].append(0.0)
                continue
            n_aff += 1
            cap_f = _pct(sorted(x[0] for x in rows), .5) * _R_PE(_pct(sorted(x[1] for x in rows), .75))
            cap_a = _pct(sorted(x[0] for x in asof), .5) * _R_PE(_pct(sorted(x[1] for x in asof), .75))
            devs[lab].append(abs(cap_a / cap_f - 1))
    alld = sorted(x for v in devs.values() for x in v)
    b = {"late_by_quarter": {q: {"late": a, "n": n, "share": round(a / n, 4)}
                             for q, (a, n) in sorted(late.items())},
         "late_share_all": round(sum(a for a, _ in late.values()) / sum(n for _, n in late.values()), 4),
         "updated_after_notice_share": round(upd[0] / upd[1], 4),
         "asof_cells": n_cells, "asof_cells_affected": n_aff,
         "asof_cap_dev": {"median": round(statistics.median(alld), 5),
                          "p95": round(alld[int(.95 * len(alld))], 5),
                          "max": round(alld[-1], 5),
                          "share_within_1pct": round(sum(x <= .01 for x in alld) / len(alld), 4)},
         "asof_by_quarter": {q: {"median": round(statistics.median(v), 5), "max": round(max(v), 5)}
                             for q, v in sorted(devs.items())}}
    print("B 迟报与 as-of 重算:", json.dumps(b, ensure_ascii=False))

    # C 名册
    i0 = bisect.bisect_left(dates, W0)
    i1 = bisect.bisect_right(dates, W1) - 1
    first_late = ended = present = 0
    for code in ind_of:
        e = stocks.get(code)
        if not e:
            continue
        nz = [k for k, x in enumerate(e["pe"]) if x is not None]
        ps = [k for k, x in enumerate(e["ps"]) if x is not None]
        idx = sorted(set(nz) | set(ps))
        if not idx:
            continue
        a, z = idx[0] + e["i0"], idx[-1] + e["i0"]
        if z < i0 or a > i1:
            continue
        present += 1
        first_late += a > i0 + 5
        ended += z < i1 - 20
    c = {"matrix_codes": len(ind_of), "with_values_in_window": present,
         "first_value_after_window_start": first_late,
         "last_value_before_window_end": ended}
    print("C 名册:", json.dumps(c, ensure_ascii=False))
    return b, c


def part_d(c):
    """退市股：交易所终止上市名单（akshare stock_info_sh_delist / sz_delist，
    2026-12-12 快照存 delist_snapshot_20261212.json）里窗口内退市的，是否在宇宙内。"""
    d = json.loads((SC / "delist_snapshot_20261212.json").read_text())
    rows = ([(r["公司代码"], r["暂停上市日期"]) for r in d.get("sh", [])] +
            [(r["证券代码"], r["终止上市日期"]) for r in d.get("sz", [])])
    win = [(code, t) for code, t in rows if W0 <= t <= W1]
    m = {s["code"] for s in json.loads((SC / "m_pricing_matrix.json").read_text())["stocks"]}
    by = defaultdict(int)
    for _, t in win:
        by[t[:4]] += 1
    out = {"delisted_in_window": len(win), "in_universe": sum(code in m for code, _ in win),
           "by_year": dict(sorted(by.items())),
           "share_of_window_universe": round(len(win) / (c["with_values_in_window"] + len(win)), 4)}
    print("D 退市:", json.dumps(out, ensure_ascii=False))
    return out


def main():
    a = part_a()
    b, c = part_b_c()
    c["delist"] = part_d(c)
    OUT.write_text(json.dumps({"window": [W0, W1], "A_revision": a, "B_late": b,
                               "C_roster": c}, ensure_ascii=False, indent=1))
    print(f"→ {OUT.name}")


if __name__ == "__main__":
    main()
