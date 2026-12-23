# -*- coding: utf-8 -*-
"""Внешний сторож: жив ли Швейцар на хостинге. Запускает GitHub Actions (.github/workflows/watch.yml) раз в 10 минут.

Сам бот о своём простое сказать не может: хостинг не оплачен или упал — молчит и он. Поэтому снаружи спрашиваем
/health. Не ответил на две проверки подряд (по 3 попытки, между проверками 4 минуты) → задача на GitHub с меткой
bot-down, GitHub сам пришлёт письмо владельцу. Ожил → в задачу пишем, сколько лежал, и закрываем её.
Открытая задача и есть память сторожа: пока она открыта, новых не заводим. Если задан секрет WATCH_WEBHOOK (вебхук
канала Discord) — то же сообщение приходит и туда. Только стандартная библиотека."""
import http.client
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

URL = "https://shveicar.apps.bot-hosting.cloud/health"
LABEL = "bot-down"
TRIES, PAUSE, SECOND = 3, 10, 240  # попыток в проверке, пауза между ними, пауза до второй проверки (с)
AGENT = "shveicar-watch"
SINCE = re.compile(r"<!-- down-since:(\d+) -->")


def fetch(url, method="GET", payload=None, headers=None, timeout=15):
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method, headers={
        "User-Agent": AGENT, "Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def once(url):
    """Одна попытка → "" (жив) или причина."""
    try:
        body = fetch(url)
    except urllib.error.HTTPError as e:
        return f"сайт бота отвечает ошибкой {e.code}"
    except (OSError, ValueError, http.client.HTTPException) as e:  # сюда входят таймаут, обрыв и «адрес не найден»
        return f"сайт бота не открывается ({type(getattr(e, 'reason', None) or e).__name__})"
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not data.get("ok"):
        return "по адресу бота отвечает не Швейцар, а заглушка хостинга"
    return "" if data.get("ready", True) else "программа запущена, но не подключена к Discord"


def check(url, sleep=time.sleep):
    """Проверка из нескольких попыток → "" (жив) или последняя причина."""
    why = ""
    for i in range(TRIES):
        if i:
            sleep(PAUSE)
        why = once(url)
        if not why:
            return ""
    return why


def msk(ts):
    return time.strftime("%d.%m %H:%M", time.gmtime(ts + 3 * 3600)) + " МСК"


def span(sec):
    m = max(1, int(sec) // 60)
    d, h, m = m // 1440, m % 1440 // 60, m % 60
    return " ".join(x for x in (f"{d} дн" if d else "", f"{h} ч" if h else "", f"{m} мин" if m or not (d or h) else "") if x)


def run(probe, api, tell, clock=time.time, sleep=time.sleep):
    """probe() → "" или причина; api(метод, путь от репозитория, данные) — GitHub; tell(текст) — Discord."""
    seen = int(clock())
    why = probe()
    issue = next((i for i in api("GET", f"/issues?labels={LABEL}&state=open&per_page=20") if "pull_request" not in i), None)
    if not why:
        if not issue:
            return "жив"
        m = SINCE.search(issue.get("body") or "")
        text = "✅ Швейцар снова отвечает." + (f" Не работал {span(clock() - int(m.group(1)))}." if m else "")
        api("POST", f"/issues/{issue['number']}/comments", {"body": text})
        api("PATCH", f"/issues/{issue['number']}", {"state": "closed"})
        tell(text)
        return text
    if issue:
        return f"всё ещё не отвечает: {why}"
    sleep(SECOND)  # одна неудача — ещё не простой: бот мог перезапускаться
    why = probe()
    if not why:
        return "моргнул, но жив"
    title = f"Швейцар не отвечает с {msk(seen)}"
    hint = "Проверь хостинг: https://bot-hosting.net — продлён ли тариф и запущен ли сервер."
    api("POST", "/issues", {"title": title, "labels": [LABEL], "body":
        f"Причина: {why}.\n\n{hint}\n\nКогда бот оживёт, сторож сам напишет сюда, сколько он лежал, и закроет задачу.\n"
        f"<!-- down-since:{seen} -->"})
    tell(f"🔴 {title}: {why}.\n{hint}")
    return title


def main():
    repo, token = os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_TOKEN"]
    hook, url = os.environ.get("WATCH_WEBHOOK", "").strip(), os.environ.get("WATCH_URL", "").strip() or URL

    def api(method, path, payload=None):
        body = fetch(f"https://api.github.com/repos/{repo}{path}", method, payload, {
            "Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}, 30)
        return json.loads(body or b"{}")

    def tell(text):
        if not hook:
            return
        try:
            fetch(hook, "POST", {"content": text, "allowed_mentions": {"parse": []}})
        except (OSError, ValueError, http.client.HTTPException) as e:  # адрес вебхука — секрет, в журнал его не пишем
            print(f"::warning::В Discord написать не вышло: {type(e).__name__} {getattr(e, 'code', '')}")
    print(run(lambda: check(url), api, tell))


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    main()
