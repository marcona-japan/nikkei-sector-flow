"""朝の「寄り後に市場より強そうなテーマ／業種」予測（前夜の米国 → 当日の寄り→引け）。

なぜ朝なのか（research/forecast_report.md の要約）
- 引け後の情報（5日相対・商いの勢い・ローテーションマップの位置や軌跡・相対強さのクロス・リードラグ・機械学習）では、
  翌日〜10日先の「次に来るテーマ／業種」は安定して当たらなかった。
- 唯一、2010〜2026年の全17年で安定していたのが「前夜の米国株・ドル円・CME日経先物 → 当日の寄り→引け（市場比）」。
  寄りの値段には大半が織り込まれるが、相対的な強弱は寄り後も少し続く（順位相関 約0.05、t値 約11）。
- ただし差は小さい（予想上位3つの平均で 1日 +0.07〜0.09%・市場比、勝率 53〜56%）。
  往復0.1%のコストでほぼ消えるため、単独の売買ルールではなく「その日どのテーマに注目するか」の補助として使う。

実行タイミング: 米国の引けと CME 日経先物の清算の後、東証の寄り前（日本時間 7:30〜8:50 ごろ）。
通知はしない（Discord の embed を作る関数 build_embed だけ用意。スケジューラーにも未登録）。

使い方:
  python scripts/rotation_forecast.py                  # 今日（休日なら次の営業日）の予測 → docs/data/rotation_forecast.json
  python scripts/rotation_forecast.py --date 2026-12-08
  python scripts/rotation_forecast.py --backtest       # 2021年からの walk-forward 検証 → research/results/forecast_backtest.json
  --cache DIR を付けると価格データを DIR に保存・再利用する
"""
from __future__ import annotations

import argparse
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
JST = timezone(timedelta(hours=9))
CSV = ROOT / "data" / "constituents.csv"
THEMES = ROOT / "data" / "themes.json"
OUT_JSON = ROOT / "docs" / "data" / "rotation_forecast.json"
BT_JSON = ROOT / "research" / "results" / "forecast_backtest.json"
LOG_DIR = ROOT / "data" / "forecast_log"
START = "2018-01-01"
US = ["^SOX", "^IXIC", "^GSPC", "XLK", "XLF", "XLE", "XLV", "XLI", "XLB", "XLY", "XLP", "XLU", "IGV", "COPX",
      "SMH", "ITA", "JETS", "KRE", "JPY=X", "^TNX", "CL=F", "HG=F", "GC=F", "^VIX"]
ALPHA = 20.0  # Ridge の強さ（検証と同じ）
TOPK = 3
RECENT = 60  # 信頼度に使う直近の営業日数
COSTS = (0.05, 0.10)  # 往復コスト（%）
WD = "月火水木金土日"


# ---------------------------------------------------------------- データ
def is_holiday(d: date) -> bool:
    if d.weekday() >= 5:
        return True
    try:
        import jpholiday
        return jpholiday.is_holiday(d) or (d.month == 12 and d.day == 31) or (d.month == 1 and d.day <= 3)
    except Exception:  # noqa: BLE001
        return False


def load(cache: str | None = None):
    c = pd.read_csv(CSV, dtype=str)
    th = json.loads(THEMES.read_text())["themes"]
    mk = [x + ".T" for x in c.code]
    jp = sorted(set(mk) | {x + ".T" for v in th.values() for x in v})
    p = Path(cache) if cache else None
    if p and (p / "jp_Open.pkl").exists() and (p / "us_Close.pkl").exists():
        O, C = pd.read_pickle(p / "jp_Open.pkl"), pd.read_pickle(p / "jp_Close.pkl")
        UC = pd.read_pickle(p / "us_Close.pkl")
    else:
        import yfinance as yf
        d = yf.download(jp, start=START, auto_adjust=True, progress=False, threads=True)
        u = yf.download(US + ["NIY=F", "^N225"], start=START, auto_adjust=True, progress=False)
        O, C, UC = d["Open"], d["Close"], u["Close"]
        if p:
            p.mkdir(parents=True, exist_ok=True)
            O.to_pickle(p / "jp_Open.pkl")
            C.to_pickle(p / "jp_Close.pkl")
            UC.to_pickle(p / "us_Close.pkl")
    ok = C[[t for t in mk if t in C]].notna().mean(axis=1) >= 0.8  # 休場日・欠損日を落とす
    O, C = O.loc[ok], C.loc[ok]
    have = set(C.columns[C.notna().any()])
    groups = {"theme": {k: [x + ".T" for x in v if x + ".T" in have] for k, v in th.items()}, "sector": {}}
    for r in c.itertuples():
        if r.code + ".T" in have:
            groups["sector"].setdefault(r.sector, []).append(r.code + ".T")
    groups = {u: {k: v for k, v in g.items() if len(v) >= 2} for u, g in groups.items()}
    names = {}
    g250 = ROOT / "data" / "constituents_g250.csv"
    if g250.exists():
        try:
            g = pd.read_csv(g250, dtype=str)
            names.update(dict(zip(g.code + ".T", g.name)))
        except Exception:  # noqa: BLE001
            pass
    names.update(dict(zip(c.code + ".T", c.name)))
    return O, C, UC, groups, [t for t in mk if t in have], names


