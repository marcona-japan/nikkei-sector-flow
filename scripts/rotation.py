"""テーマ／業種ローテーションの日次レポート（既定はテーマ別、--by sector で日経225×東証33業種）。

ローテーションマップ（bakantoku-theme-rotation-map）と同じ考え方で、引け後に Discord へ送る。
- テーマの銘柄リストは data/themes.json（自前で作成・編集可）
- 5日相対: 直近5営業日のグループリターン（売買代金加重）− 市場（日経225銘柄の単純平均）。マップの縦軸に相当
- 商いの勢い: 当日の売買代金シェア ÷ 直前5営業日の平均シェア。マップの横軸に相当
- トレンド: 相対強さ線（グループ÷市場）の SMA5 と SMA25 の位置関係・当日のクロス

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
THEMES = ROOT / "data" / "themes.json"
JST = timezone(timedelta(hours=9))
SURGE = 1.3  # 商い急増とみなす倍率
MIN_STOCKS = 2  # これ未満のグループは1銘柄の動きになるため対象外


def load(by: str) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, list[str]], list[str]]:
    """株価・出来高と、グループ（テーマ or 業種）→銘柄の対応、市場平均に使う日経225銘柄を返す"""
    import yfinance as yf

    c = pd.read_csv(CSV, dtype=str)
    market = [x + ".T" for x in c.code]
    if by == "theme":
        themes = json.loads(THEMES.read_text())["themes"]
        raw = {name: [x + ".T" for x in codes] for name, codes in themes.items()}
    else:
        raw = {}
        for r in c.itertuples():
            raw.setdefault(r.sector, []).append(r.code + ".T")
    tickers = sorted(set(market) | {t for v in raw.values() for t in v})
    d = yf.download(tickers, period="6mo", auto_adjust=True, progress=False, threads=True)
    close = d["Close"].dropna(how="all")
    vol = d["Volume"].reindex_like(close)
    have = {t for t in close.columns if close[t].notna().any()}
    groups = {s: [t for t in v if t in have] for s, v in raw.items()}
    missing = sorted({t for v in raw.values() for t in v} - have)
    if missing:
        print("データが取れなかった銘柄:", ", ".join(missing))
    groups = {s: v for s, v in groups.items() if len(v) >= MIN_STOCKS}
    return close, vol, groups, [t for t in market if t in have]


def compute(close: pd.DataFrame, vol: pd.DataFrame, groups: dict[str, list[str]], market: list[str]) -> pd.DataFrame:
    ret = close.pct_change(fill_method=None).clip(-0.5, 0.5)
    tv = (close * vol).fillna(0)
    mkt = ret[market].mean(axis=1)

    sec_ret = pd.DataFrame({s: ret[v].mean(axis=1) for s, v in groups.items()})
    sec_tv = pd.DataFrame({s: tv[v].sum(axis=1) for s, v in groups.items()})
    rs = (1 + sec_ret.sub(mkt, axis=0).fillna(0)).cumprod()  # 相対強さ線
    share = sec_tv.div(sec_tv.sum(axis=1), axis=0)

    # 5日相対（売買代金加重）
    r5 = (1 + ret.fillna(0)).rolling(5).apply(np.prod, raw=True) - 1
    tv5 = tv.rolling(5).sum()
    m5 = r5[market].mean(axis=1)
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


def message(df: pd.DataFrame, by: str) -> tuple[dict, str]:
    t = df.attrs["date"]
    unit = "テーマ" if by == "theme" else "業種"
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
    climb = df[(df["rank_5ago"] - df["rank"]) >= max(4, len(df) // 4)].sort_values("rel5", ascending=False).head(3)
    if len(climb):
        fields.append({
            "name": f"📈 5日前から順位を大きく上げた{unit}",
            "value": "\n".join(f"**{s}** {int(r['rank_5ago'])}位→{int(r['rank'])}位" for s, r in climb.iterrows()),
            "inline": False,
        })
    emb = {
        "title": f"🧭 {unit}ローテーション {t:%m/%d}" + ("（自前テーマ）" if by == "theme" else "（日経225×33業種）"),
        "description": "マップの縦軸＝5日相対、横軸＝商いの勢い。**現状把握用**です（検証では先行予測力なし）。",
        "color": 0x176B87,
        "fields": fields,
        "footer": {"text": f"対象{len(df)}{unit}（{MIN_STOCKS}銘柄以上）· 5日相対は売買代金加重−日経225銘柄平均" + (" · 銘柄リストは data/themes.json" if by == "theme" else "")},
    }
    content = (f"{unit}ローテーション {t:%m/%d}｜上位 {'・'.join(top.index)}｜下位 {'・'.join(bot.index)}")
    return emb, content


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", choices=["on", "off"], default="on")
    ap.add_argument("--by", choices=["theme", "sector"], default="theme", help="テーマ別（既定）か日経225×33業種か")
    ap.add_argument("--test", action="store_true", help="日付の確認をせず今すぐ送る（タイトルに【テスト】）")
    a = ap.parse_args()

    now = datetime.now(JST)
    close, vol, groups, market = load(a.by)
    df = compute(close, vol, groups, market)
    last = df.attrs["date"].date()
    if last != now.date() and not a.test:
        print(f"本日({now.date()})のデータがないため送信しません（休場日の可能性・最新{last}）")
        return
    emb, content = message(df, a.by)
    if a.test:
        emb["title"] = "【テスト】" + emb["title"]
    embeds = [emb]
    if a.by == "theme":
        try:  # 日経225の地図（方向・押し安値/戻り高値・指数の中身）を同じメッセージに付ける
            import nikkei_map
            m = nikkei_map.embed()
            if a.test:
                m["title"] = "【テスト】" + m["title"]
            embeds.append(m)
        except Exception as e:  # noqa: BLE001
            print("日経225の地図の作成に失敗:", e)
    print(json.dumps(embeds, ensure_ascii=False, indent=1))
    if a.notify == "on":
        notify.send(embeds, "ローテーション", "n225,market", content=content)


if __name__ == "__main__":
    main()
