"""テーマ／業種ローテーションの「次に来るもの」予測力の検証（研究用・通知なし）。

使い方:
  python research/rotation_research.py                 # yfinance から取得して検証
  python research/rotation_research.py --cache DIR     # DIR の pickle を使う（無ければ取得して保存）

出力: research/results/*.csv / *.json（数値）。読みやすいまとめは research/forecast_report.md（手書き）。

方針
- 終値時点 t までの情報だけで、t+1（寄り→引け、終値→終値）、t+3、t+5、t+10 のグループ相対リターンを予測
- 相対 = グループの等ウェイト平均リターン − 日経225銘柄の単純平均
- 評価は毎日の横断面の順位相関（Spearman IC）。重なりのある期間は Newey-West で t 値を補正
- ルール型の指標は学習しない（符号は「モメンタム向き」で固定し、負なら反転を意味する）
- 機械学習は 2021年1月から毎月作り直す拡張ウィンドウ（予測期間ぶんの空白を置いて先読みを防止）
"""
from __future__ import annotations

import argparse
import json
import warnings
from pathlib import Path

import numpy as np
import pandas as pd

warnings.filterwarnings("ignore")
ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "research" / "results"
CSV = ROOT / "data" / "constituents.csv"
THEMES = ROOT / "data" / "themes.json"
START = "2018-01-01"
EVAL_START = "2019-01-01"
ML_START = "2021-01-01"
TRAIN_START = "2018-03-01"  # 特徴量の助走期間のあと
HORIZONS = [1, 3, 5, 10]
COST = 0.001  # 往復 0.1%
US = ["^SOX", "^IXIC", "^GSPC", "XLK", "XLF", "XLE", "XLV", "XLI", "XLB", "XLY", "XLP", "XLU", "IGV", "COPX",
      "SMH", "ITA", "JETS", "KRE", "JPY=X", "^TNX", "CL=F", "HG=F", "GC=F", "^VIX"]


# ---------------------------------------------------------------- data
def load_prices(cache: str | None):
    import yfinance as yf

    c = pd.read_csv(CSV, dtype=str)
    th = json.loads(THEMES.read_text())["themes"]
    jp = sorted(set(x + ".T" for x in c.code) | {x + ".T" for v in th.values() for x in v})
    p = Path(cache) if cache else None
    if p and (p / "jp_Close.pkl").exists():
        J = {f: pd.read_pickle(p / f"jp_{f}.pkl") for f in ["Open", "Close", "Volume"]}
        U = {f: pd.read_pickle(p / f"us_{f}.pkl") for f in ["Open", "Close"]}
    else:
        d = yf.download(jp, start=START, auto_adjust=True, progress=False, threads=True)
        u = yf.download(US + ["NIY=F", "^N225"], start=START, auto_adjust=True, progress=False)
        J = {f: d[f] for f in ["Open", "Close", "Volume"]}
        U = {f: u[f] for f in ["Open", "Close"]}
        if p:
            p.mkdir(parents=True, exist_ok=True)
            for f, v in J.items():
                v.to_pickle(p / f"jp_{f}.pkl")
            for f, v in U.items():
                v.to_pickle(p / f"us_{f}.pkl")
    mk = [x + ".T" for x in c.code]
    ok = J["Close"][mk].notna().mean(axis=1) >= 0.8  # 休場日・欠損日を落とす
    J = {f: v.loc[ok] for f, v in J.items()}
    groups = {
        "theme": {k: [x + ".T" for x in v] for k, v in th.items()},
        "sector": {},
    }
    for r in c.itertuples():
        groups["sector"].setdefault(r.sector, []).append(r.code + ".T")
    groups = {u: {k: [t for t in v if t in J["Close"].columns] for k, v in g.items()} for u, g in groups.items()}
    groups = {u: {k: v for k, v in g.items() if len(v) >= 2} for u, g in groups.items()}
    return J, U, groups, mk


