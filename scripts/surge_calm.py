"""「急増 → 沈静化 → 再点火」銘柄の日次通知（平日の引け後・Discord #日経225）。

対象: TOPIX500・日経225・グロース250・data/themes.json・data/watchlist.csv の銘柄
- 急増   : 売買代金が直前20営業日の中央値の2倍以上で、前日比+3%以上（2〜15営業日前）
- 沈静化 : 直近2日の平均売買代金が、急増後の最大の55%以下。直近2日の値動きは±4%以内
- 値保ち : 急増日の上げ幅の60%以上を残している
- 再点火 : 前日まで上の状態だった銘柄が、急増後の終値の高値を更新し、+2%以上・売買代金が直前2日平均の1.5倍以上
売買代金は、その日の対象銘柄の中央値で割って市場全体の増減を除く。それでも市場全体の商いが
飛び抜けた日（指数の銘柄入れ替えなど）は、急増日として数えない。

時期の目安: 過去5年の同じ形の例から、今後20営業日の再点火・崩れの割合と、再点火しやすい期間を出す。

決算は通知のたびに確認する。
- 次回: JPX「決算発表予定日」のExcel。載っていない銘柄は、前年の同じ時期の決算短信からの見込み
- 前回: TDnet（やのしん TDnet WebAPI）の決算短信。急増のきっかけが決算だったかも表示する
確認できなかったときは「確認できず」と表示し、決算なしとは扱わない。

※ 過去2年（2024/12〜2026/12・約570銘柄）の検証で、5営業日後の成績（対象銘柄の平均との差）は
   沈静化 3,070件: 平均+0.3%・平均を上回った割合47% / 再点火 735件: 平均-0.1%・同44%。
   どちらも優位性なし。売買サインではなく、値動きを見張る銘柄の候補探し用。
"""
from __future__ import annotations

import argparse
import io
import json
import re
import sys
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd
import requests

sys.path.insert(0, str(Path(__file__).resolve().parent))
import notify  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
JST = timezone(timedelta(hours=9))
UA = {"User-Agent": "Mozilla/5.0 (nikkei-sector-flow)"}

SURGE_X, SURGE_UP = 2.0, 3.0     # 急増: 倍率・前日比%
K_MIN, K_MAX = 2, 15             # 急増から何営業日後までを見るか
COOL, KEEP, QUIET = 0.55, 0.6, 4.0
FIRE_UP, FIRE_X = 2.0, 1.5       # 再点火: 前日比%・直前2日平均の売買代金との比
MARKET_SPIKE = 1.35              # 商いの中央値がこの倍率以上の日は急増日に数えない
TOTAL_SPIKE = 1.25               # 同じく、合計（大型株への集中）での倍率
MIN_TURN = 5.0                   # 通知する最低売買代金（億円・急増前の中央値と当日の大きい方）
MAX_WAIT, MAX_FIRE = 6, 6
AHEAD, TRACK = 20, 35           # 時期の目安: 何営業日先までを見るか・過去例を追う日数
OWN_W = 20                       # 銘柄自身の実績を混ぜる重み（大きいほど全体の実績寄り）
SOON, N_SOON = 2, 3              # 短期候補: 何営業日以内・何銘柄
WARN_BD = 5                      # 決算までこの営業日数以内なら⚠️


# ---------------------------------------------------------------- 銘柄と株価
def universe() -> dict[str, str]:
    names: dict[str, str] = {}
    for f in ("watchlist.csv", "constituents_g250.csv", "constituents.csv"):
        c = pd.read_csv(ROOT / "data" / f, dtype=str)
        names.update({str(k).strip().upper(): str(v).strip() for k, v in zip(c.code, c.name)})
    for codes in json.loads((ROOT / "data" / "themes.json").read_text())["themes"].values():
        for x in codes:
            names.setdefault(x, x)
    try:  # TOPIX500（JPXの規模区分）を足し、名前のない銘柄を補う
        import constituents
        j = constituents.fetch_jpx_all()
        full = {str(k).strip().upper(): str(v).strip() for k, v in zip(j["コード"], j["銘柄名"])}
        big = j["規模区分"].astype(str).str.contains("Core30|Large70|Mid400")
        for k in j.loc[big, "コード"]:
            k = str(k).strip().upper()
            names.setdefault(k, full[k])
        names = {k: full.get(k, v) if k == v else v for k, v in names.items()}
        print(f"対象 {len(names)}銘柄（うちTOPIX500 {int(big.sum())}）")
    except Exception as e:  # noqa: BLE001
        print("TOPIX500の追加に失敗（手元のリストだけで続行）:", e)
    return names


