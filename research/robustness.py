"""rotation_research.py で残った候補の頑健性チェック（研究用・通知なし）。

A) 中期の相対モメンタム（rel60 / rel120）を、銘柄選びの後知恵がない TOPIX-17 業種ETF（1617〜1633）で 2009〜2026 年に検証
B) 同じ指標と「前夜の米国→当日の寄り後（寄り→引け）」を、2009〜2017 年（本検証より前の期間）で検証
   ※ B は現在の日経225構成銘柄・現在のテーマ銘柄を過去に当てはめるため、生存バイアスあり

使い方: python research/robustness.py --cache DIR   （DIR に 2008年からのデータを保存・再利用）
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rotation_research as rr  # noqa: E402

PERIODS = [("2009-06-01", "2013-12-31"), ("2014-01-01", "2017-12-31"), ("2018-01-01", "2021-12-31"),
           ("2022-01-01", "2026-12-31")]


def summarize(F, Y, h, label, extra=None):
    ic = rr.rank_ic(F, Y, min_n=8)
    ic = ic[ic.index >= PERIODS[0][0]]
    top, bot = rr.topbot(F, Y)
    out = {"test": label, "h": h, "n": len(ic), "ic": ic.mean(), "t": rr.nw_t(ic, max(h - 1, 5))}
    for a, b in PERIODS:
        s = ic[(ic.index >= a) & (ic.index <= b)]
        out[f"ic_{a[:4]}_{b[2:4]}"] = s.mean() if len(s) else np.nan
    yr = ic.groupby(ic.index.year).mean()
    out["pos_years"] = f"{int((yr > 0).sum())}/{len(yr)}"
    sp = (top - bot)[top.index >= PERIODS[0][0]]
    out["spread_pp"] = sp.mean() * 100
    tp = top[top.index >= PERIODS[0][0]]
    out["top3_vs_mkt_pp"] = tp.mean() * 100
    out["top3_hit"] = (tp > 0).mean()
    if extra:
        out.update(extra)
    return out, yr


def etf_test(etf_dir: Path):
    cols = [f"{c}.T" for c in range(1617, 1634)]
    if not (etf_dir / "etf_Close.pkl").exists():
        import yfinance as yf
        d = yf.download(cols, start="2008-01-01", auto_adjust=True, progress=False, threads=True)
        etf_dir.mkdir(parents=True, exist_ok=True)
        for f in ["Open", "Close", "Volume"]:
            d[f].to_pickle(etf_dir / f"etf_{f}.pkl")
    C = pd.read_pickle(etf_dir / "etf_Close.pkl")
    O = pd.read_pickle(etf_dir / "etf_Open.pkl")
    C, O = C[cols], O[cols]
    C = C.loc[C.notna().sum(axis=1) >= 15]
    O = O.reindex(C.index)
    ret = C.pct_change(fill_method=None).clip(-0.3, 0.3)
    X = ret.sub(ret.mean(axis=1), axis=0)
    rows, years = [], {}
    feats = {f"rel{n}": X.rolling(n).sum() for n in [5, 20, 60, 120]}
    feats["rel120skip5"] = feats["rel120"] - feats["rel5"]
    for name, F in feats.items():
        for h in [5, 10, 20]:
            Y = X[::-1].rolling(h).sum()[::-1].shift(-1)
            r, yr = summarize(F, Y, h, f"ETF17_{name}_cc{h}")
            rows.append(r)
            years[r["test"]] = yr
    return rows, years


def long_test(cache: Path):
    rr.EVAL_START = "2009-06-01"
    rr.ML_START = "2010-01-01"
    rr.TRAIN_START = "2008-03-01"
    rr.START = "2008-01-01"
    J, U, groups, mk = rr.load_prices(str(cache))
    P, *_ = rr.build(J, groups, mk)
    rows, years = [], {}
    global econ
    econ = {}
    for u, p in P.items():
        F = rr.features(p)
        Y = rr.targets(p)
        F["rel120skip5"] = F["rel120"] - F["rel5"]
        for name in ["rel5", "rel10", "rel60", "rel120", "rel120skip5", "rs_gap"]:
            for tg in ["cc1", "cc5", "cc10"]:
                h = int(tg[2:])
                r, yr = summarize(F[name], Y[tg], h, f"{u}_{name}_{tg}")
                rows.append(r)
                years[r["test"]] = yr
        r, yr = summarize(p["GAP"], p["OC"], 1, f"{u}_actual_gap_to_oc")
        rows.append(r)
        years[r["test"]] = yr
        us = rr.overnight_us(U, p, None)
        for tgt in ["GAP", "OC"]:
            r, yr = summarize(us[tgt], p[tgt], 1, f"{u}_overnightUS_to_{tgt.lower()}")
            rows.append(r)
            years[r["test"]] = yr
        # 前夜の米国の予想上位3グループを寄りで買い→引けで売る（市場比）の年別
        top, bot = rr.topbot(us["GAP"], p["OC"])
        years[f"{u}_predgap_top3_oc_vs_mkt_pp"] = top.groupby(top.index.year).mean() * 100
        top, bot = rr.topbot(us["OC"], p["OC"])
        years[f"{u}_predoc_top3_oc_vs_mkt_pp"] = top.groupby(top.index.year).mean() * 100
        # 切片（グループごとの過去平均の寄り→引け）だけで当たっていないかの確認
        base = p["OC"].expanding(250).mean().shift(1)
        r, yr = summarize(base, p["OC"], 1, f"{u}_intercept_only_to_oc")
        rows.append(r)
        years[r["test"]] = yr
        resid = us["OC"] - base.reindex(us["OC"].index) * 100
        r, yr = summarize(resid, p["OC"], 1, f"{u}_overnightUS_part_only_to_oc")
        rows.append(r)
        years[r["test"]] = yr
        # 1グループを外しても残るか（特定テーマ頼みでないか）
        drop = {g: rr.rank_ic(us["OC"].drop(columns=g), p["OC"].drop(columns=g)).loc["2010":].mean()
                for g in us["OC"].columns}
        # 売買コスト込み（寄りで買い→引けで売り、市場比。ヘッジは考えない）
        t3 = top.loc["2010":] * 100
        spread = us["OC"].max(axis=1) - us["OC"].median(axis=1)
        strong = t3[spread.reindex(t3.index) > spread.loc["2010":].quantile(0.8)]
        econ[u] = {"top3_pp_per_day": t3.mean(), "top3_hit": (t3 > 0).mean(),
                   "ann_net_cost0.05": (t3.mean() - 0.05) * 245, "ann_net_cost0.10": (t3.mean() - 0.10) * 245,
                   "since2021_top3_pp": t3.loc["2021":].mean(), "since2021_hit": (t3.loc["2021":] > 0).mean(),
                   "strong20pct_days_top3_pp": strong.mean(), "strong20pct_days_hit": (strong > 0).mean(),
                   "leave_one_out_min_ic": min(drop.values()), "leave_one_out_min_group": min(drop, key=drop.get),
                   "top3_frequency_pct": (us["OC"].rank(axis=1, ascending=False) <= 3).mean().mul(100).round(1)
                   .sort_values(ascending=False).head(8).to_dict()}
    return rows, years


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache", required=True, help="2008年からのデータ置き場（無ければ取得して保存）")
    ap.add_argument("--etf", help="TOPIX-17 ETF のデータ置き場（省略時は --cache と同じ）")
    a = ap.parse_args()
    out = rr.OUT
    out.mkdir(parents=True, exist_ok=True)
    rows, years = etf_test(Path(a.etf or a.cache))
    r2, y2 = long_test(Path(a.cache))
    rows += r2
    years.update(y2)
    df = pd.DataFrame(rows)
    df.to_csv(out / "robustness.csv", index=False, float_format="%.4f")
    pd.DataFrame(years).T.to_csv(out / "robustness_by_year.csv", float_format="%.4f")
    pd.set_option("display.width", 250, "display.max_rows", 500, "display.max_columns", 50)
    print(df.to_string(float_format=lambda v: f"{v:.3f}"))
    print(pd.DataFrame(years).T.to_string(float_format=lambda v: f"{v:.3f}"))
    with open(out / "overnight_economics.json", "w") as f:
        json.dump(econ, f, ensure_ascii=False, indent=1, default=float)
    print(json.dumps(econ, ensure_ascii=False, indent=1, default=float))


if __name__ == "__main__":
    main()
