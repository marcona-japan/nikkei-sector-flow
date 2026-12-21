"""朝のテーマ別「寄り付きの目安」（平日7:45）。

前夜の米国株（SOX・S&P500・ソフトウェアIGV・銅鉱山COPX・ヘルスケアXLV）、ドル円、
CME日経先物の終値をもとに、各テーマ（data/themes.json）が高く／安く始まりそうかを推定して Discord へ送る。

- 推定: テーマの寄り付きギャップ（始値÷前日終値）を、上の指標の前夜変化で重回帰（直近約2年・毎朝作り直す）
- 2026年分の検証では、多くのテーマで寄りの方向が7〜8割一致（コンテンツ・ゲームは低い）
- 「寄り後」: 推定ギャップとその日の寄り→引けの相関。マイナスなら、高く寄っても押し戻されやすい
※ 寄り付きの値段の目安であり、寄りで買えば儲かるという予測ではない。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
JST = timezone(timedelta(hours=9))
CSV = ROOT / "data" / "constituents.csv"
THEMES = ROOT / "data" / "themes.json"
LOG = ROOT / "data" / "morning_theme"  # 日ごとの予想と答え合わせ（morning_check.py が実績を追記）
RECENT = 20  # 信頼度に使う直近の答え合わせ日数
MIN_RECORD = 10  # これ未満なら過去2年の当てはまりで代用
US = {"^SOX": "SOX", "^GSPC": "S&P500", "IGV": "ソフト株", "COPX": "銅鉱山", "XLV": "ヘルスケア", "JPY=X": "ドル円"}
WD = "月火水木金土日"


def is_holiday(d: date) -> bool:
    if d.weekday() >= 5:
        return True
    try:
        import jpholiday
        return jpholiday.is_holiday(d) or (d.month == 12 and d.day == 31) or (d.month == 1 and d.day <= 3)
    except Exception:  # noqa: BLE001
        return False


def last_before(s: pd.Series, t: pd.Timestamp) -> float:
    s = s[s.index < t].dropna()
    return float(s.iloc[-1]) if len(s) else np.nan


def build(today: date):
    import yfinance as yf

    themes = json.loads(THEMES.read_text())["themes"]
    mk = [x + ".T" for x in pd.read_csv(CSV, dtype=str).code]
    jp = sorted(set(mk) | {x + ".T" for v in themes.values() for x in v})
    start = (today - timedelta(days=800)).isoformat()
    d = yf.download(jp, start=start, auto_adjust=True, progress=False, threads=True)
    u = yf.download(list(US) + ["NIY=F", "^N225"], start=start, auto_adjust=True, progress=False)["Close"]
    O, C = d["Open"], d["Close"]
    O = O[O.index < pd.Timestamp(today)]  # 当日分（寄り前）は使わない
    C = C.reindex(O.index)
    gap = (O / C.shift(1) - 1).clip(-0.3, 0.3)
    oc = (C / O - 1).clip(-0.3, 0.3)
    mk = [t for t in mk if t in gap]
    grp = {k: [t + ".T" for t in v if t + ".T" in gap] for k, v in themes.items()}
    G = pd.DataFrame({k: gap[v].mean(axis=1) for k, v in grp.items()})
    OC = pd.DataFrame({k: oc[v].mean(axis=1) for k, v in grp.items()})
    G["市場"], OC["市場"] = gap[mk].mean(axis=1), oc[mk].mean(axis=1)

    ur = u[list(US)].pct_change(fill_method=None)
    nf, n2 = u["NIY=F"].dropna(), u["^N225"].dropna()

    def feats(t: pd.Timestamp) -> list[float]:
        f = [last_before(ur[p].dropna(), t) for p in US]
        f.append(last_before(nf, t) / last_before(n2, t) - 1)
        return f

    X = pd.DataFrame([feats(t) for t in G.index], index=G.index, columns=list(US) + ["先物"])
    now_t = pd.Timestamp(today)
    x_now = np.array(feats(now_t))
    raw = {"SOX等": {US[p]: x_now[i] for i, p in enumerate(US)}, "先物": x_now[-1],
           "先物値": last_before(nf, now_t), "日経終値": last_before(n2, now_t),
           "米国日": ur["^GSPC"].dropna().index[ur["^GSPC"].dropna().index < now_t][-1]}

    rows = {}
    for k in G:
        D = pd.concat([X, G[k].rename("y"), OC[k].rename("oc")], axis=1).dropna().iloc[-500:]
        A = np.c_[D[X.columns].values, np.ones(len(D))]
        b = np.linalg.lstsq(A, D["y"].values, rcond=None)[0]
        fit = A @ b
        r2 = 1 - ((D["y"] - fit) ** 2).sum() / ((D["y"] - D["y"].mean()) ** 2).sum()
        rows[k] = {"pred": float(np.r_[x_now, 1] @ b) * 100, "r2": float(r2),
                   "fade": float(np.corrcoef(fit, D["oc"])[0, 1])}
    df = pd.DataFrame(rows).T
    df["rel"] = df["pred"] - df.loc["市場", "pred"]
    return df, raw


def record() -> dict[str, tuple[int, int]]:
    """直近 RECENT 日の答え合わせから、テーマごとの（方向的中数, 日数）"""
    out: dict[str, list[int]] = {}
    files = sorted(LOG.glob("*.json"))[::-1]
    n = 0
    for f in files:
        j = json.loads(f.read_text())
        if "hit" not in j:
            continue
        for k, h in j["hit"].items():
            out.setdefault(k, [0, 0])
            out[k][0] += int(h)
            out[k][1] += 1
        n += 1
        if n >= RECENT:
            break
    return {k: (v[0], v[1]) for k, v in out.items()}


def mark(r2: float, rec: tuple[int, int] | None = None) -> str:
    if rec and rec[1] >= MIN_RECORD:
        rate = rec[0] / rec[1]
        m = "◎" if rate >= 0.75 else ("○" if rate >= 0.6 else "△")
        return f"{m}（直近{rec[1]}日 {rate:.0%}）"
    return "◎" if r2 >= 0.6 else ("○" if r2 >= 0.4 else "△")


def after(f: float, pred: float) -> str:
    if f <= -0.05:
        return "高く寄った後は押し戻されやすい" if pred > 0 else "安く寄った後は戻しやすい"
    if f >= 0.05:
        return "寄り後も同じ向きに続きやすい"
    return ""


def message(df: pd.DataFrame, raw: dict, today: date) -> tuple[dict, str]:
    rec = record()
    mkt = df.loc["市場"]
    th = df.drop(index="市場").sort_values("rel", ascending=False)

    def ln(k, r):
        tail = after(r["fade"], r["pred"])
        return (f"**{k}** 寄り`{r['pred']:+.1f}%`（市場比{r['rel']:+.1f}） 信頼度{mark(r['r2'], rec.get(k))}"
                + (f" · {tail}" if tail else ""))

    us = raw["SOX等"]
    pre = (f"前夜（米 {raw['米国日']:%m/%d}）: SOX {us['SOX'] * 100:+.1f}% · S&P500 {us['S&P500'] * 100:+.1f}% · "
           f"ソフト株 {us['ソフト株'] * 100:+.1f}% · 銅鉱山 {us['銅鉱山'] * 100:+.1f}% · "
           f"ヘルスケア {us['ヘルスケア'] * 100:+.1f}% · ドル円 {us['ドル円'] * 100:+.2f}%\n"
           f"CME日経先物 {raw['先物値']:,.0f}（日経終値 {raw['日経終値']:,.0f} 比 {raw['先物'] * 100:+.1f}%）")
    fields = [
        {"name": "🔼 高く始まりそう（市場比）", "value": "\n".join(ln(k, r) for k, r in th.head(5).iterrows()), "inline": False},
        {"name": "🔽 安く始まりそう（市場比）", "value": "\n".join(ln(k, r) for k, r in th.tail(5).iloc[::-1].iterrows()), "inline": False},
        {"name": "⚠️ 使い方", "value": "寄り付きの値段の目安です。前夜の材料は寄りの値段にほぼ織り込まれるため、"
                                       "寄りで飛びつき買いしない判断材料に。日経先物の日中（朝→大引け）の方向は、前夜の材料からは予測できない（2021〜2026年の検証で相関ほぼ0）。信頼度は直近の答え合わせの的中率（10日分たまるまでは過去2年の当てはまり）。◎高 ○中 △低。", "inline": False},
    ]
    emb = {
        "title": f"🌅 朝のテーマ目安 {today:%m/%d}（{WD[today.weekday()]}）— 市場全体の寄り {mkt['pred']:+.1f}%",
        "description": pre,
        "color": 0xE8A33D,
        "fields": fields,
        "footer": {"text": "前夜の米国株・ドル円・CME日経先物で重回帰（直近約2年）· テーマは data/themes.json"},
    }
    top, bot = th.index[0], th.index[-1]
    content = f"朝のテーマ目安 {today:%m/%d}｜市場 {mkt['pred']:+.1f}%｜強 {top}・弱 {bot}"
    return emb, content


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", choices=["on", "off"], default="on")
    ap.add_argument("--test", action="store_true", help="休場日でも送る（タイトルに【テスト】）")
    ap.add_argument("--date", help="対象日（YYYY-MM-DD）。省略時は今日。休日なら次の営業日")
    a = ap.parse_args()

    today = datetime.now(JST).date()
    if a.date:
        today = date.fromisoformat(a.date)
    if is_holiday(today):
        if not a.test:
            print(f"{today} は休場日のため送信しません")
            return
        while is_holiday(today):
            today += timedelta(days=1)
    df, raw = build(today)
    emb, content = message(df, raw, today)
    if not a.test:
        LOG.mkdir(parents=True, exist_ok=True)
        (LOG / f"{today}.json").write_text(json.dumps({
            "date": today.isoformat(),
            "pred": {k: round(float(v), 3) for k, v in df["pred"].items()},
        }, ensure_ascii=False, indent=1))
    if a.test:
        emb["title"] = "【テスト】" + emb["title"]
    print(json.dumps(emb, ensure_ascii=False, indent=1))
    if a.notify == "on":
        notify.send([emb], "朝のテーマ目安", "n225,market", content=content)


if __name__ == "__main__":
    main()