# ---------------------------------------------------------------- panels
def build(J, groups, mk):
    O, C, V = J["Open"], J["Close"], J["Volume"]
    ret = C.pct_change(fill_method=None).clip(-0.3, 0.3)
    oc = (C / O - 1).clip(-0.3, 0.3)
    gap = (O / C.shift(1) - 1).clip(-0.3, 0.3)
    tv = (C * V).fillna(0)
    m = ret[mk].mean(axis=1)
    r5 = np.expm1(np.log1p(ret.fillna(0)).rolling(5).sum())
    tv5 = tv.rolling(5).sum()
    P = {}
    for u, g in groups.items():
        G = pd.DataFrame({k: ret[v].mean(axis=1) for k, v in g.items()})
        X = G.sub(m, axis=0)  # 日次の相対リターン
        TV = pd.DataFrame({k: tv[v].sum(axis=1) for k, v in g.items()})
        OC = pd.DataFrame({k: oc[v].mean(axis=1) for k, v in g.items()}).sub(oc[mk].mean(axis=1), axis=0)
        GP = pd.DataFrame({k: gap[v].mean(axis=1) for k, v in g.items()}).sub(gap[mk].mean(axis=1), axis=0)
        # rotation.py と同じ売買代金加重の5日相対
        rel5tv = pd.DataFrame({k: (r5[v] * tv5[v]).sum(axis=1) / tv5[v].sum(axis=1).replace(0, np.nan)
                               for k, v in g.items()}).sub(r5[mk].mean(axis=1), axis=0)
        P[u] = dict(X=X, TV=TV, OC=OC, GAP=GP, rel5tv=rel5tv)
    return P, ret, tv, m


def features(p):
    X, TV = p["X"], p["TV"]
    F = {}
    for n in [1, 5, 10, 20, 60, 120]:
        F[f"rel{n}"] = X.rolling(n).sum()
    F["rel5tv"] = p["rel5tv"]
    share = TV.div(TV.sum(axis=1), axis=0)
    surge = share / share.shift(1).rolling(5).mean()
    F["surge"] = surge
    F["surge20"] = share / share.shift(1).rolling(20).mean()
    F["surge_up"] = (surge - 1) * np.sign(X)            # 商い急増×当日上げ（＋）／下げ（−）
    z = lambda D: D.sub(D.mean(axis=1), axis=0).div(D.std(axis=1), axis=0)  # noqa: E731
    F["laggard_inflow"] = z(surge) - z(F["rel5"])       # 出遅れに資金流入（左上→右上の入口）
    d_rel5 = F["rel5"] - F["rel5"].shift(3)
    d_surge = surge - surge.shift(3)
    F["trail_up_right"] = z(d_rel5) + z(d_surge)        # 軌跡が右上へ向かう速さ
    F["d_rel5_3"] = d_rel5
    top = F["rel5"].rank(axis=1, pct=True) >= 2 / 3
    F["exhaustion"] = -(top & (d_surge < 0)).astype(float).where(F["rel5"].notna())  # 右上で商い減速→弱い（符号は「強い」向き）
    rs = (1 + X.fillna(0)).cumprod()
    s5, s25 = rs.rolling(5).mean(), rs.rolling(25).mean()
    F["rs_up"] = (s5 > s25).astype(float).where(s25.notna())
    F["rs_gap"] = s5 / s25 - 1
    cross = (s5 > s25).astype(int).diff()
    F["rs_cross3"] = cross.rolling(3).sum().where(s25.notna())
    F["dist25h"] = rs / rs.rolling(25).max() - 1
    F["vol20"] = X.rolling(20).std()
    return F


def targets(p):
    X, OC, GP = p["X"], p["OC"], p["GAP"]
    Y = {"oc1": OC.shift(-1), "gap1": GP.shift(-1)}
    for h in HORIZONS:
        Y[f"cc{h}"] = X[::-1].rolling(h).sum()[::-1].shift(-1)  # t+1..t+h の相対リターン合計
    return Y


# ---------------------------------------------------------------- metrics
def rank_ic(F: pd.DataFrame, Y: pd.DataFrame, min_n=8) -> pd.Series:
    F, Y = F.align(Y, join="inner")
    msk = F.notna() & Y.notna()
    a, b = F.where(msk).rank(axis=1), Y.where(msk).rank(axis=1)
    a = a.sub(a.mean(axis=1), axis=0)
    b = b.sub(b.mean(axis=1), axis=0)
    ic = (a * b).sum(axis=1) / np.sqrt((a ** 2).sum(axis=1) * (b ** 2).sum(axis=1))
    return ic[msk.sum(axis=1) >= min_n].dropna()


