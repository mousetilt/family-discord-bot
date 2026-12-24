# -*- coding: utf-8 -*-
"""Загрузчик для хостинга: при каждом старте подтягивает свежий код из GitHub и запускает bot.py.

На хосте ставится как стартовый файл (STARTUP_FILE=launcher.py). Только стандартная библиотека.
- есть git → репозиторий в этой же папке (при первом запуске создаётся на месте), код = origin/main;
- нет git → скачивает zip-архив репозитория и раскладывает поверх.
Файлы из .gitignore (база *.db, .env, логи, .local) НЕ трогаются. Любая ошибка обновления —
не повод не запускаться: бот стартует на текущем коде.

Плохой код не должен выключить бота у всех семей:
- перед установкой нового коммита спрашиваем у GitHub, прошла ли «Проверка бота» (задание CHECK_NAME в
  .github/workflows/check.yml): упала → не ставим, идёт → ждём до WAIT_MAX, GitHub не отвечает → ставим, как раньше. Код уже
  поставила панель хостинга (она умеет подтягивать GitHub сама) → проверяем так же и, если не прошёл, возвращаем последний живой;
- бот через минуту после готовности ставит отметку «этот коммит жив» (mark_alive). Упал — записывает причину (mark_crash)
  и сам зовёт загрузчик (relaunch): хостинг после двух быстрых падений подряд контейнер больше не поднимает. Новый коммит
  упал TRIES раза → возвращаем последний живой, а плохой больше не берём, пока на main не появится другой или владелец не
  разрешит (lift_ban). Просто не дошёл до отметки (остановили, перезапустили) — не доказательство: терпим STARTS таких стартов;
- библиотеки нового кода не поставились → сразу возвращаем прежний код: команда запуска хостинга сама делает pip install до
  нас и с непоставленным списком бота не запустит. Коммит не запрещаем — пробуем снова при следующем обновлении;
- возвращаться некуда — выходим с кодом 1, по кругу не запускаем.
Память между запусками — .local/launcher.json (испорчена или пропала — начинаем её заново).
"""
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.request
import zipfile

REPO = "https://github.com/mousetilt/family-discord-bot.git"
BRANCH = "main"
ZIP_URL = "https://codeload.github.com/mousetilt/family-discord-bot/zip/"  # + коммит или ветка
API = "https://api.github.com/repos/mousetilt/family-discord-bot/commits/"
CHECK_NAME = "check"  # имя задания в check.yml: другие проверки на коммите (сторож, заказы) к коду не относятся
WAIT_MAX, WAIT_STEP = 240, 15  # сколько ждать незаконченную проверку и как часто спрашивать (с)
WAIT_NONE = 60  # проверка ещё не появилась на GitHub: столько ждём, потом считаем, что её нет
RED = "проверка кода на GitHub не пройдена"
LIBS = "библиотеки не поставились"
TRIES = 2  # столько доказанных падений одного коммита — и возвращаем прежний
STARTS = 5  # столько стартов без «жив» и без «упал» (остановили руками, перезапустили контейнер)
HOME = "/home/container"  # папка бота на хостинге: там загрузчик есть всегда, даже если бота запустил ещё прежний
TURN = "SHVEICAR_TURN"  # какой это запуск после падения подряд; ставит загрузчик, при обычном старте 0
TURNS = 5  # предел на случай, когда память не записывается (нет места) и падения посчитать негде
PAUSE = 5  # пауза перед запуском после падения (с)
ROOT = os.path.dirname(os.path.abspath(__file__))


def log(msg):
    line = f"[launcher] {msg}"
    try:
        print(line, flush=True)
    except UnicodeEncodeError:  # консоль не в UTF-8 — не падаем из-за журнала
        enc = getattr(sys.stdout, "encoding", None) or "ascii"
        print(line.encode(enc, "replace").decode(enc, "replace"), flush=True)


def git(*args, timeout=180):
    p = subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)}: {(p.stderr or p.stdout).strip()[-400:]}")
    return p.stdout.strip()


# ---------- память между запусками ----------
def _state_path():
    return os.path.join(ROOT, ".local", "launcher.json")