def fill_last(close: pd.DataFrame, vol: pd.DataFrame) -> pd.DataFrame:
    """深夜0時を過ぎると、Yahooの日足は最新日の終値だけ空になる。引け後の現在値（15:30の値）で補う"""
    day = close.index[-1]
    miss = [c for c in close.columns if pd.isna(close.at[day, c]) and vol.at[day, c] > 0]
    if len(miss) < 0.2 * len(close.columns):
        return close
    from concurrent.futures import ThreadPoolExecutor

    def get(c):
        for i in range(3):
            try:
                r = requests.get(f"https://query1.finance.yahoo.com/v8/finance/chart/{c}",
                                 params={"range": "1d", "interval": "1d"}, headers=UA, timeout=20)
                r.raise_for_status()
                m = r.json()["chart"]["result"][0]["meta"]
                t = datetime.fromtimestamp(m["regularMarketTime"], JST)
                if t.date() == day.date() and (t.hour, t.minute) >= (15, 25):
                    return float(m["regularMarketPrice"])
                return np.nan
            except Exception:  # noqa: BLE001
                time.sleep(2 * (i + 1))
        return np.nan
    with ThreadPoolExecutor(6) as ex:
        got = dict(zip(miss, ex.map(get, miss)))
    close = close.copy()
    for c, v in got.items():
        close.at[day, c] = v
    print(f"{day:%m/%d}の終値を現在値で補完: {sum(np.isfinite(v) for v in got.values())}/{len(miss)}銘柄")
    return close


def prices(codes: list[str]) -> tuple[pd.DataFrame, pd.DataFrame]:
    """(終値（分割調整済み・配当は未調整）, 売買代金の概算・億円)"""
    import yfinance as yf

    d = yf.download([c + ".T" for c in codes], period="5y", auto_adjust=False, progress=False, threads=True)
    close = fill_last(d["Close"], d["Volume"]).dropna(how="all")
    vol = d["Volume"].reindex_like(close)
    close.columns = vol.columns = [c[:-2] for c in close.columns]
    return close, close * vol / 1e8


# ---------------------------------------------------------------- 判定
def prepare(close: pd.DataFrame, turn: pd.DataFrame) -> dict:
    turn = turn.where(turn > 0)
    m = turn.median(axis=1)
    over = lambda y: y / y.shift(1).rolling(20, min_periods=15).median()  # noqa: E731
    # 大型株に商いが集中する銘柄入れ替えの日は合計にだけ出るため、中央値と合計の両方で見る
    total = over(turn.sum(axis=1))
    spike = (over(m) >= MARKET_SPIKE) | (total >= TOTAL_SPIKE)
    print("市場全体の商い（合計・平常比）:", " ".join(f"{d:%m/%d}={v:.2f}" for d, v in total.tail(16).items()))
    return {
        "close": close, "turn": turn, "ret": close.pct_change(fill_method=None) * 100,
        "norm": turn.div(m, axis=0) * m.median(),
        "spike": spike.to_numpy(),
    }


def calm(x: dict, code: str, t: int) -> dict | None:
    """t日目の時点で「急増→沈静化」の状態なら内容を返す"""
    p, v, h = (x[k][code].to_numpy() for k in ("close", "norm", "ret"))
    if np.isnan(p[t]) or np.isnan(v[t - 1:t + 1]).any() or not (np.abs(h[t - 1:t + 1]) <= QUIET).all():
        return None
    for k in range(K_MIN, K_MAX + 1):
        s = t - k
        if s < 20:
            return None
        if x["spike"][s] or not h[s] >= SURGE_UP or np.isnan(v[s]):
            continue
        b = v[s - 20:s]
        if np.isfinite(b).sum() < 15:
            continue
        b = np.nanmedian(b)
        if v[s] < SURGE_X * b or v[t - 1:t + 1].mean() > COOL * np.nanmax(v[s:t + 1]):
            continue
        if (p[t] - p[s - 1]) < KEEP * (p[s] - p[s - 1]):
            continue
        return {"code": code, "s": s, "mult": v[s] / b, "up": h[s],
                "cool": v[t - 1:t + 1].mean() / np.nanmax(v[s:t + 1]),
                "hi": float(np.nanmax(p[s:t + 1])), "pre": float(p[s - 1]), "last": float(p[t]), "ret": h[t],
                "turn": float(x["turn"][code].iloc[t]),
                "base_turn": float(np.nanmedian(x["turn"][code].iloc[s - 20:s]))}
    return None


