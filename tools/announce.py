# -*- coding: utf-8 -*-
"""Объявления через API бота (core/webapi.py) — этим пользуется Claude на ПК владельца.

Ключ (НИКОГДА не печатается): переменная SHVEICAR_API_KEY, файл .local/bot_api.txt в папке проекта или самый свежий
«Загрузки/shveicar_api_key*.txt» (так его скачивает сайт: «Бот» → «Ключ для Claude»). Адрес — SHVEICAR_URL или
https://shveicar.apps.bot-hosting.cloud.

  python tools/announce.py me
  python tools/announce.py draft --guild 123 --title "…" --text-file text.txt [--image ai|plain|url|file|none]
                                 [--url https://…] [--file картинка.jpg] [--ping ""|news|here|everyone|member,newbie] [--channel 456] [--kind НОВОСТИ]
      ping по рангам: newbie, member, senior — один или несколько через запятую; кого позовёт — поле who в ответе
  python tools/announce.py show 7          python tools/announce.py image 7 out.png
  python tools/announce.py edit 7 --title "…" [--text-file …] [--ping …] [--channel …]
  python tools/announce.py redraw 7 --image ai|plain|url|none [--url …]
  python tools/announce.py fix 7 --text-file text.txt [--title "…"]      — исправить УЖЕ опубликованное, без нового пинга
  python tools/announce.py publish 7       python tools/announce.py cancel 7       python tools/announce.py list
"""
import argparse
import base64
import glob
import json
import os
import sys
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
URL = os.environ.get("SHVEICAR_URL", "https://shveicar.apps.bot-hosting.cloud").rstrip("/")


def key():
    k = os.environ.get("SHVEICAR_API_KEY", "").strip()
    if k:
        return k
    paths = [os.path.join(ROOT, ".local", "bot_api.txt")]
    paths += sorted(glob.glob(os.path.join(os.path.expanduser("~"), "Downloads", "shveicar_api_key*.txt")),
                    key=os.path.getmtime, reverse=True)
    for p in paths:
        try:
            with open(p, encoding="utf-8") as f:
                line = f.readline().strip()
            if line.startswith("shv_"):
                return line
        except OSError:
            continue
    sys.exit("Нет ключа: сайт → «Бот» → «🔑 Создать ключ» (файл скачается в «Загрузки»).")


def call(path, body=None, raw=False):
    data = json.dumps(body, ensure_ascii=False).encode() if body is not None else None
    req = urllib.request.Request(URL + path, data=data, method="POST" if body is not None else "GET",
                                 headers={"Authorization": "Bearer " + key(), "Content-Type": "application/json",
                                          "User-Agent": "shveicar-announce/1"})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            out = r.read()
    except urllib.error.HTTPError as e:
        out = e.read()
        try:
            sys.exit("Ошибка: " + json.loads(out).get("error", str(e)))
        except ValueError:
            sys.exit(f"Ошибка {e.code}")
    return out if raw else json.loads(out)


def text_arg(a):
    if getattr(a, "text_file", None):
        with open(a.text_file, encoding="utf-8") as f:
            return f.read()
    return a.text


def file_arg(a):
    """--file → картинка в запросе (base64)."""
    if not getattr(a, "file", None):
        return {}
    with open(a.file, "rb") as f:
        return {"image_data": base64.b64encode(f.read()).decode()}


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("me")
    sub.add_parser("list")
    for name in ("draft", "edit"):
        s = sub.add_parser(name)
        if name == "edit":
            s.add_argument("id", type=int)
        else:
            s.add_argument("--guild", required=True)
            s.add_argument("--image", default="none")
            s.add_argument("--url")
            s.add_argument("--file", help="своя картинка (вместе с --image file)")
        s.add_argument("--title")
        s.add_argument("--text")
        s.add_argument("--text-file")
        s.add_argument("--ping", help="news, here, everyone или ранги через запятую: newbie, member, senior")
        s.add_argument("--channel")
        s.add_argument("--kind")
        s.add_argument("--style", choices=["fun", "serious"], help="обложка: весёлая (по умолчанию) или строгая")
        s.add_argument("--art", help="стиль рисунка: comic toon3d flat retro clay neon anime paper (по умолчанию — свой)")
        if name == "edit":
            s.add_argument("--redraw", action="store_true", help="перерисовать обложку ИИ под новый заголовок")
    for name in ("show", "publish", "cancel"):
        sub.add_parser(name).add_argument("id", type=int)
    s = sub.add_parser("fix", help="исправить уже опубликованное объявление в том же сообщении")
    s.add_argument("id", type=int)
    s.add_argument("--title")
    s.add_argument("--text")
    s.add_argument("--text-file")
    s = sub.add_parser("image")
    s.add_argument("id", type=int)
    s.add_argument("out")
    s = sub.add_parser("redraw")
    s.add_argument("id", type=int)
    s.add_argument("--image", default="ai")
    s.add_argument("--url")
    s.add_argument("--file", help="своя картинка (вместе с --image file)")
    s.add_argument("--style", choices=["fun", "serious"])
    s.add_argument("--art")
    a = p.parse_args()
    if a.cmd == "me":
        res = call("/api/v1/me")
    elif a.cmd == "list":
        res = call("/api/v1/drafts")
    elif a.cmd in ("draft", "edit"):
        body = {k: v for k, v in {"title": a.title, "text": text_arg(a), "ping": a.ping, "channel_id": a.channel,
                                  "kind": a.kind, "style": a.style,
                                  "art": a.art}.items() if v is not None}
        if a.cmd == "draft":
            body.update(guild_id=a.guild, image=a.image, image_url=a.url, **file_arg(a))
            res = call("/api/v1/drafts", body)
        else:
            if a.redraw:
                body["redraw"] = True
            res = call(f"/api/v1/drafts/{a.id}/edit", body)
    elif a.cmd == "fix":
        res = call(f"/api/v1/drafts/{a.id}/fix", {k: v for k, v in {"title": a.title, "text": text_arg(a)}.items() if v is not None})
    elif a.cmd == "show":
        res = call(f"/api/v1/drafts/{a.id}")
    elif a.cmd == "image":
        with open(a.out, "wb") as f:
            f.write(call(f"/api/v1/drafts/{a.id}/image", raw=True))
        res = {"ok": True, "saved": a.out}
    elif a.cmd == "redraw":
        res = call(f"/api/v1/drafts/{a.id}/image", {"image": a.image, "image_url": a.url, "style": a.style,
                                                       "art": a.art, **file_arg(a)})
    else:
        res = call(f"/api/v1/drafts/{a.id}/{a.cmd}", {})
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