def load_state():
    """good — последний живой коммит, bad — который не поднялся, zip — что разложено из архива (когда нет git),
    tried/n — новый коммит и сколько раз он не доработал до отметки, crash — доказанные падения {sha, n, why}, last — чем кончилось обновление, skip — почему не ставим новое,
    libs — для какого коммита не встали библиотеки и знает ли владелец, pip — их установка для кода на диске не закончена."""
    st = {"good": "", "bad": "", "zip": "", "tried": "", "n": 0, "crash": {}, "last": {}, "skip": {}, "libs": {},
          "pip": False}
    try:
        with open(_state_path(), encoding="utf-8") as f:
            raw = json.load(f)
    except FileNotFoundError:
        return st
    except (OSError, ValueError) as e:
        log(f"⚠️ память загрузчика не читается, начинаю заново: {e}")
        return st
    if isinstance(raw, dict):
        st.update({k: raw[k] for k, v in st.items() if type(raw.get(k)) is type(v)})
    return st


def save_state(st):
    path = _state_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False)
        os.replace(path + ".tmp", path)
    except OSError as e:
        log(f"⚠️ память загрузчика не записалась: {e}")


def _has_repo():
    return bool(shutil.which("git")) and os.path.isdir(os.path.join(ROOT, ".git"))


def _rev(ref):
    try:
        return git("rev-parse", "--verify", "-q", ref + "^{commit}")
    except (RuntimeError, OSError, subprocess.SubprocessError):
        return ""


def current():
    """Коммит, на котором сейчас код, или пустая строка."""
    return _rev("HEAD") if _has_repo() else load_state()["zip"]


def count_start():
    """Бот сейчас запустится: если код новый, это ещё одна попытка."""
    st, cur = load_state(), current()
    if not cur:
        return
    if cur == st["good"]:
        st["tried"], st["n"] = "", 0
    else:
        st["tried"], st["n"] = cur, (st["n"] + 1 if st["tried"] == cur else 1)
    save_state(st)


def forgive_start():
    """Бот не поднялся не из-за кода (нет токена, лежит Discord, остановили руками) — попытку не считаем."""
    st = load_state()
    if st["n"] > 0:
        st["n"] -= 1
        save_state(st)


def crashes(st, sha):
    """Сколько раз подряд этот коммит доказанно упал."""
    c = st["crash"]
    return c["n"] if sha and c.get("sha") == sha and isinstance(c.get("n"), int) else 0


def mark_crash(why):
    """Бот упал из-за кода. Этот старт объяснён — среди неясных его не считаем."""
    forgive_start()
    st, cur = load_state(), current()
    if cur:
        st["crash"] = {"sha": cur, "n": crashes(st, cur) + 1, "why": " ".join(str(why).split())[:200]}
        save_state(st)


def _turn():
    try:
        return int(os.environ.get(TURN) or 0)
    except ValueError:
        return 0


def relaunch():
    """После падения запустить загрузчик на месте этого процесса. Вернулась — нельзя: на ПК ботом управляет run_pc.py,
    запущенный без загрузчика бот (start.bat) чужую папку обновлять не должен, а по кругу не ходим."""
    if os.environ.get("SHVEICAR_PC") or (TURN not in os.environ and ROOT != HOME):
        return
    if _turn() >= TURNS:
        return log(f"бот упал {TURNS + 1} раз подряд — останавливаюсь, смотри ошибку выше")
    os.environ[TURN] = str(_turn() + 1)
    log(f"бот упал — через {PAUSE} с запускаю загрузчик ещё раз")
    time.sleep(PAUSE)
    sys.stderr.flush()
    try:
        os.execv(sys.executable, [sys.executable, "-u", os.path.join(ROOT, "launcher.py")])
    except OSError as e:
        log(f"⚠️ загрузчик не запустился: {e}")


def lift_ban():
    """Владелец разрешил попробовать не поднявшийся код ещё раз — считаем падения заново."""
    st = load_state()
    st.update(bad="", tried="", n=0, crash={})
    save_state(st)