def panels(O, C, groups, mk):
    """寄り→引けの市場比（グループ・銘柄）と寄りギャップの市場比（グループ）"""
    oc = (C / O - 1).clip(-0.3, 0.3)
    gap = (O / C.shift(1) - 1).clip(-0.3, 0.3)
    m_oc, m_gap = oc[mk].mean(axis=1), gap[mk].mean(axis=1)
    out = {}
    for u, g in groups.items():
        out[u] = {
            "OC": pd.DataFrame({k: oc[v].mean(axis=1) for k, v in g.items()}).sub(m_oc, axis=0) * 100,
            "GAP": pd.DataFrame({k: gap[v].mean(axis=1) for k, v in g.items()}).sub(m_gap, axis=0) * 100,
        }
    stock_oc = oc.sub(m_oc, axis=0) * 100
    return out, stock_oc


def us_features(UC: pd.DataFrame, dates: pd.DatetimeIndex) -> pd.DataFrame:
    """日本の営業日 D ごとに「D より前に終わった最後の米国セッション」の騰落率（%）とCME日経先物の乖離（%）"""
    r = UC[US].pct_change(fill_method=None)
    r["fut_gap"] = UC["NIY=F"] / UC["^N225"].ffill() - 1
    r["us_date"] = r.index
    idx = r.index.union(dates)
    f = r.reindex(idx).ffill().shift(1).reindex(dates)  # shift(1) で「D より前」を保証
    us_date = f.pop("us_date")
    f = f[US + ["fut_gap"]].fillna(0) * 100
    f["us_date"] = us_date
    return f


def _fit_predict(X_tr: np.ndarray, Y_tr: pd.DataFrame, X_te: np.ndarray, min_n=250) -> dict[str, np.ndarray]:
    from sklearn.linear_model import Ridge

    pr = {}
    for g in Y_tr.columns:
        y = Y_tr[g].values
        ok = ~np.isnan(y)
        if ok.sum() < min_n:
            continue
        pr[g] = Ridge(alpha=ALPHA).fit(X_tr[ok], y[ok]).predict(X_te)
    return pr


def walk_forward(F: pd.DataFrame, Y: pd.DataFrame, since: str) -> pd.DataFrame:
    """毎月はじめに、その前日までのデータで作り直して1か月分を予測（先読みなし）"""
    X = F.drop(columns="us_date")
    dates = Y.index
    out = []
    months = pd.date_range(pd.Timestamp(since).replace(day=1), dates.max(), freq="MS")
    for i, ms in enumerate(months):
        me = months[i + 1] if i + 1 < len(months) else dates.max() + pd.Timedelta(days=1)
        tr = dates[dates < ms]
        te = dates[(dates >= ms) & (dates < me) & (dates >= pd.Timestamp(since))]
        if len(te) == 0 or len(tr) < 250:
            continue
        pr = _fit_predict(X.loc[tr].values, Y.loc[tr], X.loc[te].values)
        out.append(pd.DataFrame(pr, index=te))
    return pd.concat(out) if out else pd.DataFrame()


