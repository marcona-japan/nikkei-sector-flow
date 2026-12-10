"""日経225の「地図」— 方向（ダウ理論）・押し安値/戻り高値・指数の中身。

バカントク流の「まず方向を決める」「押し安値を割ったら見立てを考え直す」「指数の中身を見る」を
引け後の通知に載せる。rotation.py（16:50）から embed() を呼ぶ。単独でも実行できる。

- 方向: 週足・日足・1時間足それぞれで山と谷（前後 k 本で最も高い/安い足）を確定させ、
  直近2つの山と谷がどちらも切り上げ＝上向き、どちらも切り下げ＝下向き、それ以外＝はっきりしない。
  上向きでも終値が直近の谷（押し安値）を割れば「はっきりしない」に格下げ（下向きも同様）。
- 中身: 日経225構成銘柄の値上がり比率、東証33業種のうち上がった業種の数、
  日経平均（値がさ株の影響が大きい）と225銘柄の単純平均の差＝一部の主力株頼みかどうか。
※ 2005〜2026年の検証では、方向の判定そのものに先の上げ下げを当てる力はない。
   売買の向きを決めるためではなく、見立てを変える価格（押し安値・戻り高値）を確認する地図として使う。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
CSV = ROOT / "data" / "constituents.csv"
FRAMES = [("週足", "W", 3), ("日足", "D", 5), ("1時間足", "H", 5)]


def swings(df: pd.DataFrame, k: int) -> tuple[list[tuple], list[tuple]]:
    """確定した山・谷（前後 k 本で最高値/最安値）。最新 k 本はまだ確定しない"""
    h, lo = df["High"].values, df["Low"].values
    highs, lows = [], []
    for j in range(k, len(df) - k):
        if h[j] == h[j - k:j + k + 1].max():
            highs.append((df.index[j], float(h[j])))
        if lo[j] == lo[j - k:j + k + 1].min():
            lows.append((df.index[j], float(lo[j])))
    return highs, lows


def state(df: pd.DataFrame, k: int) -> dict:
    highs, lows = swings(df, k)
    c = float(df["Close"].iloc[-1])
    out = {"close": c, "label": "判定不能", "pivot": None, "pivot_name": "", "hi": highs[-2:], "lo": lows[-2:]}
    if len(highs) < 2 or len(lows) < 2:
        return out
    up = highs[-1][1] > highs[-2][1] and lows[-1][1] > lows[-2][1]
    dn = highs[-1][1] < highs[-2][1] and lows[-1][1] < lows[-2][1]
    if up and c < lows[-1][1]:
        up, out["broken"] = False, f"押し安値 {lows[-1][1]:,.0f} を割れ"
    if dn and c > highs[-1][1]:
        dn, out["broken"] = False, f"戻り高値 {highs[-1][1]:,.0f} を上抜け"
    if up:
        out.update(label="上向き", pivot=lows[-1][1], pivot_name="押し安値（割れたら見立て変更）")
    elif dn:
        out.update(label="下向き", pivot=highs[-1][1], pivot_name="戻り高値（超えたら見立て変更）")
    else:
        out.update(label="はっきりしない", pivot=None)
    return out


def load():
    import yfinance as yf

    d = yf.download("^N225", period="3y", interval="1d", auto_adjust=False, progress=False)
    d.columns = d.columns.get_level_values(0)
    d = d.dropna()
    w = d.resample("W-FRI").agg({"Open": "first", "High": "max", "Low": "min", "Close": "last"}).dropna()
    h = yf.download("^N225", period="60d", interval="1h", auto_adjust=False, progress=False)
    h.columns = h.columns.get_level_values(0)
    h = h.dropna()
    return {"W": w, "D": d, "H": h}


def breadth() -> dict:
    import yfinance as yf

    c = pd.read_csv(CSV, dtype=str)
    tick = [x + ".T" for x in c.code]
    px = yf.download(tick, period="10d", auto_adjust=False, progress=False, threads=True)["Close"].dropna(how="all")
    r = px.pct_change(fill_method=None).iloc[-1].dropna()
    sec = dict(zip(c.code + ".T", c.sector))
    s = r.groupby(r.index.map(sec)).mean()
    return {"date": px.index[-1], "adv": float((r > 0).mean()), "eq": float(r.mean() * 100),
            "sec_up": int((s > 0).sum()), "sec_n": int(len(s))}


def fmt_frame(name: str, s: dict) -> str:
    icon = {"上向き": "🟢", "下向き": "🔴", "はっきりしない": "⚪"}.get(s["label"], "⚪")
    line = f"{icon} **{name}：{s['label']}**"
    if s.get("broken"):
        line += f"（{s['broken']}）"
    if s["pivot"]:
        dist = (s["close"] / s["pivot"] - 1) * 100
        line += f" · {s['pivot_name']} **{s['pivot']:,.0f}**（現在値から{dist:+.1f}%）"
    elif s["hi"] and s["lo"]:
        line += f" · 直近の山 {s['hi'][-1][1]:,.0f} / 谷 {s['lo'][-1][1]:,.0f}"
    return line


def embed() -> dict:
    data = load()
    lines = [fmt_frame(n, state(data[key], k)) for n, key, k in FRAMES]
    d = data["D"]
    close, prev = float(d["Close"].iloc[-1]), float(d["Close"].iloc[-2])
    n225 = (close / prev - 1) * 100
    fields = [{"name": "🧭 方向（山と谷の切り上げ・切り下げ）", "value": "\n".join(lines), "inline": False}]
    try:
        b = breadth()
        gap = n225 - b["eq"]
        tilt = ("一部の値がさ株が指数を押し上げ" if gap >= 0.7 else
                "一部の値がさ株が指数を押し下げ" if gap <= -0.7 else "指数と全体の動きはほぼ同じ")
        fields.append({
            "name": "🔍 指数の中身",
            "value": (f"日経平均 {n225:+.2f}% / 225銘柄の単純平均 {b['eq']:+.2f}% → {tilt}\n"
                      f"値上がり銘柄 {b['adv']:.0%} · 上がった業種 {b['sec_up']}/{b['sec_n']}"),
            "inline": False,
        })
    except Exception as e:  # noqa: BLE001
        print("指数の中身の取得に失敗:", e)
    hi60 = float(d["High"].iloc[-60:].max())
    body = (float(d["Close"].iloc[-1]) / float(d["Open"].iloc[-1]) - 1) * 100
    if close >= hi60 * 0.97 and body <= -1.5:
        fields.append({"name": "⚠️ 高値圏の大きな陰線", "value": f"60日高値 {hi60:,.0f} の近くで、寄り→引け {body:+.1f}%。"
                       "短期の資金が抜け始めている可能性。利確・建玉の整理を検討する場面", "inline": False})
    return {
        "title": f"🗺️ 日経225の地図 {d.index[-1]:%m/%d} — 終値 {close:,.0f}（{n225:+.2f}%）",
        "description": "方向の判定は先を当てる指標ではありません（2005〜2026年で検証）。見立てを変える価格の確認用です。",
        "color": 0x34495E,
        "fields": fields,
        "footer": {"text": "山と谷: 週足は前後3本、日足・1時間足は前後5本で最高値/最安値の足 · 日経平均（現物）ベース"},
    }


if __name__ == "__main__":
    e = embed()
    print(json.dumps(e, ensure_ascii=False, indent=1))
    if "--notify" in sys.argv:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import notify
        notify.send([e], "日経225の地図", "n225,market")
