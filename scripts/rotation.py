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


def group_map(by: str, c: pd.DataFrame) -> dict[str, list[str]]:
    if by == "theme":
        themes = json.loads(THEMES.read_text())["themes"]
        return {name: [x + ".T" for x in codes] for name, codes in themes.items()}
    raw: dict[str, list[str]] = {}
    for r in c.itertuples():
        raw.setdefault(r.sector, []).append(r.code + ".T")
    return raw


def load(by: str, extra: list[str] | None = None) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, list[str]], list[str]]:
    """株価・出来高と、グループ（テーマ or 業種）→銘柄の対応、市場平均に使う日経225銘柄を返す"""
    import yfinance as yf

    c = pd.read_csv(CSV, dtype=str)
    market = [x + ".T" for x in c.code]
    raw = group_map(by, c)
    allg = {t for v in raw.values() for t in v} | set(extra or [])
    tickers = sorted(set(market) | allg)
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


# ---------------------------------------------------------------- ページ用データ（docs/data/rotation.json）
PAGE_JSON = ROOT / "docs" / "data" / "rotation.json"
TRAIL = 6  # 軌跡に使う営業日数（当日を含む）


def stock_names() -> dict[str, str]:
    names = {}
    try:
        c = pd.read_csv(CSV, dtype=str)
        names.update(dict(zip(c.code, c.name)))
    except Exception:  # noqa: BLE001
        pass
    try:
        import constituents
        x = constituents.fetch_jpx_all()
        names.update({str(k).strip().upper(): str(v).strip() for k, v in zip(x["コード"], x["銘柄名"])})
    except Exception as e:  # noqa: BLE001
        print("銘柄名の取得に失敗（コードのみ表示）:", e)
    return names


def page_block(close: pd.DataFrame, vol: pd.DataFrame, groups: dict[str, list[str]], market: list[str],
               names: dict[str, str]) -> dict:
    ret = close.pct_change(fill_method=None).clip(-0.5, 0.5)
    tv = (close * vol).fillna(0)
    sec_ret = pd.DataFrame({s: ret[v].mean(axis=1) for s, v in groups.items()})
    sec_tv = pd.DataFrame({s: tv[v].sum(axis=1) for s, v in groups.items()})
    mkt = ret[market].mean(axis=1)
    rs = (1 + sec_ret.sub(mkt, axis=0).fillna(0)).cumprod()
    share = sec_tv.div(sec_tv.sum(axis=1), axis=0)
    r5 = (1 + ret.fillna(0)).rolling(5).apply(np.prod, raw=True) - 1
    tv5 = tv.rolling(5).sum()
    m5 = r5[market].mean(axis=1)
    rel5 = pd.DataFrame({
        s: (r5[v] * tv5[v]).sum(axis=1) / tv5[v].sum(axis=1).replace(0, np.nan) for s, v in groups.items()
    }).sub(m5, axis=0) * 100
    surge = share / share.shift(1).rolling(5).mean()
    sma5, sma25 = rs.rolling(5).mean(), rs.rolling(25).mean()
    up = sma5 > sma25
    cross = up.astype(int).diff()
    rank = rel5.rank(axis=1, ascending=False)
    idx = rel5.index[-TRAIL:]
    t = idx[-1]
    r1 = ret.loc[t]
    out = []
    for s, v in groups.items():
        mem = []
        for tk in v:
            code = tk[:-2]
            a, b = r5.loc[t, tk], r1.get(tk)
            mem.append([code, names.get(code, code),
                        None if pd.isna(a) else round(float(a) * 100, 2),
                        None if b is None or pd.isna(b) else round(float(b) * 100, 2),
                        round(float(tv.loc[t, tk]) / 1e8, 1)])
        mem.sort(key=lambda m: -(m[2] if m[2] is not None else -1e9))
        fin = lambda x: None if pd.isna(x) else round(float(x), 3)  # noqa: E731
        out.append({
            "name": s, "n": len(v),
            "rel5": fin(rel5.loc[t, s]), "surge": fin(surge.loc[t, s]),
            "rank": int(rank.loc[t, s]) if pd.notna(rank.loc[t, s]) else None,
            "rank_prev": int(rank.iloc[-2][s]) if pd.notna(rank.iloc[-2][s]) else None,
            "turn": round(float(sec_tv.loc[t, s]) / 1e8, 1),
            "share": fin(share.loc[t, s] * 100),
            "ret1": fin(sec_ret.loc[t, s] * 100),
            "up": bool(up.loc[t, s]), "cross": int(cross.loc[t, s]) if pd.notna(cross.loc[t, s]) else 0,
            "trail": [[d.strftime("%m/%d"), fin(rel5.loc[d, s]), fin(surge.loc[d, s])] for d in idx],
            "members": mem,
        })
    out.sort(key=lambda g: g["rank"] or 999)
    return {"date": t.strftime("%Y-%m-%d"), "groups": out}


def save_page() -> None:
    """テーマ別・業種別の両方をページ用に保存（株価は1回だけ取得）"""
    c = pd.read_csv(CSV, dtype=str)
    close, vol, theme_groups, market = load("theme")
    have = set(close.columns)
    sec = {s: [t for t in v if t in have] for s, v in group_map("sector", c).items()}
    sec = {s: v for s, v in sec.items() if len(v) >= MIN_STOCKS}
    names = stock_names()
    data = {
        "updated": datetime.now(JST).strftime("%Y-%m-%d %H:%M"),
        "surge_line": SURGE,
        "theme": page_block(close, vol, theme_groups, market, names),
        "sector": page_block(close, vol, sec, market, names),
    }
    PAGE_JSON.parent.mkdir(parents=True, exist_ok=True)
    PAGE_JSON.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")))
    print(f"ページ用データを保存: {PAGE_JSON.relative_to(ROOT)}（{data['theme']['date']}）")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", choices=["on", "off"], default="on")
    ap.add_argument("--by", choices=["theme", "sector"], default="theme", help="テーマ別（既定）か日経225×33業種か")
    ap.add_argument("--test", action="store_true", help="日付の確認をせず今すぐ送る（タイトルに【テスト】）")
    ap.add_argument("--page-only", action="store_true", help="通知せずページ用データだけ作る")
    a = ap.parse_args()
    if a.page_only:
        save_page()
        return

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
    if a.by == "theme":
        try:
            save_page()
        except Exception as e:  # noqa: BLE001
            print("ページ用データの保存に失敗:", e)


if __name__ == "__main__":
    main()
