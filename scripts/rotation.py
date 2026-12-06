"""業種ローテーション（日経225 × 東証33業種）の日次レポート。

ローテーションマップ（bakantoku-theme-rotation-map）と同じ考え方で、引け後に Discord へ送る。
- 5日相対: 直近5営業日の業種リターン（売買代金加重）− 市場（225銘柄の単純平均）。マップの縦軸に相当
- 商いの勢い: 当日の売買代金シェア ÷ 直前5営業日の平均シェア。マップの横軸に相当
- トレンド: 相対強さ線（業種÷市場）の SMA5 と SMA25 の位置関係・当日のクロス

※ 2021〜2026年の検証では、どの指標も5〜20営業日先の順位を当てる力はほぼなかった。
   「次に来る業種」ではなく「いま資金がどこにあるか」の現状報告として使う。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
CSV = ROOT / "data" / "constituents.csv"
JST = timezone(timedelta(hours=9))
SURGE = 1.3  # 商い急増とみなす倍率
MIN_STOCKS = 2  # これ未満の業種は1銘柄の動きになるため対象外


def load() -> tuple[pd.DataFrame, pd.DataFrame, dict[str, list[str]]]:
    import yfinance as yf

    c = pd.read_csv(CSV, dtype=str)
    tick = {r.code + ".T": r.sector for r in c.itertuples()}
    d = yf.download(list(tick), period="6mo", auto_adjust=True, progress=False, threads=True)
    close, vol = d["Close"], d["Volume"]
    close = close.dropna(how="all")
    vol = vol.reindex_like(close)
    groups: dict[str, list[str]] = {}
    for t, s in tick.items():
        if t in close.columns:
            groups.setdefault(s, []).append(t)
    groups = {s: v for s, v in groups.items() if len(v) >= MIN_STOCKS}
    return close, vol, groups


def compute(close: pd.DataFrame, vol: pd.DataFrame, groups: dict[str, list[str]]) -> pd.DataFrame:
    ret = close.pct_change(fill_method=None).clip(-0.5, 0.5)
    tv = (close * vol).fillna(0)
    mkt = ret.mean(axis=1)

    sec_ret = pd.DataFrame({s: ret[v].mean(axis=1) for s, v in groups.items()})
    sec_tv = pd.DataFrame({s: tv[v].sum(axis=1) for s, v in groups.items()})
    rs = (1 + sec_ret.sub(mkt, axis=0).fillna(0)).cumprod()  # 相対強さ線
    share = sec_tv.div(sec_tv.sum(axis=1), axis=0)

    # 5日相対（売買代金加重）
    r5 = (1 + ret.fillna(0)).rolling(5).apply(np.prod, raw=True) - 1
    tv5 = tv.rolling(5).sum()
    m5 = r5.mean(axis=1)
    rel5 = pd.DataFrame({
        s: (r5[v] * tv5[v]).sum(axis=1) / tv5[v].sum(axis=1).replace(0, np.nan) for s, v in groups.items()
    }).sub(m5, axis=0) * 100

    surge = share / share.shift(1).rolling(5).mean()
    sma5, sma25 = rs.rolling(5).mean(), rs.rolling(25).mean()
    up = sma5 > sma25
    cross = up.astype(int).diff()  # +1=ゴールデンクロス / -1=デッドクロス

    rank = rel5.rank(axis=1, ascending=False)
    t = rel5.index[-1]
    out = pd.DataFrame({
        "rel5": rel5.loc[t],
        "rank": rank.loc[t],
        "rank_prev": rank.iloc[-2],
        "rank_5ago": rank.iloc[-6],
        "surge": surge.loc[t],
        "turn": sec_tv.loc[t] / 1e8,
        "up": up.loc[t],
        "cross": cross.loc[t],
        "n": pd.Series({s: len(v) for s, v in groups.items()}),
    })
    out.attrs["date"] = t
    return out.sort_values("rank")


def arrow(r: pd.Series) -> str:
    d = int(r["rank_prev"] - r["rank"]) if pd.notna(r["rank_prev"]) else 0
    return f"↑{d}" if d > 0 else (f"↓{-d}" if d < 0 else "→")


def line(s: str, r: pd.Series) -> str:
    trend = "上向き" if r["up"] else "下向き"
    return f"**{s}** `{r['rel5']:+.2f}pp` 順位{int(r['rank'])}({arrow(r)}) · 相対トレンド{trend}"


def message(df: pd.DataFrame) -> tuple[dict, str]:
    t = df.attrs["date"]
    top, bot = df.head(3), df.tail(3).iloc[::-1]
    fields = [
        {"name": "🔺 5日相対 上位", "value": "\n".join(line(s, r) for s, r in top.iterrows()), "inline": False},
        {"name": "🔻 5日相対 下位", "value": "\n".join(line(s, r) for s, r in bot.iterrows()), "inline": False},
    ]
    sg = df[df["surge"] >= SURGE].sort_values("surge", ascending=False).head(5)
    fields.append({
        "name": f"💰 商い急増（売買代金シェアが前5日平均の{SURGE}倍以上）",
        "value": "\n".join(f"**{s}** ×{r['surge']:.2f} · {r['turn']:,.0f}億円 · 5日相対{r['rel5']:+.2f}pp"
                           for s, r in sg.iterrows()) or "なし",
        "inline": False,
    })
    gc = [s for s, r in df.iterrows() if r["cross"] == 1]
    dc = [s for s, r in df.iterrows() if r["cross"] == -1]
    fields.append({
        "name": "🔁 相対強さのSMA5×SMA25 クロス（本日）",
        "value": (f"上抜け: {'、'.join(gc) or 'なし'}\n下抜け: {'、'.join(dc) or 'なし'}"),
        "inline": False,
    })
    climb = df[(df["rank_5ago"] - df["rank"]) >= 8].sort_values("rel5", ascending=False).head(3)
    if len(climb):
        fields.append({
            "name": "📈 5日前から順位を大きく上げた業種",
            "value": "\n".join(f"**{s}** {int(r['rank_5ago'])}位→{int(r['rank'])}位" for s, r in climb.iterrows()),
            "inline": False,
        })
    emb = {
        "title": f"🧭 業種ローテーション {t:%m/%d}（日経225×33業種）",
        "description": "マップの縦軸＝5日相対、横軸＝商いの勢い。**現状把握用**です（検証では先行予測力なし）。",
        "color": 0x176B87,
        "fields": fields,
        "footer": {"text": f"対象{len(df)}業種（{MIN_STOCKS}銘柄以上）· 5日相対は売買代金加重−225銘柄平均"},
    }
    content = (f"ローテーション {t:%m/%d}｜上位 {'・'.join(top.index)}｜下位 {'・'.join(bot.index)}")
    return emb, content


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", choices=["on", "off"], default="on")
    ap.add_argument("--test", action="store_true", help="日付の確認をせず今すぐ送る（タイトルに【テスト】）")
    a = ap.parse_args()

    now = datetime.now(JST)
    close, vol, groups = load()
    df = compute(close, vol, groups)
    last = df.attrs["date"].date()
    if last != now.date() and not a.test:
        print(f"本日({now.date()})のデータがないため送信しません（休場日の可能性・最新{last}）")
        return
    emb, content = message(df)
    if a.test:
        emb["title"] = "【テスト】" + emb["title"]
    print(json.dumps(emb, ensure_ascii=False, indent=1))
    if a.notify == "on":
        notify.send([emb], "業種ローテーション", "market", content=content)


if __name__ == "__main__":
    main()
