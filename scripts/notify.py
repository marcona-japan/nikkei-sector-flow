"""Discord Webhook 送信の共通処理。

チャンネルを分けたいときは用途別のSecretを登録する（未登録なら次の候補、最後は DISCORD_WEBHOOK_URL）:
  DISCORD_WEBHOOK_N225    #日経225（セクター資金移動・ローテーション・朝のテーマ・速報ランキング など）
  DISCORD_WEBHOOK_FX      #ドル円（指標リマインド・決済リマインド）
  DISCORD_WEBHOOK_NEWS    #速報（要人発言・介入ニュース）
  DISCORD_WEBHOOK_MARKET  #マーケット（朝のマーケット・概況・週末）
  DISCORD_WEBHOOK_TDNET / DISCORD_WEBHOOK_WEEKLY / DISCORD_WEBHOOK_RANKING
kind は "n225,market" のようにカンマ区切りで優先順を書ける。
"""
from __future__ import annotations

import os
import time

import requests


def webhook(kind: str | None = None) -> str | None:
    for k in (kind or "").split(","):
        k = k.strip()
        if not k:
            continue
        v = os.environ.get(f"DISCORD_WEBHOOK_{k.upper()}")
        if v:
            return v
    return os.environ.get("DISCORD_WEBHOOK_URL") or None


def send(embeds: list[dict], username: str, kind: str | None = None, content: str | None = None) -> bool:
    url = webhook(kind)
    if not url:
        print("Discord Webhook 未設定のため送信スキップ")
        return False
    # Discordは1メッセージ最大10 embed
    for i in range(0, len(embeds), 10):
        for attempt in range(3):
            body = {"username": username, "embeds": embeds[i:i + 10]}
            if content and i == 0:
                body["content"] = content  # スマホのプッシュ通知に出る本文
            r = requests.post(url, json=body, timeout=30)
            if r.status_code == 429:  # レート制限
                time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
                continue
            print("Discord:", r.status_code, r.text[:200])
            r.raise_for_status()
            break
        time.sleep(1)
    return True


def send_text(text: str, username: str, kind: str | None = None) -> bool:
    """カード（左の色の線）なしの普通の文章で送る。1通2000文字の上限を超えたら空行の位置で分ける"""
    url = webhook(kind)
    if not url:
        print("Discord Webhook 未設定のため送信スキップ")
        return False
    for part in split_text(text):
        for _ in range(3):
            r = requests.post(url, json={"username": username, "content": part}, timeout=30)
            if r.status_code == 429:  # レート制限
                time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
                continue
            print("Discord:", r.status_code, r.text[:200])
            r.raise_for_status()
            break
        else:
            raise RuntimeError("Discordのレート制限で送信できませんでした")
        time.sleep(1)
    return True


def split_text(text: str, limit: int = 1900) -> list[str]:
    out, cur = [], ""
    for b in text.split("\n\n"):
        if cur and len(cur) + len(b) + 2 > limit:
            out.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + b
    return out + [cur]