# ---------------------------------------------------------------- 評価
def rank_ic(P: pd.DataFrame, Y: pd.DataFrame) -> pd.Series:
    P, Y = P.align(Y, join="inner")
    msk = P.notna() & Y.notna()
    a, b = P.where(msk).rank(axis=1), Y.where(msk).rank(axis=1)
    a, b = a.sub(a.mean(axis=1), axis=0), b.sub(b.mean(axis=1), axis=0)
    ic = (a * b).sum(axis=1) / np.sqrt((a ** 2).sum(axis=1) * (b ** 2).sum(axis=1))
    return ic[msk.sum(axis=1) >= 8].dropna()


def nw_t(s: pd.Series, lag: int = 5) -> float:
    x = s.dropna().values
    if len(x) < 30:
        return float("nan")
    e = x - x.mean()
    v = e @ e / len(x)
    for k in range(1, lag + 1):
        v += 2 * (1 - k / (lag + 1)) * (e[k:] @ e[:-k]) / len(x)
    return float(x.mean() / np.sqrt(v / len(x)))


def top_k(P: pd.DataFrame, Y: pd.DataFrame, k=TOPK) -> pd.Series:
    """予想上位 k グループの実際の寄り→引け（市場比・%）の平均"""
    P, Y = P.align(Y, join="inner")
    r = P.where(Y.notna()).rank(axis=1, ascending=False, method="first")
    return Y.where(r <= k).mean(axis=1).dropna()


def summary(P: pd.DataFrame, Y: pd.DataFrame) -> dict:
    ic = rank_ic(P, Y)
    t3 = top_k(P, Y)
    spread = (P.max(axis=1) - P.median(axis=1)).reindex(t3.index)
    strong = t3[spread > spread.quantile(0.8)]
    yr_ic = ic.groupby(ic.index.year).mean()
    yr_t3 = t3.groupby(t3.index.year).mean()
    res = {
        "days": int(len(ic)), "from": str(ic.index.min().date()), "to": str(ic.index.max().date()),
        "ic": float(ic.mean()), "t": nw_t(ic), "ic_pos_years": f"{int((yr_ic > 0).sum())}/{len(yr_ic)}",
        "top3_pp_per_day": float(t3.mean()), "top3_hit": float((t3 > 0).mean()),
        "strong20_top3_pp": float(strong.mean()), "strong20_hit": float((strong > 0).mean()),
        "by_year": {int(y): {"ic": round(float(yr_ic[y]), 4), "top3_pp": round(float(yr_t3.get(y, np.nan)), 4)}
                    for y in yr_ic.index},
    }
    for c in COSTS:
        res[f"top3_ann_net_cost{c:.2f}_pct"] = float((t3.mean() - c) * 245)
    return res


# ---------------------------------------------------------------- 予測
def target_day(d: date | None) -> date:
    d = d or datetime.now(JST).date()
    while is_holiday(d):
        d += timedelta(days=1)
    return d


