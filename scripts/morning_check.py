"""朝のテーマ目安の答え合わせ（平日9:35）。

morning_theme.py が保存した当日の予想（data/morning_theme/YYYY-MM-DD.json）と、
実際の寄り付き（始値÷前日終値）をテーマごとに比べ、方向が合ったかを記録して Discord へ送る。
記録は翌朝からの信頼度（直近20日の的中率）に使われる。
※ Yahoo の東証データは約20分遅れのため、9:35 に実行する。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
JST = timezone(timedelta(hours=9))
CSV = ROOT / "data" / "constituents.csv"
THEMES = ROOT / "data" / "themes.json"
LOG = ROOT / "data" / "morning_theme"
RECENT = 20
FLAT = 0.1  # 予想・実際とも ±0.1% 未満は「横ばい」とみなし、どちらの向きでも的中扱い
WD = "月火水木金土日"


def actual_gaps(today: date) -> tuple[dict[str, float], float]:
    import yfinance as yf

    themes = json.loads(THEMES.read_text())["themes"]
    mk = [x + ".T" for x in pd.read_csv(CSV, dtype=str).code]
    tick = sorted(set(mk) | {x + ".T" for v in themes.values() for x in v})
    d = yf.download(tick, period="10d", auto_adjust=False, progress=False, threads=True)
    O, C = d["Open"], d["Close"]
    t = pd.Timestamp(today)
    if t not in O.index:
        raise SystemExit(f"{today} の始値がまだ取れません（休場日か取得前）")
    prev = C[C.index < t].ffill().iloc[-1]
    gap = (O.loc[t] / prev - 1) * 100
    opened = gap.notna().mean()
    out = {k: float(gap[[x + ".T" for x in v if x + ".T" in gap]].mean()) for k, v in themes.items()}
    out["市場"] = float(gap[[x for x in mk if x in gap]].mean())
    return out, float(opened)


def hit(p: float, a: float) -> bool:
    if abs(p) < FLAT and abs(a) < FLAT:
        return True
    return (p > 0) == (a > 0)


def rolling() -> dict[str, tuple[int, int]]:
    out: dict[str, list[int]] = {}
    n = 0
    for f in sorted(LOG.glob("*.json"))[::-1]:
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


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", choices=["on", "off"], default="on")
    ap.add_argument("--date", help="対象日（YYYY-MM-DD）。省略時は今日")
    a = ap.parse_args()

    today = date.fromisoformat(a.date) if a.date else datetime.now(JST).date()
    f = LOG / f"{today}.json"
    if not f.exists():
        print(f"{today} の予想が保存されていないため答え合わせしません")
        return
    j = json.loads(f.read_text())
    act, opened = actual_gaps(today)
    pred = j["pred"]
    hits = {k: hit(pred[k], act[k]) for k in pred if k in act and pd.notna(act[k])}
    j.update({"actual": {k: round(v, 3) for k, v in act.items()}, "hit": hits, "opened": round(opened, 3),
              "checked": datetime.now(JST).isoformat(timespec="minutes")})
    f.write_text(json.dumps(j, ensure_ascii=False, indent=1))

    rec = rolling()
    themes = [k for k in hits if k != "市場"]
    n_hit = sum(hits[k] for k in themes)
    lines = []
    for k in sorted(themes, key=lambda k: act[k], reverse=True):
        r = rec.get(k, (0, 0))
        tail = f" · 直近{r[1]}日 {r[0] / r[1]:.0%}" if r[1] else ""
        lines.append(f"{'✅' if hits[k] else '❌'} **{k}** 予想`{pred[k]:+.1f}%` → 実際`{act[k]:+.1f}%`{tail}")
    m = rec.get("市場", (0, 0))
    tot = [rec[k] for k in themes if k in rec]
    th_rate = sum(x[0] for x in tot) / max(1, sum(x[1] for x in tot))
    emb = {
        "title": f"🎯 寄り付きの答え合わせ {today:%m/%d}（{WD[today.weekday()]}） — {n_hit}/{len(themes)}テーマ的中",
        "description": (f"市場全体: 予想`{pred['市場']:+.1f}%` → 実際`{act['市場']:+.1f}%` "
                        f"{'✅' if hits.get('市場') else '❌'}\n"
                        f"直近{m[1]}日の的中率: 市場 {m[0] / max(1, m[1]):.0%} · テーマ平均 {th_rate:.0%}"),
        "color": 0x2E8B57 if n_hit >= len(themes) * 0.7 else (0xE8A33D if n_hit >= len(themes) * 0.5 else 0xD03B3B),
        "fields": [{"name": "テーマ別（実際の寄りが強い順）", "value": "\n".join(lines)[:1024], "inline": False}],
        "footer": {"text": f"方向（上か下か）が合えば的中。±{FLAT}%未満同士は横ばいで的中扱い · 寄り付いた銘柄 {opened:.0%}"},
    }
    print(json.dumps(emb, ensure_ascii=False, indent=1))
    if a.notify == "on":
        notify.send([emb], "寄り付きの答え合わせ", "n225,market",
                    content=f"答え合わせ {today:%m/%d}｜{n_hit}/{len(themes)}テーマ的中｜市場 予想{pred['市場']:+.1f}%→実際{act['市場']:+.1f}%")


if __name__ == "__main__":
    main()