def mark_alive():
    """Зовёт сам бот через минуту после готовности: этот коммит рабочий, к нему можно возвращаться."""
    if TURN in os.environ:
        os.environ[TURN] = "0"  # поработал — следующее падение будет первым
    st, cur = load_state(), current()
    if not cur:
        return
    if st["pip"] and cur != st["good"]:  # работает на прежних библиотеках: возвращаться к такому коду нельзя
        st.update(tried="", n=0, crash={})
        return save_state(st)
    if cur != st["good"]:
        st["last"] = {"result": "ok", "sha": cur, "ts": int(time.time())}
        st["bad"] = ""
    st.update(good=cur, tried="", n=0, crash={})
    save_state(st)


def mark_told(what="last"):
    """Владелец узнал о возврате (last), о непоставленных библиотеках (libs) или коде (skip) — второй раз не пишем."""
    st = load_state()
    st[what]["told"] = True
    save_state(st)


# ---------- «Проверка бота» на GitHub ----------
def _api(path, accept="application/vnd.github+json"):
    req = urllib.request.Request(API + path, headers={"User-Agent": "shveicar-launcher", "Accept": accept})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.read().decode("utf-8")


def check_state(sha):
    """Прошёл ли коммит проверку: ok · bad · wait (идёт) · none (ещё не началась или её нет) · unknown (GitHub молчит).
    Спрашиваем только своё задание: сторож каждые 10 минут добавляет к коммиту свой запуск, и за день они вытеснили бы
    «check» с первой страницы ответа. Коммит, уже отмеченный упавшим, без свежего ответа остаётся упавшим."""
    skip = load_state()["skip"]
    red = skip.get("sha") == sha and skip.get("why") == RED
    try:
        found = json.loads(_api(f"{sha}/check-runs?check_name={CHECK_NAME}&per_page=100"))["check_runs"]
        runs = [r for r in found if r["name"] == CHECK_NAME]
        if not runs:
            return "bad" if red else "none"
        if any(r["status"] != "completed" for r in runs):
            return "wait"
        return "ok" if all(r["conclusion"] in ("success", "neutral", "skipped") for r in runs) else "bad"
    except Exception as e:  # noqa: BLE001 — нет сети, лимит запросов, другой формат ответа: решает вызывающий
        log(f"⚠️ не узнал результат проверки на GitHub: {type(e).__name__}: {e}")
        return "bad" if red else "unknown"


def may_install(sha):
    """→ пустая строка (можно ставить) или почему нельзя. Незаконченную проверку ждёт."""
    start, waiting = time.monotonic(), False
    while True:
        res, spent = check_state(sha), time.monotonic() - start
        if res == "ok":
            return ""
        if res == "bad":
            return RED
        if res == "unknown" and not waiting:
            log("ставлю без результата проверки")
            return ""
        if res == "none" and not waiting and spent >= WAIT_NONE:
            log("проверки для этого коммита нет — ставлю без неё")
            return ""
        if spent + WAIT_STEP > WAIT_MAX:
            return "проверка кода на GitHub ещё не закончилась"
        if res == "wait" and not waiting:
            waiting = True
            log("проверка кода на GitHub ещё идёт — жду…")
        time.sleep(WAIT_STEP)


# ---------- установка и возврат ----------
def _previous():
    """Живого коммита ещё не запомнили (первое обновление с этим загрузчиком) — тот, что стоял до последнего."""
    return _rev("ORIG_HEAD") if _has_repo() else ""


def _own():
    """Загрузчик, который лежит на диске сейчас, или None."""
    try:
        with open(os.path.join(ROOT, "launcher.py"), "rb") as f:
            return f.read()
    except OSError:
        return None


def _go_back(install, sha, own):
    """Вернуть прежний код, но загрузчик оставить нынешний (own): прежний может не знать ни про запрет на плохой код,
    ни про проверку на GitHub — и на следующем же старте поставил бы плохой код снова."""
    install(sha)
    if own is None or own == _own():
        return
    path = os.path.join(ROOT, "launcher.py")
    try:
        with open(path + ".tmp", "wb") as f:
            f.write(own)
        os.replace(path + ".tmp", path)
    except OSError as e:  # код уже вернули — это главное
        log(f"⚠️ новый загрузчик на диске не остался: {e}")