def forecast(D: date, cache: str | None = None) -> dict:
    O, C, UC, groups, mk, names = load(cache)
    t = pd.Timestamp(D)
    O, C = O[O.index < t], C[C.index < t]  # 当日分（寄り後のデータ）は使わない
    P, stock_oc = panels(O, C, groups, mk)
    dates = O.index.append(pd.DatetimeIndex([t]))
    F = us_features(UC[UC.index < t], dates)
    X = F.drop(columns="us_date")
    x_now = X.loc[[t]].values
    tr = O.index
    res = {"date": D.isoformat(), "generated": datetime.now(JST).isoformat(timespec="minutes"),
           "us_session": str(pd.Timestamp(F.loc[t, "us_date"]).date()),
           "us_moves_pct": {k: round(float(F.loc[t, k]), 2) for k in ["^SOX", "^IXIC", "^GSPC", "JPY=X", "fut_gap"]},
           "target": "寄り→引けの市場比（%）。市場＝日経225銘柄の単純平均",
           "universes": {}}
    since = (t - pd.DateOffset(months=13)).strftime("%Y-%m-01")
    for u, p in P.items():
        Y_oc, Y_gap = p["OC"], p["GAP"]
        pred = pd.Series(_fit_predict(X.loc[tr].values, Y_oc.loc[tr], x_now)).map(lambda a: float(a[0]))
        pgap = pd.Series(_fit_predict(X.loc[tr].values, Y_gap.loc[tr], x_now)).map(lambda a: float(a[0]))
        # 直近の答え合わせ（walk-forward の予測で）
        wf = walk_forward(F.loc[tr], Y_oc.loc[tr], since)
        t3 = top_k(wf, Y_oc)
        rec = t3.iloc[-RECENT:]
        ranks = wf.rank(axis=1, ascending=False)
        grp_hit = {}
        for g in pred.index:
            sel = Y_oc[g].reindex(ranks.index)[ranks[g] <= TOPK].dropna()
            grp_hit[g] = (int((sel > 0).sum()), int(len(sel)))
        spread_hist = (wf.max(axis=1) - wf.median(axis=1))
        spread_now = float(pred.max() - pred.median())
        strength = float((spread_hist < spread_now).mean()) if len(spread_hist) else float("nan")
        top = pred.sort_values(ascending=False)
        rows = []
        for g in top.index[:TOPK]:
            mem = [s for s in groups[u][g] if s in stock_oc and stock_oc[s].loc[tr].notna().sum() >= 250]
            sp = pd.Series(_fit_predict(X.loc[tr].values, stock_oc.loc[tr, mem], x_now)).map(lambda a: float(a[0]))
            sp = sp.sort_values(ascending=False).head(3)
            rows.append({
                "name": g, "pred_oc_pp": round(float(top[g]), 3), "pred_gap_pp": round(float(pgap.get(g, np.nan)), 3),
                "hit_when_top3": f"{grp_hit[g][0]}/{grp_hit[g][1]}",
                "members": [{"code": s.replace(".T", ""), "name": names.get(s, ""), "pred_oc_pp": round(v, 3)}
                            for s, v in sp.items()],
            })
        res["universes"][u] = {
            "top": rows,
            "bottom": [{"name": g, "pred_oc_pp": round(float(top[g]), 3)} for g in top.index[-TOPK:][::-1]],
            "all": {g: round(float(v), 3) for g, v in top.items()},
            "confidence": {
                "recent_days": int(len(rec)), "recent_hit": float((rec > 0).mean()) if len(rec) else None,
                "recent_top3_pp": float(rec.mean()) if len(rec) else None,
                "year_hit": float((t3.iloc[-245:] > 0).mean()) if len(t3) else None,
                "signal_strength_pct": strength,  # 今日の予想の開き（上位−中央）が直近1年の何%点か
            },
        }
    if BT_JSON.exists():
        bt = json.loads(BT_JSON.read_text())
        res["backtest"] = {u: {k: bt[u][k] for k in ["from", "to", "ic", "t", "top3_hit", "top3_pp_per_day"]}
                           for u in ("theme", "sector") if u in bt}
    return res


def mark(hit: float | None) -> str:
    if hit is None or np.isnan(hit):
        return "－"
    return "◎" if hit >= 0.60 else ("○" if hit >= 0.53 else "△")