def nw_t(s: pd.Series, lag: int) -> float:
    x = s.dropna().values
    n = len(x)
    if n < 30:
        return np.nan
    e = x - x.mean()
    v = e @ e / n
    for k in range(1, lag + 1):
        v += 2 * (1 - k / (lag + 1)) * (e[k:] @ e[:-k]) / n
    return x.mean() / np.sqrt(v / n)


def topbot(F, Y, k=3):
    F, Y = F.align(Y, join="inner")
    msk = F.notna() & Y.notna()
    r = F.where(msk).rank(axis=1, ascending=False, method="first")
    n = msk.sum(axis=1)
    top = Y.where(r <= k).mean(axis=1)
    bot = Y.where(r.gt(n - k, axis=0)).mean(axis=1)
    ok = n >= 8
    return top[ok], bot[ok]


def evaluate(F, Y, h, name):
    ic = rank_ic(F, Y)
    ic = ic[ic.index >= EVAL_START]
    if len(ic) < 100:
        return None
    top, bot = topbot(F, Y)
    top, bot = top[top.index >= EVAL_START], bot[bot.index >= EVAL_START]
    yr = ic.groupby(ic.index.year).mean()
    half1 = ic[ic.index < "2023-01-01"].mean()
    half2 = ic[ic.index >= "2023-01-01"].mean()
    step = top.iloc[::h]  # 重ならない保有期間
    net = step - COST
    per_year = 245 / h
    return {
        "signal": name, "h": h, "n_days": len(ic),
        "ic": ic.mean(), "t": nw_t(ic, max(h - 1, 5)),
        "ic_19_22": half1, "ic_23_26": half2,
        "pos_years": f"{int((yr > 0).sum())}/{len(yr)}",
        "spread_pp": (top - bot).mean() * 100,
        "top3_hit": (top > 0).mean(),
        "top3_ann_net_pct": net.mean() * per_year * 100,
        "top3_sharpe_net": net.mean() / net.std() * np.sqrt(per_year) if net.std() > 0 else np.nan,
        **{f"y{y}": v for y, v in yr.items()},
    }


# ---------------------------------------------------------------- walk-forward models
def stack(F: dict, Y: pd.DataFrame, cols):
    long = {k: F[k].rank(axis=1, pct=True).sub(0.5).stack(future_stack=True) for k in cols}
    D = pd.DataFrame(long)
    D["y"] = Y.rank(axis=1, pct=True).sub(0.5).stack(future_stack=True)
    D["yraw"] = Y.stack(future_stack=True)
    return D.dropna(subset=cols)


def walk_forward(F, Y, h, cols, kind="lgbm"):
    D = stack(F, Y, cols)
    dates = D.index.get_level_values(0)
    months = pd.date_range(ML_START, dates.max(), freq="MS")
    preds = []
    for i, ms in enumerate(months):
        me = months[i + 1] if i + 1 < len(months) else dates.max() + pd.Timedelta(days=1)
        ud = np.sort(dates.unique())
        cut_i = np.searchsorted(ud, np.datetime64(ms)) - h - 1  # 予測期間ぶん空ける
        if cut_i < 200:
            continue
        tr = D[(dates <= ud[cut_i]) & (dates >= pd.Timestamp(TRAIN_START) + pd.Timedelta(days=150))].dropna(subset=["y"])
        te = D[(dates >= ms) & (dates < me)]
        if te.empty:
            continue
        if kind == "lgbm":
            import lightgbm as lgb
            mdl = lgb.LGBMRegressor(n_estimators=200, learning_rate=0.03, num_leaves=8, min_child_samples=200,
                                    subsample=0.7, subsample_freq=1, colsample_bytree=0.8, verbose=-1, random_state=0)
            mdl.fit(tr[cols].values, tr["y"].values)
            pr = mdl.predict(te[cols].values)
        else:
            from sklearn.linear_model import Ridge
            mdl = Ridge(alpha=10.0).fit(tr[cols].values, tr["y"].values)
            pr = mdl.predict(te[cols].values)
        preds.append(pd.Series(pr, index=te.index))
    s = pd.concat(preds)
    return s.unstack()


