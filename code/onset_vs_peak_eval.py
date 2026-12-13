#!/usr/bin/env python3
"""
onset_vs_peak_eval.py — 审稿人 3 第 6 条：预报目标与验证形式分开报告

━━ 问题 ━━
§5.3 / §7.1 / §7.4 的 AUC 评估的是「未来 H 个交易日内有 SEVERE 事件**开始**」，
事件当中的日子剔除；而 §8.1 / §8.4 的标定、召回与提前量却按「**最深日**前 H 日
（含最深日）内出现报警」判。两者是不同任务：事件 12 起点 2026-05-25、最深日
07-17，最深日前 10 日内的报警可以远在下跌开始之后。§8.3 还把事件 7 标为检出，
但其区间内 0 个报警日 —— 判据窗口伸到了起点之前，正文却写「区间内首个告警」。

━━ 本脚本 ━━
在冻结序列上（frozen/gate_paper.json、frozen/ew_paper.json、
frozen/episodes_paper.json），对 Layer1（risk）与 Layer0（ew_base）分三个目标重算：

  onset   起点预报   报警落在 [起点−H, 起点−1]，提前量 = 起点 − 首个报警（交易日）
  ident   最深日前识别  报警落在 [起点, 最深日]，给出首个报警距起点、距最深日
  legacy  原口径     报警落在 [最深日−H, 最深日]（复现 calibration.json）

每个目标各做一遍 LOEO（与 recalibrate_frozen.loeo 同一规则：训练事件上
先最大召回、再最小报警日数；网格、严格大于不变），并逐事件列出三种判据的结果，
标明原口径的首个报警是否早于起点。

自检：legacy 目标须逐折复现 frozen/calibration.json；onset 目标的日级 AUC
须复现 ew_paper.measured_auc_h10 的 ew_base 与 risk_layer1。

产出 stock_cache/onset_vs_peak_eval.json（研究结果，不改生产）。
"""
import json
import statistics
import sys
from pathlib import Path

SC = Path(__file__).resolve().parent
FR = SC / "frozen"
OUT = SC / "onset_vs_peak_eval.json"
H = 10
GRID = {"layer1": [round(0.40 + 0.01 * i, 2) for i in range(51)],
        "layer0": [round(0.40 + 0.01 * i, 2) for i in range(56)]}


def load():
    gate = json.loads((FR / "gate_paper.json").read_text())["daily"]
    ew = json.loads((FR / "ew_paper.json").read_text())
    eps = json.loads((FR / "episodes_paper.json").read_text())["episodes"]
    cal = json.loads((FR / "calibration.json").read_text())
    axis = [r["date"] for r in gate]
    G = {r["date"]: r for r in gate}
    E = {r["date"]: r for r in ew["daily"]}
    S = {"layer1": {d: G[d].get("risk") for d in axis},
         "layer0": {d: (E.get(d) or {}).get("ew_base") for d in axis}}
    return axis, G, E, ew, eps, cal, S


def first_idx(axis, d):
    """日历日 d 对应的首个交易日下标（d 本身或其后）。"""
    for i, x in enumerate(axis):
        if x >= d:
            return i
    return None


def windows(axis, e, target):
    """返回 (窗口下标列表, 参照下标)；窗口不可完整观测时返回 (None, ref)。"""
    s = first_idx(axis, e["start"])
    pk = axis.index(e["pk"]) if e["pk"] in axis else first_idx(axis, e["pk"])
    if target == "onset":
        if s is None or s - H < 0:
            return None, s
        return list(range(s - H, s)), s
    if target == "ident":
        return list(range(s, pk + 1)), pk
    if target == "legacy":
        return list(range(max(0, pk - H), pk + 1)), pk
    raise ValueError(target)


def ev(axis, S, thr, eps_sub, target):
    on = [S[d] is not None and S[d] > thr for d in axis]
    rec = 0
    for e in eps_sub:
        w, _ = windows(axis, e, target)
        if w and any(on[i] for i in w):
            rec += 1
    return rec, sum(on)