def _sync(latest, install):
    """latest() → свежий коммит на main; install(коммит) — поставить его код."""
    cur, new = current(), ""
    try:
        new = latest()
    except Exception as e:  # noqa: BLE001 — нет связи с GitHub: возврат на рабочий код всё равно возможен
        log(f"⚠️ GitHub недоступен: {e}")
    st = load_state()
    fell, lost = crashes(st, cur), st["n"] if st["tried"] == cur else 0
    failing = bool(cur) and cur != st["good"] and (cur == st["bad"] or fell >= TRIES or lost >= STARTS)
    why_bad = str(st["crash"].get("why") or "") if fell else "ни разу не доработал до отметки «жив»"
    if failing and st["bad"] != cur:
        log(f"⚠️ код {cur[:7]} не поднялся: {why_bad}")
        st["bad"] = cur
        save_state(st)
    if new and new == cur:
        # панель хостинга может поставить свежий код сама, ещё до нас: проверку GitHub он тогда не проходил — спрашиваем сейчас
        why = may_install(cur) if st["good"] and cur != st["good"] and not failing else ""
        if why:
            log(f"код {cur[:7]} уже стоит, но запускать его не буду: {why}")
            failing, why_bad = True, why
        else:
            log(f"код актуален ({new[:7]})")
        if st["skip"]:
            st["skip"] = {}
            save_state(st)
    elif new and new == st["bad"]:
        log(f"новый код {new[:7]} уже не поднялся — жду на GitHub другой")
    elif new:
        # нет bot.py — запускать пока нечего, выбирать не из чего
        why = may_install(new) if os.path.isfile(os.path.join(ROOT, "bot.py")) else ""
        was, st["skip"] = st["skip"], {"sha": new, "why": why} if why else {}
        if not why:
            try:
                install(new)
            except Exception as e:  # владелец нажал «Обновить» и ждёт — бот после старта скажет ему, почему не вышло
                st["skip"] = {"sha": new, "why": f"не поставился: {str(e)[:200]}", "fail": True,
                              "told": was.get("sha") == new and was.get("told") is True}
                save_state(st)
                raise
            log(f"код обновлён: {cur[:7] or '—'} → {new[:7]}")
        save_state(st)
        if not why:
            return
        log(f"новый код {new[:7]} не ставлю: {why}")
    if not failing:
        return
    back = st["good"] or _previous()
    if not back or back == cur:
        return log("возвращаться некуда: рабочего кода не запомнено")
    _go_back(install, back, _own())
    st["good"] = back  # сразу: прежний код может быть старым и отметку «жив» сам не поставит
    st["last"] = {"result": "back", "sha": cur, "to": back, "ts": int(time.time()), "told": False,
                  "why": why_bad}
    save_state(st)
    log(f"вернул рабочий код: {cur[:7]} → {back[:7]}")


def _git_latest():
    git("fetch", "-q", "origin", BRANCH, timeout=300)
    return git("rev-parse", f"origin/{BRANCH}")


def _git_install(sha):
    # замок остался от git, который убили вместе с контейнером: других git при старте нет, а с ним reset не работает никогда
    for name in ("index.lock", "HEAD.lock"):
        path = os.path.join(ROOT, ".git", name)
        if os.path.exists(path):
            log(f"⚠️ убираю забытый .git/{name}")
            os.remove(path)
    # reset --hard меняет только отслеживаемые файлы; игнорируемые (.db, .env, .local) не трогает
    git("reset", "-q", "--hard", sha)


def sync_git():
    if not os.path.isdir(os.path.join(ROOT, ".git")):
        log("первый запуск: превращаю папку в git-репозиторий (база и .env остаются)…")
        git("init", "-q")
        git("remote", "add", "origin", REPO)
    try:
        _sync(_git_latest, _git_install)
    finally:
        count_start()


def zip_latest():
    try:
        return _api(BRANCH, "application/vnd.github.sha").strip()
    except (OSError, ValueError):
        if load_state()["bad"]:  # не зная коммита, можно снова поставить тот, что не поднялся
            raise
        return BRANCH


