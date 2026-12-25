# -*- coding: utf-8 -*-
"""Временный запуск бота на ПК, пока не работает хостинг. Запускать ИЗ ОТДЕЛЬНОЙ папки-копии репозитория.

  python tools/run_pc.py          — обновить код, проверить токен и базу, запустить бота и следить за ним
  python tools/run_pc.py check    — только проверить готовность (значения ключей не показывает)
  … --old-base                    — запуститься, даже если база старше суток (всё, что было позже, бот не увидит)

Нужно: .env с DISCORD_TOKEN и свежая база — family.db рядом с bot.py или копия family-ГГГГ-ММ-ДД.zip, которую бот
присылает владельцу в ЛС (ищем в «Загрузках»; новее базы в папке — берём её, прежнюю откладываем). Без базы НЕ запускаемся: пустая заново наставила бы каналов и панелей.
Двух ботов с одним токеном не допускаем: ожил хостинг — бот на ПК выключается и говорит, какой файл перенести на хостинг, чтобы
записанное на ПК не пропало (это же — в журнале run_pc.log)."""
import datetime as dt
import glob
import hashlib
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
LOG = os.path.join(ROOT, "run_pc.log")
LIBS = os.path.join(ROOT, ".local", "pc_libs.sha")  # какой requirements.txt уже поставлен на этом ПК
FRESH_DAYS = 1
OLD_KEY = "--old-base"


def say(text):
    print(f"[{dt.datetime.now():%H:%M:%S}] {text}", flush=True)


def note(text):
    """Важное: на экран и в журнал — окно закроют, а файл останется."""
    say(text)
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"{dt.datetime.now():%Y-%m-%d %H:%M:%S} {text}\n")
    except OSError as e:
        say(f"журнал {LOG} не записался: {e}")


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


def last_write(path):
    """Когда бот последний раз писал в эту базу (unix) или 0. Дата самого файла не годится: распаковали — она новая."""
    found = []
    try:
        c = sqlite3.connect(path)
    except sqlite3.Error:
        return 0
    try:
        for sql in ("SELECT MAX(CAST(value AS INTEGER)) FROM guild_settings WHERE key='voice:alive'",  # раз в минуту
                    "SELECT MAX(ts) FROM voice_ev", "SELECT MAX(ts) FROM member_log", "SELECT MAX(end) FROM voice_sess",
                    "SELECT CAST(strftime('%s', MAX(last_seen)) AS INTEGER) FROM activity"):
            try:
                found.append(int(c.execute(sql).fetchone()[0] or 0))
            except (sqlite3.Error, TypeError, ValueError):
                continue  # в этой версии базы такой таблицы ещё нет
    finally:
        c.close()
    return max(found, default=0)


def find_copy(folder):
    """Самая свежая копия из ЛС (дата — в имени, за один день — та, что скачана позже) → (путь, дата) или None."""
    best = None
    for p in glob.glob(os.path.join(folder, "family-20*.zip")):
        try:
            key = (dt.date.fromisoformat(os.path.basename(p)[7:17]), os.path.getmtime(p))
        except (ValueError, OSError):
            continue
        if not best or key > best[0]:
            best = (key, p)
    return (best[1], best[0][0]) if best else None


def too_old(ts, what, old_ok):
    """→ None или почему на такой базе запускаться нельзя и что делать."""
    days = (time.time() - ts) / 86400
    if days <= FRESH_DAYS:
        return None
    when = f"{dt.datetime.fromtimestamp(ts):%d.%m.%Y %H:%M}"
    if old_ok:
        say(f"⚠️ запускаюсь на старой базе от {when} — так велено ключом {OLD_KEY}")
        return None
    return (f"{what} старая: последняя запись {when}, это {days:.0f} дн. назад. Всё, что было позже (заявки, казна, выговоры), "
            "бот не увидит. Скачай из ЛС бота самый свежий family-….zip в «Загрузки» и запусти снова. "
            f"Новее копии нет — запусти с ключом {OLD_KEY}")


