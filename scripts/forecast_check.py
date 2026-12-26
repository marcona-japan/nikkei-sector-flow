"""朝のテーマ予測（rotation_forecast.py）の答え合わせ。記録だけで通知はしない。

平日15:45に、当日朝の予測 data/forecast_log/{日付}.json と実際の寄り→引け（日経225銘柄平均との差）を比べ、
data/forecast_results.csv に1日1行ずつ追記する。
  top3_pp  : 予想上位3グループの実際の寄り→引け市場比の平均（%）
  top3_hit : top3_pp がプラスなら1（市場に勝った）
  ic       : 全グループの予想と実際の順位相関
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import rotation_forecast as rf  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
RES = ROOT / "data" / "forecast_results.csv"
JST = timezone(timedelta(hours=9))


def actual(D: date) -> dict[str, pd.Series]:
    import yfinance as yf
    c = pd.read_csv(rf.CSV, dtype=str)
    th = json.loads(rf.THEMES.read_text())["themes"]
    mk = [x + ".T" for x in c.code]
    groups = {"theme": {k: [x + ".T" for x in v] for k, v in th.items()}, "sector": {}}
    for r in c.itertuples():
        groups["sector"].setdefault(r.sector, []).append(r.code + ".T")
    tk = sorted(set(mk) | {t for v in groups["theme"].values() for t in v})
    d = yf.download(tk, start=D.isoformat(), end=(D + timedelta(days=1)).isoformat(),
                    auto_adjust=True, progress=False, threads=True)
    t = pd.Timestamp(D)
    if t not in d.index:
        raise RuntimeError(f"{D} のデータがまだありません")
    oc = (d["Close"].loc[t] / d["Open"].loc[t] - 1).clip(-0.3, 0.3)
    m = oc[[x for x in mk if x in oc]].mean()
    return {u: pd.Series({k: oc.reindex(v).mean() for k, v in g.items()}).sub(m) * 100 for u, g in groups.items()}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--date", help="YYYY-MM-DD（省略時は今日）")
    a = ap.parse_args()
    D = date.fromisoformat(a.date) if a.date else datetime.now(JST).date()
    f = rf.LOG_DIR / f"{D.isoformat()}.json"
    if not f.exists():
        print(f"{D} の予測記録がないため答え合わせしません")
        return
    pred = json.loads(f.read_text())
    act = actual(D)
    rows = []
    for u, p in pred["universes"].items():
        allp = pd.Series(p["all"])
        y = act[u].reindex(allp.index).dropna()
        top = [r["name"] for r in p["top"]]
        t3 = float(y.reindex(top).mean())
        rows.append({"date": D.isoformat(), "universe": u, "top3": "・".join(top),
                     "top3_pp": round(t3, 3), "top3_hit": int(t3 > 0),
                     "ic": round(float(allp.reindex(y.index).rank().corr(y.rank())), 3),
                     "best_actual": y.idxmax()})
    df = pd.DataFrame(rows)
    if RES.exists():
        old = pd.read_csv(RES, dtype=str)
        old = old[old["date"] != D.isoformat()]
        df = pd.concat([old, df.astype(str)], ignore_index=True)
    df.to_csv(RES, index=False)
    print(df.tail(6).to_string(index=False))
    r = pd.read_csv(RES)
    for u, g in r.groupby("universe"):
        print(f"{u}: {len(g)}日 勝率{g.top3_hit.mean():.0%} 平均{g.top3_pp.mean():+.3f}% IC{g.ic.mean():+.3f}")


if __name__ == "__main__":
    main()