def fired(x: dict, code: str, t: int) -> dict | None:
    """前日まで沈静化していて、t日目に再点火したか"""
    y = calm(x, code, t - 1)
    if not y:
        return None
    p, h, v = x["close"][code].iloc[t], x["ret"][code].iloc[t], x["norm"][code]
    before = v.iloc[t - 2:t].mean()  # 静かだった直前2日の平均
    if not (p > y["hi"] and h >= FIRE_UP and v.iloc[t] >= FIRE_X * before):
        return None
    return {**y, "last": float(p), "ret": float(h), "turn": float(x["turn"][code].iloc[t]),
            "vs_prev": float(v.iloc[t] / before)}


def scan(x: dict, t: int) -> tuple[list[dict], list[dict]]:
    wait, fire = [], []
    for c in x["close"].columns:
        f = fired(x, c, t)
        r = f or calm(x, c, t)
        if r and max(r["turn"], r["base_turn"]) >= MIN_TURN:
            (fire if f else wait).append(r)
    wait.sort(key=lambda r: r["cool"])
    fire.sort(key=lambda r: -r["turn"])
    return wait, fire


# ---------------------------------------------------------------- 再点火の時期の目安（過去5年の実績）
def episodes(x: dict) -> pd.DataFrame:
    """過去の「急増→沈静化」の例と、その後どうなったか（f=再点火 / b=崩れ / n=どちらもなし / c=追跡中）"""
    P, N, H, T = (x[k].to_numpy() for k in ("close", "norm", "ret", "turn"))
    med = lambda a: pd.DataFrame(a).shift(1).rolling(20, min_periods=15).median().to_numpy()  # noqa: E731
    B, BT = med(N), med(T)
    L = len(P)
    surge = (N >= SURGE_X * B) & (H >= SURGE_UP) & ~x["spike"][:, None]
    out = []
    for j, code in enumerate(x["close"].columns):
        p, v, h, last = P[:, j], N[:, j], H[:, j], -9
        for s in np.where(surge[:, j])[0]:
            prev, last = last, s
            if s < 21 or s - prev <= 1:
                continue
            for t in range(s + K_MIN, min(s + K_MAX + 1, L)):
                if surge[t, j]:
                    break
                w = v[t - 1:t + 1]
                if np.isnan(w).any() or np.isnan(p[t]) or not (np.abs(h[t - 1:t + 1]) <= QUIET).all():
                    continue
                if w.mean() > COOL * np.nanmax(v[s:t + 1]) or p[t] - p[s - 1] < KEEP * (p[s] - p[s - 1]):
                    continue
                if max(T[t, j], BT[s, j]) < MIN_TURN:
                    break
                res, days, hi = "n", TRACK, np.nanmax(p[s:t + 1])
                for u in range(t + 1, min(t + TRACK, L - 1) + 1):
                    if p[u] > hi and h[u] >= FIRE_UP and v[u] >= FIRE_X * np.mean(v[u - 2:u]):
                        res, days = "f", u - t
                        break
                    if p[u] < p[s - 1]:
                        res, days = "b", u - t
                        break
                    if p[u] > hi:
                        hi = p[u]
                if res == "n" and t + TRACK > L - 1:
                    res, days = "c", L - 1 - t
                out.append((code, s, t, res, days))
                break
    return pd.DataFrame(out, columns=["code", "s", "t", "res", "days"])


def add_bd(d: date, n: int) -> date:
    while n > 0:
        d += timedelta(days=1)
        n -= is_bd(d)
    return d