def _zip_install(ref):
    log("git не найден — скачиваю архив репозитория…")
    with urllib.request.urlopen(ZIP_URL + (f"refs/heads/{ref}" if ref == BRANCH else ref), timeout=120) as r:
        data = r.read()
    root_real = os.path.realpath(ROOT)
    n = 0
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        for info in z.infolist():
            parts = info.filename.split("/", 1)
            if len(parts) < 2 or not parts[1] or info.is_dir():
                continue
            dest = os.path.realpath(os.path.join(ROOT, parts[1]))
            if not dest.startswith(root_real + os.sep):  # защита от путей вида ../
                continue
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with z.open(info) as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out)
            n += 1
    log(f"архив разложен: {n} файлов")


def sync_zip():
    def install(ref):
        _zip_install(ref)
        done["zip"] = "" if ref == BRANCH else ref
    done = {}
    try:
        _sync(zip_latest, install)
    finally:
        if done:
            save_state({**load_state(), **done})
        count_start()


def req_hash():
    try:
        with open(os.path.join(ROOT, "requirements.txt"), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


def _pip(upgrade=True):
    """Поставить библиотеки из requirements.txt → получилось ли."""
    try:
        p = subprocess.run([sys.executable, "-m", "pip", "install", "--disable-pip-version-check", *(["-U"] if upgrade else []),
                            "--prefix", ".local", "-r", "requirements.txt"], cwd=ROOT, timeout=900)
    except Exception as e:  # noqa: BLE001 — не дождались или pip не запустился: решает вызывающий
        log(f"⚠️ pip не отработал: {e}")
        return False
    if p.returncode:
        log(f"⚠️ pip закончил с ошибкой (код {p.returncode})")
    return not p.returncode


def _install(sha):
    if _has_repo():
        return _git_install(sha)
    _zip_install(sha)
    save_state({**load_state(), "zip": sha})


def _install_libs(prev, own):
    """Библиотеки для кода, который сейчас на диске. Не встали — вернуть прежний код (prev, а если он не запускался —
    последний живой), чтобы requirements.txt снова совпадал с тем, что стоит."""
    ok, st, cur = _pip(), load_state(), current()
    if ok:
        if st["pip"] or st["libs"]:
            st.update(pip=False, libs={})
            save_state(st)
        return
    back = st["good"] if prev == st["bad"] else prev
    if back and back != cur:
        try:
            _go_back(_install, back, own)
        except Exception as e:  # noqa: BLE001 — например, нет места: работаем на том, что есть
            log(f"⚠️ не смог вернуть прежний код: {e}")
        else:
            log(f"{LIBS} — вернул прежний код: {cur[:7]} → {back[:7]}")
            st = load_state()
            told = st["libs"].get("told") is True and st["libs"].get("sha") == cur
            # установка могла сорваться на полпути — проверяем, что прежние библиотеки целы; стоят — сеть не нужна
            st.update(skip={"sha": cur, "why": LIBS}, libs={"sha": cur, "told": told}, tried="", n=0, pip=not _pip(upgrade=False))
            save_state(st)
            return count_start()
    st["pip"] = True
    save_state(st)
    log("запускаюсь на тех библиотеках, что стоят; при следующем старте попробую ещё раз")


def main():
    own, prev, before = _own(), "", req_hash()
    try:
        prev = current()
        if shutil.which("git"):
            sync_git()
        else:
            sync_zip()
    except Exception as e:
        log(f"⚠️ обновиться не удалось, запускаюсь на текущем коде: {e}")
    if req_hash() != before or load_state()["pip"]:
        log("ставлю библиотеки из requirements.txt…")
        _install_libs(prev, own)
    if _turn() and crashes(load_state(), current()) >= TRIES:
        log("бот упал снова, а вернуться не к чему — останавливаюсь, смотри ошибку выше")
        sys.exit(1)
    log("запускаю бота…")
    os.environ.setdefault(TURN, "0")
    os.chdir(ROOT)
    os.execv(sys.executable, [sys.executable, "-u", os.path.join(ROOT, "bot.py")])


if __name__ == "__main__":
    main()