def build_embed(res: dict) -> dict:
    """Discord の embed（送信はしない）。"""
    D = date.fromisoformat(res["date"])
    us = res["us_moves_pct"]
    fields = []
    for u, label, short in [("theme", "テーマ", "テーマ"), ("sector", "業種（日経225×33業種）", "業種")]:
        x = res["universes"].get(u)
        if not x:
            continue
        cf = x["confidence"]
        lines = []
        for r in x["top"]:
            mem = "・".join(f"{m['name'] or m['code']}" for m in r["members"])
            lines.append(f"**{r['name']}** 寄り後`{r['pred_oc_pp']:+.2f}%` · 寄り`{r['pred_gap_pp']:+.2f}%`"
                         f"（市場比）\n　└ {mem}")
        fields.append({"name": f"🔼 寄り後に強そうな{label}", "value": "\n".join(lines)[:1024], "inline": False})
        fields.append({"name": f"🔽 弱そうな{label}",
                       "value": "、".join(f"{r['name']} `{r['pred_oc_pp']:+.2f}%`" for r in x["bottom"]),
                       "inline": False})
        if cf["recent_hit"] is not None:
            fields.append({"name": f"🎯 信頼度（{short}）",
                           "value": (f"{mark(cf['recent_hit'])} 直近{cf['recent_days']}日で上位3つが市場に勝った日 "
                                     f"{cf['recent_hit']:.0%}（直近1年 {cf['year_hit']:.0%}・長期平均 約55%）"
                                     f" · 今日の予想の開き: 直近1年の上位{(1 - cf['signal_strength_pct']) * 100:.0f}%"),
                           "inline": False})
    fields.append({"name": "⚠️ 使い方",
                   "value": ("前夜の米国から、寄りの後（9:00→15:30）に市場平均より強そうなテーマ。"
                             "2010〜2026年の検証では17年すべてで順位相関がプラスだが、差は1日平均0.1%弱・勝率55%前後と小さい。"
                             "往復0.1%のコストでほぼ消えるので、単独の売買ルールではなく注目先の候補として。"
                             "引け後の情報から数日先の『次に来るテーマ』を当てる力は検証で確認できなかった。"),
                   "inline": False})
    return {
        "title": f"🧭 今日の注目テーマ予想 {D:%m/%d}（{WD[D.weekday()]}）— 寄り後の市場比",
        "description": (f"前夜（米 {res['us_session'][5:].replace('-', '/')}）: SOX {us['^SOX']:+.1f}% · "
                        f"ナスダック {us['^IXIC']:+.1f}% · S&P500 {us['^GSPC']:+.1f}% · ドル円 {us['JPY=X']:+.2f}% · "
                        f"CME日経先物 {us['fut_gap']:+.1f}%（日経終値比）"),
        "color": 0x176B87,
        "fields": fields,
        "footer": {"text": "前夜の米国株・ドル円・CME日経先物でグループ別にRidge回帰（2018年〜・毎回作り直し）· "
                           "検証 research/forecast_report.md"},
    }


# ---------------------------------------------------------------- バックテスト
def backtest(since: str, cache: str | None) -> dict:
    O, C, UC, groups, mk, names = load(cache)
    P, _ = panels(O, C, groups, mk)
    F = us_features(UC, O.index)
    out = {}
    for u, p in P.items():
        wf = walk_forward(F, p["OC"], since)
        out[u] = summary(wf, p["OC"])
        gw = walk_forward(F, p["GAP"], since)
        out[u]["gap_ic"] = float(rank_ic(gw, p["GAP"]).mean())
        out[u]["groups"] = int(p["OC"].shape[1])
    out["note"] = ("walk-forward（毎月作り直し・拡張ウィンドウ・学習は2018年〜）。"
                   "top3_pp_per_day は予想上位3グループの寄り→引け（市場比・%）。コストはヘッジなしの往復。")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="対象日（YYYY-MM-DD）。省略時は今日（休日なら次の営業日）")
    ap.add_argument("--backtest", action="store_true", help="walk-forward 検証")
    ap.add_argument("--since", default="2021-01-01", help="バックテストの開始日")
    ap.add_argument("--cache", help="価格データの保存先（再利用）")
    ap.add_argument("--no-save", action="store_true", help="JSON を保存しない")
    a = ap.parse_args()
    if a.backtest:
        bt = backtest(a.since, a.cache)
        print(json.dumps(bt, ensure_ascii=False, indent=1))
        if not a.no_save:
            BT_JSON.parent.mkdir(parents=True, exist_ok=True)
            BT_JSON.write_text(json.dumps(bt, ensure_ascii=False, indent=1))
        return
    D = target_day(date.fromisoformat(a.date) if a.date else None)
    if not a.date and D != datetime.now(JST).date():
        print(f"本日は休場日のため予測しません（次の営業日 {D}）")
        return
    res = forecast(D, a.cache)
    emb = build_embed(res)
    print(json.dumps(emb, ensure_ascii=False, indent=1))
    if not a.no_save:
        OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
        OUT_JSON.write_text(json.dumps(res, ensure_ascii=False, indent=1))
        print("保存:", OUT_JSON.relative_to(ROOT))
        LOG_DIR.mkdir(parents=True, exist_ok=True)  # 記録運用（答え合わせは forecast_check.py）
        (LOG_DIR / f"{D.isoformat()}.json").write_text(json.dumps(res, ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