def forecast(ep: pd.DataFrame, r: dict, t: int, day: date) -> dict:
    """静かになってからの日数が同じだった過去例から、今後の割合と時期を出す。

    検証（過去5年・約3,500例）では、銘柄自身の過去の周期で日数を当てるより、全体の実績の方が誤差が小さい。
    このため時期は全体の実績から出し、銘柄自身の実績は再点火の割合にだけ少し反映する。
    """
    mine = ep[ep.code == r["code"]]
    cur = mine[(mine.res == "c") & (mine.t <= t)]
    a = min(int(t - cur.t.iloc[-1]), K_MAX - K_MIN) if len(cur) else 0  # 静かになって何日たったか
    q = ep[ep.res != "c"]
    risk = q[q.days > a]
    ahead = risk[risk.days <= a + AHEAD]
    f = ahead[ahead.res == "f"]
    pf, pb = len(f) / len(risk), (ahead.res == "b").mean() * len(ahead) / len(risk)
    lo, hi = (int(round(v)) for v in (f.days - a).quantile([0.25, 0.75]))
    own = mine[mine.res != "c"]
    n, k = len(own), int(((own.res == "f") & (own.days <= AHEAD)).sum())
    base = ((q.res == "f") & (q.days <= AHEAD)).mean()
    pf = min(pf * ((k + OWN_W * base) / (n + OWN_W)) / base, 1 - pb)
    since = (own.days + own.t - own.s)[(own.res == "f") & (own.days <= AHEAD)]
    return {"p": pf, "pb": pb, "from": add_bd(day, max(lo, 1)), "to": add_bd(day, max(hi, 2)),
            "n": n, "k": k, "since": float(since.median()) if k else None}


def soon_model(x: dict, ep: pd.DataFrame):
    """2営業日以内に再点火する確率（急増後の高値までの距離と、普段の値動きの大きさによるロジスティック回帰）

    検証（前半で推定・後半で確認）: 毎日の上位3銘柄の再点火は17%（全体は9%）。
    """
    P = x["close"].to_numpy()
    V = x["ret"].rolling(20).std().to_numpy()
    col = {c: j for j, c in enumerate(x["close"].columns)}
    rows = []
    for e in ep.itertuples():
        j = col[e.code]
        end = e.t + (e.days if e.res in ("f", "b") else TRACK)
        for t in range(e.t, min(end, e.s + K_MAX + 1, len(P) - SOON)):
            rows.append(((np.nanmax(P[e.s:t + 1, j]) / P[t, j] - 1) * 100, V[t, j], e.res == "f" and e.t + e.days <= t + SOON))
    a = np.array(rows, dtype=float)
    a = a[np.isfinite(a).all(axis=1)]
    lo, hi = np.quantile(a[:, :2], [0.01, 0.99], axis=0)
    f = np.clip(a[:, :2], lo, hi)
    m, sd, y = f.mean(axis=0), f.std(axis=0), a[:, 2]
    X, w = np.c_[np.ones(len(f)), (f - m) / sd], np.zeros(3)
    for _ in range(30):
        q = 1 / (1 + np.exp(-X @ w))
        w -= np.linalg.solve((X * (q * (1 - q))[:, None]).T @ X + 1e-6 * np.eye(3), X.T @ (q - y))
    print(f"短期モデル: {len(y)}例 平均{y.mean() * 100:.1f}% 係数{w.round(2)}")

    def prob(r: dict) -> float:
        v = np.clip([(r["hi"] / r["last"] - 1) * 100, V[-1, col[r["code"]]]], lo, hi)
        return float(1 / (1 + np.exp(-(w[0] + ((v - m) / sd) @ w[1:]))))
    return prob, float(y.mean())


def forecast_text(f: dict, nxt: date | None) -> str:
    s = f"時期の目安 **{f['from']:%-m/%-d}〜{f['to']:%-m/%-d}**（再点火 約{f['p'] * 100:.0f}%・崩れ 約{f['pb'] * 100:.0f}%）"
    if nxt and f["from"] <= nxt <= f["to"]:
        s += " ⚠️期間中に決算"
    if f["n"]:
        s += f"\nこの銘柄の過去5年: {f['n']}回中{f['k']}回 再点火" + (f"（急増から{f['since']:.0f}営業日前後）" if f["k"] else "")
    else:
        s += "\nこの銘柄の過去5年: 同じ形の例なし"
    return s


# ---------------------------------------------------------------- 決算
def is_bd(d: date) -> bool:
    import jpholiday
    return d.weekday() < 5 and not jpholiday.is_holiday(d) and (d.month, d.day) not in {(12, 31), (1, 1), (1, 2), (1, 3)}


