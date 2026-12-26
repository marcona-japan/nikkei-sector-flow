"""225エージェント：日経225先物の方向感を、根拠つきで #日経225 に送る（平日）。

- 朝 08:35（--mode am）… 日中（寄り→大引け）の方向。前夜のCME日経先物が前日の日経平均終値から
  ±0.8%以上離れていれば、その向きに日中も続きやすい（2024〜2026年の検証で的中57〜67%）。
  それ未満は「様子見」。あわせて前夜の夜間の判断を答え合わせする。
- 夕 16:45（--mode pm）… 夜間（大引け→翌朝のCME終値）の方向。日中に±1.5%以上動いた日は
  夜間に戻しやすい傾向がある（的中55〜61%、弱め）。それ未満は「様子見」。
  あわせて当日の日中の判断を答え合わせし、セクター資金移動の流入・流出上位を添える。

判断と結果は data/agent225/YYYY-MM-DD.json に残し、直近20回の的中率を毎回表示する。
ルールを変えるときは、過去データで前半・後半とも効くことを確かめてから。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LOG = ROOT / "data" / "agent225"
SECTOR = ROOT / "docs" / "data"
JST = timezone(timedelta(hours=9))
AM_TH = 0.8   # 朝：CMEの乖離（%）
PM_TH = 1.5   # 夕：日中の値幅（%）
RECENT = 20
WD = "月火水木金土日"


def is_holiday(d: date) -> bool:
    if d.weekday() >= 5:
        return True
    try:
        import jpholiday
        return jpholiday.is_holiday(d) or (d.month == 12 and d.day == 31) or (d.month == 1 and d.day <= 3)
    except Exception:  # noqa: BLE001
        return False


def fetch():
    import yfinance as yf
    t = ["^N225", "NIY=F", "NQ=F", "^SOX", "JPY=X", "^VIX"]
    d = yf.download(t, period="15d", interval="1d", progress=False, auto_adjust=False, threads=True)
    return d["Open"], d["Close"]


def n225_daily(O, C):
    """日経平均の日足（始値・終値）。Yahooの日足は当日の終値が欠けることがあるので、5分足で補う。"""
    import pandas as pd
    import yfinance as yf
    df = pd.DataFrame({"o": O["^N225"], "c": C["^N225"]})
    df.index = df.index.strftime("%Y-%m-%d")
    try:
        m = yf.Ticker("^N225").history(period="5d", interval="5m")
        if len(m):
            m.index = m.index.tz_convert("Asia/Tokyo")
            g = m.groupby(m.index.strftime("%Y-%m-%d"))
            intr = pd.DataFrame({"o": g["Open"].first(), "c": g["Close"].last()})
            df = df.combine_first(intr)
            df["c"] = df["c"].fillna(intr["c"])
            df["o"] = df["o"].fillna(intr["o"])
    except Exception as e:  # noqa: BLE001
        print("5分足の取得に失敗:", e)
    return df.dropna()


def chg(s) -> float | None:
    s = s.dropna()
    return float((s.iloc[-1] / s.iloc[-2] - 1) * 100) if len(s) >= 2 else None


def load(d: date) -> dict:
    f = LOG / f"{d.isoformat()}.json"
    return json.loads(f.read_text()) if f.exists() else {}


def save(d: date, j: dict) -> None:
    LOG.mkdir(parents=True, exist_ok=True)
    (LOG / f"{d.isoformat()}.json").write_text(json.dumps(j, ensure_ascii=False, indent=1))


def prev_log(today: date) -> tuple[date, dict] | None:
    for f in sorted(LOG.glob("*.json"))[::-1]:
        d = date.fromisoformat(f.stem)
        if d < today:
            return d, json.loads(f.read_text())
    return None


def accuracy() -> str:
    res = []
    for f in sorted(LOG.glob("*.json"))[::-1]:
        j = json.loads(f.read_text())
        for k in ("night", "day"):
            r = j.get(k, {}).get("hit")
            if r is not None:
                res.append(r)
        if len(res) >= RECENT:
            break
    if not res:
        return "まだ記録なし（様子見の回は数えない）"
    return f"直近{len(res)}回 {sum(res)}勝{len(res) - sum(res)}敗（的中率{sum(res) / len(res) * 100:.0f}%）"


def call(x: float | None, th: float, follow: bool) -> str:
    if x is None or abs(x) < th:
        return "様子見"
    up = x > 0 if follow else x < 0
    return "上" if up else "下"


def fmt(v: float | None, unit: str = "%") -> str:
    return "—" if v is None else f"{v:+.2f}{unit}"


def score(pred: str, move: float) -> int | None:
    if pred == "様子見":
        return None
    return int((move > 0) == (pred == "上"))


def sector_flow(today: date) -> str | None:
    f = SECTOR / f"{today.isoformat()}.json"
    if not f.exists():
        return None
    j = json.loads(f.read_text())
    tot = j.get("day_total") or 0
    if not tot:
        return None
    rows = []
    for s in j.get("sectors", []):
        share = sum(s.get("values", [])) / tot * 100
        rows.append((share - s.get("base", 0), s["name"]))
    rows.sort()
    top = "・".join(n for _, n in rows[::-1][:3])
    low = "・".join(n for _, n in rows[:3])
    return f"流入 {top}\n流出 {low}"


def run_am(today: date, O, C, notify_on: bool) -> None:
    n225 = n225_daily(O, C)
    n225 = n225[n225.index < str(today)]
    cme = C["NIY=F"].dropna()
    base = float(n225["c"].iloc[-1])
    gap = (float(cme.iloc[-1]) / base - 1) * 100
    pred = call(gap, AM_TH, follow=True)

    # 前夜の夜間の答え合わせ（前日16:45の判断 vs 前日終値→今朝のCME）
    check = ""
    p = prev_log(today)
    if p:
        pd_, pj = p
        night = pj.get("night")
        if night and night.get("hit") is None and "pred" in night:
            move = gap  # 前日終値→今朝のCME
            night.update(move=round(move, 2), hit=score(night["pred"], move))
            save(pd_, pj)
            mark = {1: "的中", 0: "外れ", None: "記録なし（様子見）"}[night["hit"]]
            check = f"前夜の判断「{night['pred']}」→ 夜間 {fmt(move)}：{mark}"

    j = load(today)
    j["day"] = {"pred": pred, "cme_gap": round(gap, 2), "base": base}
    save(today, j)

    reason = {
        "上": f"前夜のCMEが前日終値より{gap:+.2f}%高い。乖離が{AM_TH}%以上の日は日中も同じ向きに続きやすい",
        "下": f"前夜のCMEが前日終値より{gap:+.2f}%安い。乖離が{AM_TH}%以上の日は日中も同じ向きに続きやすい",
        "様子見": f"前夜のCMEの乖離は{gap:+.2f}%で、型（±{AM_TH}%以上）に当たらない",
    }[pred]
    emb = {
        "title": f"225エージェント（朝）{today:%m/%d}（{WD[today.weekday()]}）日中：{pred}",
        "description": reason,
        "color": {"上": 0x2E9E5B, "下": 0xD03B3B, "様子見": 0x888888}[pred],
        "fields": [
            {"name": "前夜の材料", "inline": False, "value":
                f"CME日経先物 {cme.iloc[-1]:,.0f}（前日終値比 {gap:+.2f}%）\n"
                f"ナスダック100先物 {fmt(chg(C['NQ=F']))}／SOX {fmt(chg(C['^SOX']))}\n"
                f"ドル円 {fmt(chg(C['JPY=X']))}／VIX {fmt(chg(C['^VIX']))}"},
            {"name": "成績", "value": accuracy(), "inline": False},
        ],
        "footer": {"text": "日中＝寄り→大引け。過去の傾向による参考で、売買の判断はご自身で。"},
    }
    if check:
        emb["fields"].insert(1, {"name": "答え合わせ", "value": check, "inline": False})
    print(json.dumps(emb, ensure_ascii=False, indent=1))
    if notify_on:
        notify.send([emb], "225エージェント", "n225,market", content=f"日経225 日中：{pred}")


def run_pm(today: date, O, C, notify_on: bool) -> None:
    n225 = n225_daily(O, C)
    t = str(today)
    if t not in n225.index:
        raise SystemExit(f"{today} の日経平均がまだ取れません（休場日か取得前）")
    op, cl = float(n225.loc[t, "o"]), float(n225.loc[t, "c"])
    day = (cl / op - 1) * 100
    pred = call(day, PM_TH, follow=False)

    j = load(today)
    check = ""
    if "day" in j and j["day"].get("hit") is None:
        j["day"].update(move=round(day, 2), hit=score(j["day"]["pred"], day))
        mark = {1: "的中", 0: "外れ", None: "記録なし（様子見）"}[j["day"]["hit"]]
        check = f"朝の判断「{j['day']['pred']}」→ 日中 {fmt(day)}：{mark}"
    j["night"] = {"pred": pred, "day_move": round(day, 2), "close": cl}
    save(today, j)

    reason = {
        "上": f"日中に{day:+.2f}%下げた。±{PM_TH}%以上動いた日は夜間に戻しやすい（弱めの傾向）",
        "下": f"日中に{day:+.2f}%上げた。±{PM_TH}%以上動いた日は夜間に戻しやすい（弱めの傾向）",
        "様子見": f"日中の値幅は{day:+.2f}%で、型（±{PM_TH}%以上）に当たらない",
    }[pred]
    fields = [{"name": "日中の結果", "inline": False,
               "value": f"日経平均 始値 {op:,.0f} → 終値 {cl:,.0f}（{day:+.2f}%）"}]
    if check:
        fields.append({"name": "答え合わせ", "value": check, "inline": False})
    sf = sector_flow(today)
    if sf:
        fields.append({"name": "セクター資金移動（20日平均シェア比）", "value": sf, "inline": False})
    fields.append({"name": "成績", "value": accuracy(), "inline": False})
    emb = {
        "title": f"225エージェント（夕）{today:%m/%d}（{WD[today.weekday()]}）夜間：{pred}",
        "description": reason,
        "color": {"上": 0x2E9E5B, "下": 0xD03B3B, "様子見": 0x888888}[pred],
        "fields": fields,
        "footer": {"text": "夜間＝大引け→翌朝のCME終値。過去の傾向による参考で、売買の判断はご自身で。"},
    }
    print(json.dumps(emb, ensure_ascii=False, indent=1))
    if notify_on:
        notify.send([emb], "225エージェント", "n225,market", content=f"日経225 夜間：{pred}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["am", "pm"], required=True)
    ap.add_argument("--notify", choices=["on", "off"], default="off")
    ap.add_argument("--date", help="YYYY-MM-DD（テスト用）")
    a = ap.parse_args()
    today = date.fromisoformat(a.date) if a.date else datetime.now(JST).date()
    if is_holiday(today):
        print(f"{today} は休場日のため送信しません")
        return
    O, C = fetch()
    (run_am if a.mode == "am" else run_pm)(today, O, C, a.notify == "on")


if __name__ == "__main__":
    main()