def lead_lag(X: pd.DataFrame, Y: pd.DataFrame, h: int):
    """各グループの翌日以降の相対リターンを、全グループの当日相対リターンで Ridge 回帰（毎月作り直す）"""
    from sklearn.linear_model import Ridge

    Xs = X.rolling(1).sum()
    out = []
    months = pd.date_range(ML_START, X.index.max(), freq="MS")
    idx = X.index
    for i, ms in enumerate(months):
        me = months[i + 1] if i + 1 < len(months) else idx.max() + pd.Timedelta(days=1)
        cut_i = np.searchsorted(idx.values, np.datetime64(ms)) - h - 1
        tr_idx = idx[(idx <= idx[cut_i]) & (idx >= TRAIN_START)]
        te_idx = idx[(idx >= ms) & (idx < me)]
        if len(te_idx) == 0:
            continue
        A = Xs.loc[tr_idx].fillna(0).values * 100
        pr = {}
        for g in X.columns:
            y = Y.loc[tr_idx, g]
            ok = y.notna().values
            if ok.sum() < 200:
                continue
            mdl = Ridge(alpha=50.0).fit(A[ok], y.values[ok] * 100)
            pr[g] = mdl.predict(Xs.loc[te_idx].fillna(0).values * 100)
        out.append(pd.DataFrame(pr, index=te_idx))
    return pd.concat(out)


def overnight_us(U, p, mk_gap_index):
    """前夜の米国（日本の営業日 D より前の米国終値）→ D の寄り（gap）と寄り→引け（oc）。グループ別の回帰を毎月作り直す"""
    from sklearn.linear_model import Ridge

    uc = U["Close"]
    ur = uc[US].pct_change(fill_method=None)
    fut = (uc["NIY=F"] / uc["^N225"].ffill() - 1)
    feat_cols = US + ["fut_gap"]
    ur = ur.assign(fut_gap=fut)
    jd = p["X"].index
    # D の特徴量 = D より前（暦日）に終わった最後の米国セッション
    Fd = ur.reindex(ur.index.union(jd)).ffill().shift(1).reindex(jd)  # 前営業日までのデータ
    # 上の shift(1) は "D より前" を保証（米国 D 日の終値は日本 D+1 の朝に判明）
    Fd = Fd[feat_cols].fillna(0) * 100
    res = {}
    for tgt in ["GAP", "OC"]:
        Yd = p[tgt]  # D 当日の値（features は D 朝に判明）
        months = pd.date_range(ML_START, jd.max(), freq="MS")
        outs = []
        for i, ms in enumerate(months):
            me = months[i + 1] if i + 1 < len(months) else jd.max() + pd.Timedelta(days=1)
            tr = jd[(jd < ms) & (jd >= TRAIN_START)]
            te = jd[(jd >= ms) & (jd < me)]
            if len(te) == 0:
                continue
            pr = {}
            for g in Yd.columns:
                y = Yd.loc[tr, g]
                ok = y.notna().values
                if ok.sum() < 100:
                    continue
                mdl = Ridge(alpha=20.0).fit(Fd.loc[tr].values[ok], y.values[ok] * 100)
                pr[g] = mdl.predict(Fd.loc[te].values)
            outs.append(pd.DataFrame(pr, index=te))
        res[tgt] = pd.concat(outs)
    return res