def bdays_until(a: date, b: date) -> int:
    n, d = 0, a
    while d < b:
        d += timedelta(days=1)
        n += is_bd(d)
    return n


def parse_jpx(book: bytes) -> dict[str, date]:
    """決算発表予定日のExcel（見出し行の位置が変わっても読めるよう、列名で探す）"""
    out: dict[str, date] = {}
    for df in pd.read_excel(io.BytesIO(book), sheet_name=None, header=None, dtype=object).values():
        head = None
        for i in range(min(15, len(df))):
            cells = [re.sub(r"\s", "", str(v)) for v in df.iloc[i]]
            ci = next((j for j, v in enumerate(cells) if "コード" in v), None)
            di = next((j for j, v in enumerate(cells) if "予定日" in v), None)
            if ci is not None and di is not None and ci != di:
                head = (i, ci, di)
                break
        if not head:
            continue
        i, ci, di = head
        for code, d in zip(df.iloc[i + 1:, ci], df.iloc[i + 1:, di]):
            code = re.sub(r"\.0$", "", str(code)).strip().upper()[:4]
            d = pd.to_datetime(d, errors="coerce") if not isinstance(d, (int, float)) else pd.NaT
            if re.fullmatch(r"\d[\dA-Z]\d[\dA-Z]", code) and pd.notna(d):
                out[code] = d.date()
    return out


def jpx_schedule(today: date) -> dict[str, date] | None:
    page = "https://www.jpx.co.jp/listing/event-schedules/financial-announcement/index.html"
    try:
        r = requests.get(page, headers=UA, timeout=30)
        r.raise_for_status()
        links = sorted(set(re.findall(r'href="([^"]+\.xlsx?)"', r.text)))
        out: dict[str, date] = {}
        for l in links:
            b = requests.get(requests.compat.urljoin(page, l), headers=UA, timeout=60)
            b.raise_for_status()
            got = parse_jpx(b.content)
            if not got:  # 書式が変わった可能性。中身をログに残す
                head = pd.read_excel(io.BytesIO(b.content), header=None, dtype=object).head(8)
                raise ValueError(f"{l.rsplit('/', 1)[-1]} を読み取れません: {head.values.tolist()}")
            for c, d in got.items():
                if d >= today and (c not in out or d < out[c]):
                    out[c] = d
            print(f"JPX決算予定 {l.rsplit('/', 1)[-1]}: 読み取り{len(got)}銘柄・本日以降の累計{len(out)}銘柄")
        return out if links else None
    except Exception as e:  # noqa: BLE001
        print("JPXの決算発表予定日を取得できません:", e)
        return None


def past_results(code: str) -> list[datetime] | None:
    """決算短信の開示日時（新しい順）。取得できなければ None"""
    for i in range(2):
        try:
            r = requests.get(f"https://webapi.yanoshin.jp/webapi/tdnet/list/{code}.json?limit=60", headers=UA, timeout=30)
            r.raise_for_status()
            items = [it.get("Tdnet", it) for it in r.json().get("items", [])]
            ts = [datetime.fromisoformat(str(it["pubdate"])) for it in items
                  if "決算短信" in str(it.get("title", "")) and "訂正" not in str(it.get("title", ""))]
            return sorted(set(ts), reverse=True)
        except Exception as e:  # noqa: BLE001
            print(f"{code} の決算短信を取得できません:", e)
            time.sleep(3)
    return None