def loeo(axis, S, eps, grid, target):
    pool = [e for e in eps if e["tier"] == "SEVERE"]
    reach = [e for e in pool if windows(axis, e, target)[0]]
    folds, picks = [], []
    for e in reach:
        train = [x for x in reach if x["id"] != e["id"]]
        best = None
        for thr in grid:
            r, n = ev(axis, S, thr, train, target)
            if best is None or (-r, n) < best[0]:
                best = ((-r, n), thr, r, n)
        _, thr, r, n = best
        picks.append(thr)
        w, ref = windows(axis, e, target)
        fired = [i for i in w if S[axis[i]] is not None and S[axis[i]] > thr]
        folds.append({"ep": e["id"], "thr": thr, "train_rec": r, "train_n": len(train),
                      "train_rate": round(n / len(axis) * 100, 1),
                      "hit": bool(fired),
                      "lead": (ref - fired[0]) if fired else None})
    med = statistics.median(picks)
    return {"target": target, "n_reach": len(reach),
            "excluded": [e["id"] for e in pool if e not in reach],
            "loeo_med": round(med, 4), "loeo_range": [min(picks), max(picks)],
            "sigma": round(statistics.pstdev(picks), 4),
            "heldout_hits": sum(f["hit"] for f in folds),
            "folds": folds}


def full_sample(axis, S, eps, thr, target):
    """给定阈值在全集上的召回与提前量（与 calibration.json 的 recall/leads 同口径）。"""
    pool = [e for e in eps if e["tier"] == "SEVERE"]
    reach = [e for e in pool if windows(axis, e, target)[0]]
    leads, hits = [], []
    for e in reach:
        w, ref = windows(axis, e, target)
        f = [i for i in w if S[axis[i]] is not None and S[axis[i]] > thr]
        if f:
            hits.append(e["id"]); leads.append(ref - f[0])
    return {"recall": f"{len(hits)}/{len(reach)}", "hits": hits,
            "leads": sorted(leads), "lead_sum": sum(leads)}


def per_episode(axis, S, eps, thr):
    on = [S[d] is not None and S[d] > thr for d in axis]
    rows = []
    for e in sorted(eps, key=lambda x: x["id"]):
        s = first_idx(axis, e["start"])
        pk = axis.index(e["pk"])
        en = max(i for i, d in enumerate(axis) if d <= e["end"])
        r = {"id": e["id"], "tier": e["tier"], "start": e["start"], "pk": e["pk"],
             "end": e["end"], "onset_to_pk": pk - s,
             "n_span": en - s + 1, "n_alarm_span": sum(on[s:en + 1])}
        # onset
        if s - H < 0:
            r["onset"] = None
        else:
            f = [i for i in range(s - H, s) if on[i]]
            r["onset"] = {"hit": bool(f), "lead": (s - f[0]) if f else None,
                          "on_eve": bool(on[s - 1])}
        # ident
        f = [i for i in range(s, pk + 1) if on[i]]
        r["ident"] = {"hit": bool(f),
                      "after_onset": (f[0] - s) if f else None,
                      "before_pk": (pk - f[0]) if f else None}
        # legacy
        f = [i for i in range(max(0, pk - H), pk + 1) if on[i]]
        r["legacy"] = {"hit": bool(f), "lead": (pk - f[0]) if f else None,
                       "first_before_onset": bool(f) and f[0] < s,
                       "any_in_span": any(s <= i <= pk for i in f)}
        rows.append(r)
    return rows


def shift_null(axis, S, eps, thr, target):
    """穷举循环移位：把报警序列整体平移 k 日（k=1..n−1），事件日期不动。
    回答「这么高的报警率，随便摆也能在窗口里碰上几个」—— 召回的机会水平。"""
    n = len(axis)
    on = [S[d] is not None and S[d] > thr for d in axis]
    pool = [e for e in eps if e["tier"] == "SEVERE"]
    ws = [w for w in (windows(axis, e, target)[0] for e in pool) if w]
    obs = sum(any(on[i] for i in w) for w in ws)
    null = [sum(any(on[(i - k) % n] for i in w) for w in ws) for k in range(1, n)]
    return {"obs": obs, "n_eps": len(ws), "null_mean": round(sum(null) / len(null), 3),
            "p_ge": round((sum(x >= obs for x in null) + 1) / (len(null) + 1), 4),
            "n_shift": len(null)}