# ---------------------------------------------------------------- main
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cache")
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    J, U, groups, mk = load_prices(a.cache)
    P, ret, tv, m = build(J, groups, mk)
    rows = []
    n_variants = 0
    oos_series = {}
    for u, p in P.items():
        F = features(p)
        Y = targets(p)
        p["F"], p["Y"] = F, Y
        print(u, "groups", p["X"].shape[1], "days", len(p["X"]))
        # 1) ルール型
        for name, f in F.items():
            if name == "vol20":
                continue
            for tg in ["oc1", "cc1", "cc3", "cc5", "cc10"]:
                h = int(tg[2:]) if tg.startswith("cc") else 1
                r = evaluate(f, Y[tg], h, name)
                n_variants += 1
                if r:
                    rows.append({"universe": u, "target": tg, "kind": "rule", **r})
        # 2) 機械学習（walk-forward）
        cols = [k for k in F if k not in ("vol20",)]
        for tg in ["oc1", "cc1", "cc5", "cc10"]:
            h = int(tg[2:]) if tg.startswith("cc") else 1
            for kind in ["lgbm", "ridge"]:
                pr = walk_forward(F, Y[tg], h, cols, kind)
                n_variants += 1
                r = evaluate(pr, Y[tg], h, f"ML_{kind}")
                if r:
                    rows.append({"universe": u, "target": tg, "kind": "ml", **r})
                    oos_series[f"{u}_{tg}_{kind}"] = rank_ic(pr, Y[tg])
        # 3) リード・ラグ（全グループの当日→翌日）
        for tg in ["oc1", "cc1", "cc5"]:
            h = int(tg[2:]) if tg.startswith("cc") else 1
            pr = lead_lag(p["X"], Y[tg], h)
            n_variants += 1
            r = evaluate(pr, Y[tg], h, "leadlag_ridge")
            if r:
                rows.append({"universe": u, "target": tg, "kind": "leadlag", **r})
        # 4) 前夜の米国 → 当日の寄り・寄り後（朝のテーマ目安の検証）
        us = overnight_us(U, p, None)
        for tgt, pr in us.items():
            # pr の index は D（当日）。評価は D の実績と比べる → Y の index を D に合わせる
            actual = p[tgt]
            n_variants += 1
            r = evaluate(pr, actual, 1, f"overnightUS_to_{tgt.lower()}")
            if r:
                rows.append({"universe": u, "target": tgt.lower() + "_sameday", "kind": "overnight", **r})
        # 寄りの予想ギャップが大きいほど寄り後に押し戻されるか（予想gap → 実際のoc）
        r = evaluate(us["GAP"], p["OC"], 1, "pred_gap_to_oc")
        n_variants += 1
        if r:
            rows.append({"universe": u, "target": "oc_sameday", "kind": "overnight", **r})
        # 実際の寄りギャップ（9:00に判明）→ 寄り後
        r = evaluate(p["GAP"], p["OC"], 1, "actual_gap_to_oc")
        n_variants += 1
        if r:
            rows.append({"universe": u, "target": "oc_sameday", "kind": "overnight", **r})

    # 特定の組み合わせ: 半導体テーマ → 電気機器/機械/精密 の翌日
    pairs = []
    th, se = P["theme"], P["sector"]
    for a_, b_ in [("半導体", "電気機器"), ("半導体", "機械"), ("半導体", "精密機器"), ("半導体", "化学"),
                   ("資源・非鉄", "非鉄金属"), ("電力・エネルギー設備", "電気機器")]:
        if a_ in th["X"] and b_ in se["X"]:
            x = th["X"][a_]
            for tg in ["oc1", "cc1"]:
                y = se["Y"][tg][b_]
                d = pd.concat([x, y], axis=1).dropna()
                d = d[d.index >= EVAL_START]
                c = d.corr(method="spearman").iloc[0, 1]
                yr = d.groupby(d.index.year).apply(lambda z: z.corr(method="spearman").iloc[0, 1])
                pairs.append({"from": a_, "to": b_, "target": tg, "spearman": c, "n": len(d),
                              "pos_years": f"{int((yr > 0).sum())}/{len(yr)}"})
                n_variants += 1
    df = pd.DataFrame(rows)
    df.to_csv(OUT / "signals.csv", index=False, float_format="%.4f")
    pd.DataFrame(pairs).to_csv(OUT / "pairs.csv", index=False, float_format="%.4f")
    with open(OUT / "meta.json", "w") as f:
        json.dump({"n_variants": n_variants, "eval_start": EVAL_START, "ml_start": ML_START,
                   "last_date": str(P["theme"]["X"].index[-1].date()),
                   "groups": {u: list(p["X"].columns) for u, p in P.items()}}, f, ensure_ascii=False, indent=1)
    pd.DataFrame(oos_series).to_csv(OUT / "ml_daily_ic.csv", float_format="%.4f")
    pd.set_option("display.width", 250, "display.max_rows", 500)
    show = ["universe", "target", "signal", "ic", "t", "ic_19_22", "ic_23_26", "pos_years", "spread_pp", "top3_hit",
            "top3_ann_net_pct"]
    print(df[show].to_string(float_format=lambda v: f"{v:.3f}"))
    print(pd.DataFrame(pairs).to_string())
    print("variants", n_variants)


if __name__ == "__main__":
    main()