def earnings(code: str, surge: date, prev_bd: date, today: date, sched: dict[str, date] | None) -> dict:
    """{'text': 表示文, 'near': 決算が近いか, 'next': 次回の日付}"""
    past = past_results(code)
    nxt, kind = None, ""
    if sched and code in sched:
        nxt, kind = sched[code], "予定"
    elif past:
        est = sorted(d for d in (t.date() + timedelta(days=364) for t in past) if d >= today)
        # 直近の決算から60日以上たった時期だけを次回とみなす（同じ四半期の前年分を拾わない）
        est = [d for d in est if (d - past[0].date()).days >= 60]
        if est and (est[0] - past[0].date()).days <= 130:
            nxt = est[0]
            while not is_bd(nxt):
                nxt += timedelta(days=1)
            kind = "前年の時期からの見込み" + ("・JPXは確認できず" if sched is None else "")
    near = False
    if nxt:
        n = bdays_until(today, nxt)
        near = n <= WARN_BD
        when = "本日" if n == 0 else f"あと{n}営業日"
        text = f"{'⚠️ ' if near else ''}次回決算 {nxt:%-m/%-d}{'' if kind == '予定' else 'ごろ'}（{kind}・{when}）"
    else:
        text = "次回決算 " + ("確認できず" if past is None or sched is None else "予定日の公表なし")
    if past:
        text += f" · 前回 {past[0]:%-m/%-d}"
        # 引け後の開示は翌営業日の株価に出る
        lo, hi = datetime.combine(prev_bd, datetime.min.time()).replace(hour=15), datetime.combine(surge, datetime.min.time()).replace(hour=15)
        if any(lo <= t < hi for t in past):
            text += " · 急増は決算が材料"
        if past[0].date() == today:
            near = True
            text += " · ⚠️ 本日決算を発表"
    return {"text": text, "near": near, "next": nxt}


# ---------------------------------------------------------------- 通知文
def yen(v: float) -> str:
    return f"{v:,.0f}円" if v >= 1000 else f"{v:,.1f}円"


def line(r: dict, names: dict[str, str], idx: pd.DatetimeIndex, fire: bool, soon: bool = False) -> str:
    import unicodedata
    nm = unicodedata.normalize("NFKC", names.get(r["code"], r["code"]))
    top = f"**{r['code']} {nm}** {yen(r['last'])}（{r['ret']:+.1f}%）· {r['turn']:,.0f}億円"
    ev = f"{idx[r['s']]:%-m/%-d}に{r['mult']:.1f}倍で{r['up']:+.1f}%"
    if fire:
        mid = f"{ev} → 沈静化 → 本日、商いが直前2日の{r['vs_prev']:.1f}倍で{yen(r['hi'])}を突破"
    else:
        mid = f"{ev} → 商いはピークの{r['cool'] * 100:.0f}%　再点火 {yen(r['hi'])}超 / 崩れ {yen(r['pre'])}割れ"
        if soon:
            mid = f"**{SOON}営業日以内の再点火 約{r['p2'] * 100:.0f}%**（高値まであと{max(r['hi'] / r['last'] - 1, 0) * 100:.1f}%）\n" + mid
        mid += "\n" + forecast_text(r["fc"], r["earn"]["next"])
    return f"{top}\n{mid}\n{r['earn']['text']}"


def fields(title: str, rows: list[str]) -> list[dict]:
    """Discordの1項目1024文字の上限を超えないよう分ける"""
    out, cur = [], ""
    for s in rows or ["該当なし"]:
        if cur and len(cur) + len(s) + 2 > 1000:
            out.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + s
    out.append(cur)
    return [{"name": title if i == 0 else "（続き）", "value": v, "inline": False} for i, v in enumerate(out)]


def message(soon, base2, wait, fire, n_wait, n_fire, names, idx, day: date) -> tuple[dict, str]:
    w = [line(r, names, idx, False) for r in wait]
    f = [line(r, names, idx, True) for r in fire]
    q = [line(r, names, idx, False, True) for r in soon]
    d1, d2 = add_bd(day, 1), add_bd(day, SOON)
    more = lambda n, k: f"（{n}件中{k}件）" if n > k else ""  # noqa: E731
    emb = {
        "title": f"🔥 急増 → 沈静化 → 次待ち {day:%m/%d}",
        "description": "見張る候補を探すための一覧で、買いサインではありません。過去2年の検証では、再点火の5営業日後に平均を上回ったのは44%でした。",
        "color": 0xD9662B,
        "fields": fields(f"🎯 {d1:%-m/%-d}〜{d2:%-m/%-d}に再点火する候補（全体の平均は約{base2 * 100:.0f}%）", q) + fields("🚀 本日、再点火" + more(n_fire, len(f)), f) + fields("⏳ そのほかの再点火待ち" + more(n_wait, len(w)), w),
        "footer": {"text": "再点火＝急増後の終値の高値、崩れ＝急増前日の終値。売買代金は終値×出来高の概算。時期の目安＝過去5年の似た例で、再点火したうちの半分が入った期間。割合は今後20営業日。決算: JPX・TDnet"},
    }
    import unicodedata
    nm = lambda r: unicodedata.normalize("NFKC", names.get(r["code"], r["code"]))  # noqa: E731
    warn = [nm(r) for r in soon + fire + wait if r["earn"]["near"]]
    content = f"🎯 {d1:%-m/%-d}〜{d2:%-m/%-d}の候補 {'・'.join(nm(r) for r in soon) or 'なし'}｜本日の再点火 {'・'.join(nm(r) for r in fire) or 'なし'}" + (f"｜⚠️決算間近 {'・'.join(warn)}" if warn else "")
    return emb, content[:1900]


