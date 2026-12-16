# -*- coding: utf-8 -*-
"""Временный запуск бота на ПК, пока не работает хостинг. Запускать ИЗ ОТДЕЛЬНОЙ папки-копии репозитория.

  python tools/run_pc.py          — обновить код, проверить токен и базу, запустить бота и следить за ним
  python tools/run_pc.py check    — только проверить готовность (значения ключей не показывает)

Нужно: .env с DISCORD_TOKEN и свежая база — family.db рядом с bot.py или копия family-ГГГГ-ММ-ДД.zip, которую бот
присылает владельцу в ЛС (ищем в «Загрузках»). Без базы НЕ запускаемся: пустая заново наставила бы каналов и панелей.
Двух ботов с одним токеном не допускаем: ожил хостинг — бот на ПК выключается."""
import datetime as dt
import glob
import os
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
import zipfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB = os.path.join(ROOT, "family.db")
HOST = os.getenv("SHVEICAR_URL", "https://shveicar.apps.bot-hosting.cloud") + "/status"
FRESH_DAYS = 3


def say(text):
    print(f"[{dt.datetime.now():%H:%M:%S}] {text}", flush=True)


def host_alive():
    try:
        req = urllib.request.Request(HOST, headers={"User-Agent": "shveicar-pc/1"})
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.status == 200
    except (urllib.error.URLError, OSError):
        return False


def has_token(path=None):
    if os.getenv("DISCORD_TOKEN", "").strip():
        return True
    try:
        with open(path or os.path.join(ROOT, ".env"), encoding="utf-8-sig") as f:
            return any(x.startswith("DISCORD_TOKEN=") and len(x.split("=", 1)[1].strip()) > 40 for x in f)
    except OSError:
        return False


def good_db(path):
    """База настоящего бота, а не пустая: есть главный сервер и настройки семьи."""
    try:
        c = sqlite3.connect(path)
        try:
            return bool(c.execute("SELECT 1 FROM settings WHERE key='home_guild'").fetchone()
                        and c.execute("SELECT COUNT(*) FROM guild_settings").fetchone()[0] > 10)
        finally:
            c.close()
    except sqlite3.Error:
        return False


def find_copy(folder):
    """Самая свежая копия из ЛС (дата — в имени) → (путь, дата) или None."""
    best = None
    for p in glob.glob(os.path.join(folder, "family-20*.zip")):
        try:
            day = dt.date.fromisoformat(os.path.basename(p)[7:17])
        except ValueError:
            continue
        if not best or day > best[1]:
            best = (p, day)
    return best


def take_db(folder):
    """База готова? Нет своей — берём копию из «Загрузок». → None или что не так."""
    if os.path.exists(DB):
        return None if good_db(DB) else "family.db в папке пустая или битая — убери её"
    got = find_copy(folder)
    if not got:
        return "нет базы: скачай из ЛС бота последний family-….zip в «Загрузки»"
    path, day = got
    if (dt.date.today() - day).days > FRESH_DAYS:
        return f"копия старая ({day:%d.%m.%Y}) — скачай из ЛС бота посвежее"
    tmp = DB + ".tmp"
    with zipfile.ZipFile(path) as z, open(tmp, "wb") as f:
        f.write(z.read("family.db"))
    if not good_db(tmp):
        os.remove(tmp)
        return "в копии нет данных семьи"
    os.replace(tmp, DB)
    say(f"база взята из копии за {day:%d.%m.%Y}")
    return None


def update():
    try:
        sys.path.insert(0, ROOT)
        import launcher
        launcher.sync_git()
    except Exception as e:  # noqa: BLE001 — нет сети: запускаемся на том, что есть
        say(f"код не обновился: {e}")


def main():
    downloads = os.path.join(os.path.expanduser("~"), "Downloads")
    bad = [] if has_token() else ["нет токена: впиши DISCORD_TOKEN в " + os.path.join(ROOT, ".env")]
    if host_alive():
        bad.append("бот на хостинге работает — второй запускать нельзя")
    base = take_db(downloads)
    if base:
        bad.append(base)
    for b in bad:
        say("❌ " + b)
    if bad or "check" in sys.argv[1:]:
        if not bad:
            say("✅ всё готово к запуску")
        return 1 if bad else 0
    env = dict(os.environ, SHVEICAR_PC="1", PYTHONUTF8="1")
    env.setdefault("WEB_PORT", "26076")  # сюда программа журнала Telegram шлёт данные, пока сайта нет
    while True:
        if host_alive():
            say("хостинг ожил — на ПК не запускаю")
            return 0
        update()
        say("запускаю бота…")
        p = subprocess.Popen([sys.executable, "-u", "bot.py"], cwd=ROOT, env=env)
        seen = 0
        try:
            while p.poll() is None:
                try:
                    p.wait(60)
                except subprocess.TimeoutExpired:
                    seen = seen + 1 if host_alive() else 0
                    if seen >= 2:
                        say("хостинг ожил — выключаю бота на ПК")
                        p.terminate()
                        p.wait(30)
                        return 0
        except KeyboardInterrupt:
            p.terminate()
            return 0
        if p.returncode == 2:
            say("бот не запустился: проверь токен (сообщение выше)")
            return 2
        say(f"бот остановился (код {p.returncode}), поднимаю снова")
        time.sleep(3 if p.returncode == 75 else 20)


if __name__ == "__main__":
    sys.exit(main())