def loeo_shift_null(axis, S, eps, grid, target):
    """交叉验证的机会水平：把分数序列整体循环平移 k 日后**整套 LOEO 重跑**，
    统计留出命中数。阈值在每个移位世界里重新选，所以这个零分布已把
    「在同一批事件上挑阈值」的乐观偏差算进去 —— 全集召回的移位 p 没有。"""
    import numpy as np
    n = len(axis)
    v = np.array([np.nan if S[d] is None else S[d] for d in axis])
    pool = [e for e in eps if e["tier"] == "SEVERE"]
    ws = [np.array(w) for w in (windows(axis, e, target)[0] for e in pool) if w]
    g = np.array(grid)

    def heldout(vv):
        on = np.nan_to_num(vv, nan=-1)[None, :] > g[:, None]          # [grid, n]
        hit = np.stack([on[:, w].any(1) for w in ws], 1)               # [grid, eps]
        cnt = on.sum(1)
        tot = 0
        for j in range(len(ws)):
            r = hit.sum(1) - hit[:, j]
            key = np.lexsort((cnt, -r))[0]                             # 先召回大、再报警少，同值取小阈值
            tot += int(hit[key, j])
        return tot
    obs = heldout(v)
    null = [heldout(np.roll(v, k)) for k in range(1, n)]
    return {"obs": obs, "n_eps": len(ws), "null_mean": round(float(np.mean(null)), 3),
            "p_ge": round((sum(x >= obs for x in null) + 1) / (len(null) + 1), 4),
            "n_shift": len(null)}


def auc_shift(axis, v, sample_idx, lab):
    """日级 AUC 的穷举循环移位 p：分数序列整体平移，样本日与标签不动。"""
    import numpy as np
    from scipy.stats import rankdata
    v = np.asarray(v, float); si = np.asarray(sample_idx); y = np.asarray(lab, bool)
    n = len(v)

    def auc(x):
        ok = ~np.isnan(x); x, yy = x[ok], y[ok]
        r = rankdata(x); p = yy.sum(); q = len(yy) - p
        return (r[yy].sum() - p * (p + 1) / 2) / (p * q)
    obs = auc(v[si])
    null = np.array([auc(np.roll(v, k)[si]) for k in range(1, n)])
    return {"auc": round(float(obs), 4), "null_mean": round(float(null.mean()), 4),
            "null_p95": round(float(np.quantile(null, .95)), 4),
            "p": round(float(((null >= obs).sum() + 1) / (len(null) + 1)), 4),
            "n": int((~np.isnan(v[si])).sum()), "n_pos": int(y[~np.isnan(v[si])].sum()),
            "n_shift": len(null)}


def overlaps(axis, eps):
    """各目标窗口与其他事件区间的重叠（审稿人问重叠窗口如何处理）。"""
    out = []
    for e in [x for x in eps if x["tier"] == "SEVERE"]:
        for t in ("onset", "ident", "legacy"):
            w, _ = windows(axis, e, t)
            if not w:
                continue
            ds = {axis[i] for i in w}
            for o in eps:
                if o["id"] != e["id"] and any(o["start"] <= d <= o["end"] for d in ds):
                    out.append({"ep": e["id"], "target": t, "other": o["id"], "other_tier": o["tier"]})
    return out


def false_alarm(axis, S, eps, thr):
    inside = {d for d in axis for e in eps if e["start"] <= d <= e["end"]}
    out = [d for d in axis if d not in inside and S[d] is not None]
    return {"n_out": len(out),
            "rate_out": round(sum(S[d] > thr for d in out) / len(out) * 100, 1),
            "rate_all": round(sum(S[d] is not None and S[d] > thr for d in axis)
                              / len(axis) * 100, 1)}