def set_aside():
    """Прежнюю базу не стираем: вместе с её журналом (-wal, -shm) — в сторону. → новое имя."""
    name = os.path.join(os.path.dirname(DB), f"family-old-{dt.datetime.now():%Y%m%d-%H%M%S}.db")
    for tail in ("", "-wal", "-shm"):
        if os.path.exists(DB + tail):
            os.replace(DB + tail, name + tail)
    return name


def take_db(folder, old_ok=False):
    """База готова? Берём свою или копию из «Загрузок», если она новее. → None или что не так."""
    own = 0.0
    if os.path.exists(DB):
        if not good_db(DB):
            return "family.db в папке пустая или битая — убери её"
        own = last_write(DB) or os.path.getmtime(DB)
    got = find_copy(folder)
    if not got:
        return too_old(own, "база в папке", old_ok) if own else "нет базы: скачай из ЛС бота последний family-….zip в «Загрузки»"
    path, day = got
    tmp = DB + ".tmp"
    try:
        with zipfile.ZipFile(path) as z, open(tmp, "wb") as f:
            f.write(z.read("family.db"))
        good = good_db(tmp)
        # в совсем старых копиях отметок нет — тогда верим дате в имени (до конца того дня)
        ts = last_write(tmp) or dt.datetime.combine(day, dt.time(23, 59)).timestamp()
        if own and (not good or ts <= own):  # своя свежее: бот уже работал здесь после этой копии
            return too_old(own, "база в папке", old_ok)
        bad = too_old(ts, "копия", old_ok) if good else "в копии нет данных семьи"
        if bad:
            return bad
        if own:
            say(f"копия из «Загрузок» новее базы в папке — прежняя отложена: {set_aside()}")
        os.replace(tmp, DB)
    except (zipfile.BadZipFile, KeyError) as e:
        return too_old(own, "база в папке", old_ok) if own else f"копия {os.path.basename(path)} не читается: {e}"
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    say(f"база взята из копии за {day:%d.%m.%Y}")
    return None


def hand_over(since):
    """Хостинг ожил. Он работает на СВОЕЙ базе: всё, что записано на ПК, там не появится, пока базу не перенесут.
    since — с какого времени бот работал на ПК (0 — не запускался). → путь к файлу для переноса или None."""
    last = last_write(DB) if since else 0
    if last <= since:
        return None
    folder = os.path.join(os.path.dirname(DB), "backups")  # в .gitignore: база в публичный репозиторий не попадёт
    name = os.path.join(folder, f"family-pc-{dt.datetime.now():%Y-%m-%d-%H%M}.zip")
    try:
        sys.path.insert(0, ROOT)
        from cogs.daily import make_backup  # без паролей и ключей: файл пойдёт через Discord
        os.makedirs(folder, exist_ok=True)
        with open(name, "wb") as f:
            f.write(make_backup(DB).getbuffer())
    except (ImportError, OSError, sqlite3.Error) as e:
        note(f"⚠️ копию для переноса сделать не вышло ({e}). База ПК цела: {DB} — перенеси её на хостинг вместо тамошней "
             "family.db, пока бот там остановлен")
        return None
    note(f"❗ БАЗА НА ПК НОВЕЕ, ЧЕМ НА ХОСТИНГЕ: бот работал здесь с {dt.datetime.fromtimestamp(since):%d.%m %H:%M} "
         f"до {dt.datetime.fromtimestamp(last):%d.%m %H:%M}, и на хостинге этих записей нет.")
    note(f"❗ Перенеси файл: {name}")
    note("❗ Как: на главном сервере в Discord — /бот копия, поле «файл» — этот zip — подтвердить. Лучше сразу: то, что "
         "хостинг успеет записать до переноса, заменится.")
    return name


def last_zip():
    """Самый свежий файл для переноса на хостинг (дата — в имени) или None."""
    return max(glob.glob(os.path.join(os.path.dirname(DB), "backups", "family-pc-*.zip")), default=None)


