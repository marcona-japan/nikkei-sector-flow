"""日経225「上抜け失敗 ショート候補」の通知（Discord）。

TradingView のインジケーター「MTF自動」の「上抜け失敗 ショート候補」（カップのリムを終値で上抜けたあと、
終値がリムを割り込む）と同じ条件を、チャートと同じ BingX の Nikkei 225/USDT 無期限・1時間足で判定する。
毎時、確定したばかりの足だけを見る（途中の足は、目印が消えることがあるため使わない）。
"""
from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify  # noqa: E402

URL = "https://open-api.bingx.com/openApi/swap/v3/quote/klines"
SYMBOL = "NCSINIKKEI2252USD-USDT"
JST = timezone(timedelta(hours=9))
HOUR = 3600
WINDOW = 30    # カップ検出窓（インジケーターの設定値と同じ）
LOOKFWD = 15   # 上抜け後、失敗とみなす本数（同上）


def bars() -> list[dict]:
    """1時間足を古い順に返す。"""
    err = None
    for i in range(3):
        try:
            r = requests.get(URL, params={"symbol": SYMBOL, "interval": "1h", "limit": 300}, timeout=20)
            r.raise_for_status()
            j = r.json()
            if j.get("code") != 0 or not j.get("data"):
                raise RuntimeError(f"BingX: code={j.get('code')} {j.get('msg')}")
            out = [{"t": int(x["time"]) // 1000, "high": float(x["high"]), "close": float(x["close"])}
                   for x in j["data"]]
            return sorted(out, key=lambda b: b["t"])
        except Exception as e:  # noqa: BLE001
            err = e
            time.sleep(5 * (i + 1))
    raise SystemExit(f"足の取得に失敗: {err}")


def cup(c: list[float], i: int) -> tuple[bool, float] | None:
    """i 本目の時点のカップ判定。(成立しているか, リム)"""
    third = WINDOW // 3
    d = WINDOW - third + 1
    if i - d - third + 1 < 0:
        return None
    win = c[i - WINDOW:i]                      # 1本前までの WINDOW 本
    lo = min(win)
    off = win[::-1].index(lo) + 1              # 底が何本前か
    left = c[i - d - third + 1:i - d + 1]
    right = c[i - third:i]
    la, ra = sum(left) / third, sum(right) / third
    ok = (0.3 * WINDOW <= off <= 0.7 * WINDOW and la > lo * 1.003 and ra > lo * 1.003 and ra >= la * 0.98)
    return ok, max(left)


def signals(c: list[float]) -> list[tuple[int, float]]:
    """上抜け失敗の (足の番号, リム) の一覧"""
    out, watch = [], []
    for i in range(len(c)):
        rest, fail = [], None
        for b, rim in watch:
            if i - b > LOOKFWD:
                continue
            if c[i] < rim:
                fail = rim if fail is None else min(fail, rim)
            else:
                rest.append((b, rim))
        watch = rest
        if fail is not None:
            out.append((i, fail))
        x = cup(c, i)
        if x and x[0] and c[i] > x[1] and c[i - 1] <= x[1]:
            watch.append((i, x[1]))
    return out


def embed(b: dict, rim: float) -> dict:
    t = datetime.fromtimestamp(b["t"], JST)
    return {
        "title": "🔻 日経225 上抜け失敗 ショート候補（1時間足）",
        "color": 0xF23645,
        "description": f"{t:%m/%d %H:%M}の足が、上抜けたはずの **{rim:,.0f}** を終値で割り込んで確定しました。",
        "fields": [
            {"name": "確定した終値", "value": f"{b['close']:,.0f}", "inline": True},
            {"name": "割り込んだ線", "value": f"{rim:,.0f}", "inline": True},
            {"name": "その足の高値", "value": f"{b['high']:,.0f}", "inline": True},
        ],
        "footer": {"text": "BingX Nikkei 225/USDT 無期限・1時間足の確定で判定。売買の指示ではありません。"},
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", choices=["on", "off"], default="off")
    a = ap.parse_args()
    now = time.time()
    bs = [b for b in bars() if b["t"] + HOUR <= now]  # 確定した足だけ
    if not bs or now - bs[-1]["t"] > 2 * HOUR:
        print("直近の確定足がないため判定しません")
        return
    sig = signals([b["close"] for b in bs])
    last = bs[-1]
    print(f"判定した足 {datetime.fromtimestamp(last['t'], JST):%m/%d %H:%M} 終値 {last['close']:,.1f}")
    if not sig or sig[-1][0] != len(bs) - 1:
        print("シグナルなし")
        return
    e = embed(last, sig[-1][1])
    print(e["title"], e["description"])
    if a.notify == "on":
        notify.send([e], "日経225 シグナル", kind="n225",
                    content=f"🔻 日経225 上抜け失敗 ショート候補　終値 {last['close']:,.0f}")


if __name__ == "__main__":
    main()