def main():
    axis, G, E, ew, eps, cal, S = load()
    PC = cal["production_constants"]
    thr = {"layer1": PC["layer1"], "layer0": PC["layer0"]}
    ok = True

    # 生产标志与阈值规则一致？
    m1 = sum((G[d]["gate"] == "ALARM") != (G[d]["risk"] is not None and G[d]["risk"] > thr["layer1"])
             for d in axis)
    m0 = sum(bool((E.get(d) or {}).get("watch")) != (S["layer0"][d] is not None and S["layer0"][d] > thr["layer0"])
             for d in axis)
    print(f"自检 · gate=ALARM ⟺ risk>{thr['layer1']} 不一致 {m1} 天；"
          f"watch ⟺ ew_base>{thr['layer0']} 不一致 {m0} 天")

    out = {"H": H, "window": [axis[0], axis[-1]], "n_days": len(axis),
           "thresholds": thr, "layers": {}}
    for L in ("layer1", "layer0"):
        res = {t: loeo(axis, S[L], eps, GRID[L], t) for t in ("legacy", "onset", "ident")}
        # 自检：legacy 逐折复现 calibration.json
        ref = cal["calib"][L]
        mine = [(f["ep"], f["thr"], f["hit"], f["lead"]) for f in res["legacy"]["folds"]]
        theirs = [(f["ep"], f["thr"], f["hit"], f["lead"]) for f in ref["folds"]]
        same = mine == theirs and res["legacy"]["loeo_med"] == ref["loeo_med"] \
            and res["legacy"]["sigma"] == ref["sigma"]
        fs = full_sample(axis, S[L], eps, thr[L], "legacy")
        same = same and fs["leads"] == ref["leads"] and fs["recall"] == ref["recall"]
        ok &= same
        print(f"自检 · {L} legacy 复现 calibration.json：{'✓' if same else '✗'}")
        out["layers"][L] = {
            "loeo": res,
            "full": {t: full_sample(axis, S[L], eps, thr[L], t) for t in ("legacy", "onset", "ident")},
            "episodes": per_episode(axis, S[L], eps, thr[L]),
            "alarm": false_alarm(axis, S[L], eps, thr[L]),
            "null": {t: shift_null(axis, S[L], eps, thr[L], t) for t in ("legacy", "onset", "ident")},
        }
        out["layers"][L]["loeo_null"] = {t: loeo_shift_null(axis, S[L], eps, GRID[L], t)
                                         for t in ("legacy", "onset", "ident")}
        for t in ("legacy", "onset", "ident"):
            assert out["layers"][L]["loeo_null"][t]["obs"] == res[t]["heldout_hits"], (L, t)
        # 按起点目标重标的阈值下，全集表现与机会水平
        t_on = res["onset"]["loeo_med"]
        out["layers"][L]["at_onset_thr"] = {
            "thr": t_on, "full": full_sample(axis, S[L], eps, t_on, "onset"),
            "alarm": false_alarm(axis, S[L], eps, t_on),
            "null": shift_null(axis, S[L], eps, t_on, "onset")}

    # 自检：onset 目标的日级 AUC = measured_auc_h10
    sys.path.insert(0, str(SC))
    from tearing_builder import eval_inputs, _auc
    _, sample, lab = eval_inputs(ew["daily"], eps)
    for name, fn in (("ew_base", lambda r: r.get("ew_base")),
                     ("risk_layer1", lambda r: (G.get(r["date"]) or {}).get("risk"))):
        pr = [(fn(r), l) for (_, r), l in zip(sample, lab) if fn(r) is not None]
        a = round(_auc([v for v, _ in pr], [l for _, l in pr]), 4)
        m = ew["measured_auc_h10"][name]["auc"]
        ok &= a == m
        print(f"自检 · onset 日级 AUC {name} {a} vs 冻结 {m}：{'✓' if a == m else '✗'}")
        out.setdefault("auc_onset", {})[name] = {"auc": a, "n": len(pr),
                                                 "n_pos": sum(l for _, l in pr)}

    # 报告
    for L in ("layer1", "layer0"):
        o = out["layers"][L]
        print(f"\n══ {L} 阈值 {thr[L]} ══  报警率 全部 {o['alarm']['rate_all']}% / 事件外 {o['alarm']['rate_out']}%")
        for t in ("legacy", "onset", "ident"):
            lo, fu = o["loeo"][t], o["full"][t]
            print(f"  {t:<7} LOEO 中位 {lo['loeo_med']} 范围 {lo['loeo_range']} σ={lo['sigma']}  "
                  f"留出命中 {lo['heldout_hits']}/{lo['n_reach']}  不可评估 {lo['excluded']}  "
                  f"| 全集@生产 {fu['recall']} 提前 {fu['leads']}")
            print("          逐折:", [(f['ep'], f['thr'], '✓' if f['hit'] else '✗', f['lead']) for f in lo['folds']])
        print(f"  {'#':>3} {'tier':<9}{'起点':<11}{'最深':<11}{'距':>3}  区间报警  onset(提前)  ident(起点后/最深前)  legacy(提前,早于起点)")
        for r in o["episodes"]:
            on = r["onset"]
            ons = '—' if on is None else (f"✓{on['lead']}" if on['hit'] else '✗')
            idn = r["ident"]; ids = f"✓{idn['after_onset']}/{idn['before_pk']}" if idn["hit"] else '✗'
            lg = r["legacy"]; lgs = (f"✓{lg['lead']}{' 早于起点' if lg['first_before_onset'] else ''}"
                                     if lg["hit"] else '✗')
            print(f"  {r['id']:>3} {r['tier']:<9}{r['start']:<11}{r['pk']:<11}{r['onset_to_pk']:>3}  "
                  f"{r['n_alarm_span']:>3}/{r['n_span']:<4}  {ons:<10}  {ids:<18}  {lgs}")

    # 日级 AUC 的移位 p（§7 判别力表目前只给点估计）
    import numpy as np
    inside = {d for d in axis for e in eps if e["start"] <= d <= e["end"]}
    sev_in = {d for d in axis for e in eps if e["tier"] == "SEVERE" and e["start"] <= d <= e["end"]}
    st = [axis.index(e["start"]) for e in eps if e["tier"] == "SEVERE" and e["start"] in axis]
    fc_i = [i for i, d in enumerate(axis) if d not in inside]
    fc_l = [any(i < s_ <= i + H for s_ in st) for i in fc_i]
    det_i = list(range(len(axis))); det_l = [d in sev_in for d in axis]
    def ser(k, inv=False):
        src = lambda d: (G.get(d) or {}).get(k, (E.get(d) or {}).get(k))
        return [np.nan if src(d) is None else (-src(d) if inv else src(d)) for d in axis]
    out["auc_shift"] = {}
    for k, inv in (("ew_base", False), ("risk", False), ("pT_fwd", False), ("pS", False),
                   ("p_price", True), ("T", True), ("SI", False), ("cap_shift", False),
                   ("pT", False), ("p_cover", False), ("ew_full", False)):
        out["auc_shift"][k] = {"forecast": auc_shift(axis, ser(k, inv), fc_i, fc_l),
                               "detect": auc_shift(axis, ser(k, inv), det_i, det_l)}
        print(f"日级 AUC 移位 · {k:<8} 预报 {out['auc_shift'][k]['forecast']}")
        print(f"                       检测 {out['auc_shift'][k]['detect']}")
    out["overlaps"] = overlaps(axis, eps)
    for L in ("layer1", "layer0"):
        o = out["layers"][L]
        print(f"\n{L} 机会水平（穷举移位）:", {t: (v['obs'], v['n_eps'], v['null_mean'], v['p_ge']) for t, v in o['null'].items()})
        a = o["at_onset_thr"]
        print(f"{L} 起点重标阈值 {a['thr']}: 全集 {a['full']['recall']} 提前 {a['full']['leads']} "
              f"报警率 {a['alarm']['rate_all']}%/{a['alarm']['rate_out']}%  移位 {a['null']}")
        print(f"{L} LOEO 留出命中的移位零分布:", {t: (v['obs'], v['n_eps'], v['null_mean'], v['p_ge']) for t, v in o['loeo_null'].items()})
    print("窗口重叠:", out["overlaps"])
    out["self_check"] = ok
    OUT.write_text(json.dumps(out, ensure_ascii=False, indent=1))
    print(f"\n自检总计 {'✓' if ok else '✗'}  → {OUT.name}")


if __name__ == "__main__":
    main()