def stop(p, by_itself=False):
    """Выключить бота и дождаться, пока он закроется: иначе последние записи не попадут в файл для переноса.
    by_itself — нажали Ctrl+C: его получил и сам бот, даём ему закрыться спокойно (ещё раз Ctrl+C — не ждём)."""
    if by_itself:
        try:
            p.wait(20)
            return
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            say("сам не закрылся — выключаю")
    p.terminate()
    try:
        p.wait(30)
    except subprocess.TimeoutExpired:
        p.kill()
        p.wait()
    sys.path.insert(0, ROOT)
    import launcher
    launcher.forgive_start()  # выключили мы, а не упал новый код


def update():
    try:
        sys.path.insert(0, ROOT)
        import launcher
        launcher.sync_git()
    except Exception as e:  # noqa: BLE001 — нет сети: запускаемся на том, что есть
        say(f"код не обновился: {e}")
    libs()


def libs():
    """Библиотеки под этот код: на хостинге их ставит загрузчик, а здесь — мы. Запоминаем список, который точно встал: сорвалась
    установка (сеть, место) — при следующем запуске попробуем снова."""
    try:
        with open(os.path.join(ROOT, "requirements.txt"), "rb") as f:
            want = hashlib.sha256(f.read()).hexdigest()
        try:
            with open(LIBS, encoding="utf-8") as f:
                if f.read().strip() == want:
                    return
        except OSError:
            pass  # ещё ни разу не ставили
        say("ставлю библиотеки из requirements.txt…")
        p = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "-r", "requirements.txt"], cwd=ROOT, timeout=900)
        if p.returncode:
            return note(f"⚠️ библиотеки не поставились (код {p.returncode}) — запускаюсь на прежних, в следующий раз попробую снова")
        os.makedirs(os.path.dirname(LIBS), exist_ok=True)
        with open(LIBS, "w", encoding="utf-8") as f:
            f.write(want)
    except (OSError, subprocess.SubprocessError) as e:
        note(f"⚠️ библиотеки не поставились: {e}")


def main():
    downloads = os.path.join(os.path.expanduser("~"), "Downloads")
    bad = [] if has_token() else ["нет токена: впиши DISCORD_TOKEN в " + os.path.join(ROOT, ".env")]
    left = None
    if host_alive():
        bad.append("бот на хостинге работает — второй запускать нельзя")
        left = last_zip()
    base = take_db(downloads, OLD_KEY in sys.argv[1:])
    if base:
        bad.append(base)
    for b in bad:
        say("❌ " + b)
    if left:
        say(f"❗ Записанное на ПК в последний раз — в файле {left} (от {dt.datetime.fromtimestamp(os.path.getmtime(left)):%d.%m.%Y %H:%M}). "
            "Если на хостинг его ещё не переносил: на главном сервере в Discord — /бот копия, поле «файл» — этот zip. "
            "То, что хостинг записал сам, при этом заменится")
    if bad or "check" in sys.argv[1:]:
        if not bad:
            say("✅ всё готово к запуску")
        return 1 if bad else 0
    env = dict(os.environ, SHVEICAR_PC="1", PYTHONUTF8="1")
    env.setdefault("WEB_PORT", "26076")  # сюда программа журнала Telegram шлёт данные, пока сайта нет
    since, p = 0.0, None
    try:
        while True:
            if host_alive():
                note("хостинг ожил — на ПК не запускаю")
                hand_over(since)
                return 0
            update()
            say("запускаю бота…")
            since = since or time.time()
            p = subprocess.Popen([sys.executable, "-u", "bot.py"], cwd=ROOT, env=env)
            seen = 0
            while p.poll() is None:
                try:
                    p.wait(60)
                except subprocess.TimeoutExpired:
                    seen = seen + 1 if host_alive() else 0
                    if seen >= 2:
                        note("хостинг ожил — выключаю бота на ПК")
                        stop(p)
                        hand_over(since)
                        return 0
            if p.returncode == 2:
                say("бот не запустился: проверь токен (сообщение выше)")
                hand_over(since)
                return 2
            say(f"бот остановился (код {p.returncode}), поднимаю снова")
            time.sleep(3 if p.returncode == 75 else 20)
    except KeyboardInterrupt:
        note("остановлено на ПК (Ctrl+C)")
        if p:
            stop(p, by_itself=True)
        hand_over(since)
        return 0


if __name__ == "__main__":
    sys.exit(main())