def plain(emb: dict, content: str) -> str:
    """カードを使わない普通の文章にする（見出しは ###、注記は小さい文字）"""
    out = [f"{content}\n## {emb['title']}\n" + "\n".join(f"-# {v}" for v in emb["description"].split("\n") if not v.startswith("**"))]
    for f in emb["fields"]:
        out.append(f["value"] if f["name"] == "（続き）" else f"### {f['name']}\n{f['value']}")
    return "\n\n".join(out + [f"-# {emb['footer']['text']}"])


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--notify", choices=["on", "off"], default="off")
    ap.add_argument("--test", action="store_true", help="日付の確認をせず今すぐ作る（タイトルに【テスト】）")
    ap.add_argument("--note", default="", help="通知の先頭に付ける一言（訂正など）")
    ap.add_argument("--latest", action="store_true", help="日付の確認をせず、最新の営業日の分を本番の形で送る")
    a = ap.parse_args()
    names = universe()
    close, turn = prices(sorted(names))
    idx, now = close.index, datetime.now(JST)
    day = idx[-1].date()
    if day != now.date() and not (a.test or a.latest):
        print(f"本日({now.date()})のデータがないため送信しません（休場日の可能性・最新{day}）")
        return
    # 再送のときも、直近の引け済み営業日の株価でなければ中止する（深夜などに最新日が欠けることがあるため）
    want = now.date() if now.hour >= 16 else now.date() - timedelta(days=1)
    while not is_bd(want):
        want -= timedelta(days=1)
    if a.latest and day != want:
        raise SystemExit(f"{want}の株価がまだ取れないため送信しません（最新{day}）")
    if close.iloc[-1].notna().mean() < 0.8 or turn.iloc[-1].gt(0).mean() < 0.8:
        raise SystemExit("当日の株価がそろっていないため中止")
    x = prepare(close, turn)
    print(f"{day} {close.shape[1]}銘柄（当日の終値あり {int(close.iloc[-1].notna().sum())}）· 急増日に数えない日:",
          [f"{d:%m/%d}" for d, s in list(zip(idx, x["spike"]))[-60:] if s])
    wait, fire = scan(x, len(idx) - 1)
    n_fire, fire = len(fire), fire[:MAX_FIRE]
    ep = episodes(x)
    print("過去例:", len(ep), ep.res.value_counts().to_dict())
    prob, base2 = soon_model(x, ep)
    for r in wait:
        r["fc"], r["p2"] = forecast(ep, r, len(idx) - 1, day), prob(r)
    wait.sort(key=lambda r: -r["p2"])
    print("2営業日以内:", " ".join(f"{r['code']}={r['p2'] * 100:.0f}%" for r in wait))
    soon, wait = wait[:N_SOON], sorted(wait[N_SOON:], key=lambda r: -r["fc"]["p"])
    n_wait, wait = len(wait), wait[:MAX_WAIT]
    sched = jpx_schedule(day)
    for r in soon + fire + wait:
        r["earn"] = earnings(r["code"], idx[r["s"]].date(), idx[r["s"] - 1].date(), day, sched)
    emb, content = message(soon, base2, wait, fire, n_wait, n_fire, names, idx, day)
    if a.test:
        emb["title"] = "【テスト】" + emb["title"]
    if a.note:
        content, emb["description"] = f"{a.note}\n{content}"[:1900], f"**{a.note}**\n{emb['description']}"
    print(content)
    text = plain(emb, content)
    print("\n--- 次の通 ---\n".join(notify.split_text(text)))
    if a.notify == "on":
        notify.send_text(text, "急増→沈静化", "n225")


if __name__ == "__main__":
    main()
