# -*- coding: utf-8 -*-
"""Слух без лимитов: имя бота и простые команды в войсе узнаём сами, никуда ничего не отправляя (Vosk, бесплатно, на процессоре хостинга).

Работает отдельным процессом (core/earsworker): упадёт библиотека или кончится память — пострадает только он, а бот слушает как раньше,
через Whisper. Vosk получает не свободную речь, а короткий словарь (имя, команды, слова-обманки); остальное — [unk]. Поэтому «включи
<песню>» и любую другую просьбу с именем дослушивает Whisper, а разговоры без имени никуда не уходят. Кончился бесплатный Whisper или нет
ключа — ту же фразу дослушиваем сами, без словаря (hear без words): названия слышит чуть хуже, зато без лимита.

Библиотеку и модель бот скачивает сам, один раз, с официальных страниц и со сверкой контрольных сумм (install) — в data/ears.
Мало памяти, другая система, медленный процессор, три сбоя подряд — ready=False, причина в off."""
import array
import asyncio
import hashlib
import json
import logging
import os
import platform
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path, PurePosixPath

import aiohttp

from core import config, net

log = logging.getLogger("family-bot.ears")
HOME = config.BASE_DIR / "data" / "ears"
WORKER = Path(__file__).with_name("earsworker.py")
UNK = "[unk]"
_PY = "https://files.pythonhosted.org/packages/"
# (система, процессор) → (ссылка, sha256, размер) сборки vosk 0.3.45 с pypi.org: из неё нужна только сама библиотека
LIBS = {
    ("linux", "x86_64"): (_PY + "fc/ca/83398cfcd557360a3d7b2d732aee1c5f6999f68618d1645f38d53e14c9ff/vosk-0.3.45-py3-none-manylinux_2_12_x86_64.manylinux2010_x86_64.whl",
                          "25e025093c4399d7278f543568ed8cc5460ac3a4bf48c23673ace1e25d26619f", 7173758),
    ("linux", "aarch64"): (_PY + "a4/23/3130a69fa0bf4f5566a52e415c18cd854bf561547bb6505666a6eb1bb625/vosk-0.3.45-py3-none-manylinux2014_aarch64.whl",
                           "54efb47dd890e544e9e20f0316413acec7f8680d04ec095c6140ab4e70262704", 2368543),
    ("win32", "AMD64"): (_PY + "c0/4c/deb0861f7da9696f8a255f1731bb73e9412cca29c4b3888a3fcb2a930a59/vosk-0.3.45-py3-none-win_amd64.whl",
                         "6994ddc68556c7e5730c3b6f6bad13320e3519b13ce3ed2aa25a86724e7c10ac", 13997596),
}
MODEL = ("https://alphacephei.com/vosk/models/vosk-model-small-ru-0.22.zip",
         "961d5ff98a17f4aa6de69864d0aa71fa5bac682301d2b5d17a3f24c5c99a46d4", 46236750)
NEED_MB, DISK_MB = 330, 400   # столько памяти должно быть свободно перед запуском помощника · места на диске перед установкой
REST_MAX = 0.08  # столько секунд речи без объяснения терпим; больше — в фразе было что-то ещё, пусть разбирает Whisper
START_SEC, PHRASE_SEC = 45, 12  # сколько ждём загрузку модели и ответ на фразу
SLOW, SLOW_AFTER = 1.5, 8     # считает дольше, чем звучит сама речь, в столько раз и на стольких фразах подряд — этот хостинг не тянет
FAILS = 3


def mono16k(pcm):
    """48 кГц стерео → 16 кГц моно, 16 бит."""
    s = array.array("h")
    s.frombytes(pcm[: len(pcm) // 12 * 12])
    out = array.array("h", bytes(len(s) // 6 * 2))
    for k, i in enumerate(range(0, len(s), 6)):
        out[k] = (s[i] + s[i + 1] + s[i + 2] + s[i + 3] + s[i + 4] + s[i + 5]) // 6
    return out.tobytes()


def _memory():
    """Свободно памяти, МБ (None — предела нет или не узнать)."""
    from cogs.maintenance import mem_usage
    used, limit = mem_usage()
    return (limit - used) / 1e6 if used is not None and limit else None


def unpack(path, to, pick):
    """Достать из архива нужное. pick(имя) → куда внутри to или None. Имена с выходом наружу и слишком большое — отказ."""
    total = 0
    with zipfile.ZipFile(path) as z:
        for i in z.infolist():
            where = None if i.is_dir() else pick(i.filename)
            if not where:
                continue
            parts, total = PurePosixPath(where).parts, total + i.file_size
            if not parts or ".." in parts or PurePosixPath(where).is_absolute() or ":" in where or total > 200_000_000:
                raise ValueError(f"странный архив: {i.filename[:80]}")
            f = to.joinpath(*parts)
            f.parent.mkdir(parents=True, exist_ok=True)
            with z.open(i) as src, open(f, "wb") as dst:
                shutil.copyfileobj(src, dst)
    if not total:
        raise ValueError("в архиве нет нужных файлов")


class Ears:
    def __init__(self, home=HOME):
        self.home, self.proc = home, None
        self.lock = threading.Lock()  # помощник один, а фразы приходят из разных семей
        self.off = ""        # почему больше не работаем (до перезапуска)
        self.missing = ()    # слова последнего словаря, которых модель не знает («легасов»)
        self.fails, self.count, self.speed, self.slow = 0, 0, None, 0
        self.installing, self.lib = False, None

    # ---------- установка ----------
    @property
    def installed(self):
        if self.lib is None and (self.home / "model" / "am").is_dir():
            self.lib = next(iter(sorted((self.home / "lib").glob("libvosk.*"))), None)
        return self.lib is not None

    @property
    def ready(self):
        return not self.off and self.installed

    async def install(self):
        """Скачать библиотеку и модель, если их ещё нет. → готово ли."""
        if self.installed:
            return True
        lib = LIBS.get((sys.platform, platform.machine()))
        if self.installing or lib is None:
            return False
        free = _memory()
        if free is not None and free < NEED_MB:
            log.warning("Слух на месте не ставлю: свободно всего %.0f МБ памяти", free)
            return False
        self.installing, tmp = True, self.home.with_name(self.home.name + ".tmp")
        try:
            await asyncio.to_thread(shutil.rmtree, tmp, True)
            tmp.mkdir(parents=True)
            if shutil.disk_usage(tmp).free < DISK_MB * 1e6:
                raise OSError("мало места на диске")
            async with net.public_session(timeout=aiohttp.ClientTimeout(total=900, sock_read=60)) as s:
                for what, pick in ((lib, lambda n: "lib/" + n.rsplit("/", 1)[-1] if re.fullmatch(r"vosk/lib[\w+.-]+\.(?:so|dll)", n) else None),
                                   (MODEL, lambda n: "model/" + n.split("/", 1)[1] if "/" in n else None)):
                    await self._fetch(s, *what, tmp / "part.zip")
                    await asyncio.to_thread(unpack, tmp / "part.zip", tmp / "new", pick)
            await asyncio.to_thread(shutil.rmtree, self.home, True)
            os.replace(tmp / "new", self.home)
            log.info("Слух на месте установлен")
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError, zipfile.BadZipFile) as e:
            log.warning("Слух на месте не установился: %s — слушаю как раньше", str(e)[:200] or type(e).__name__)
        finally:
            self.installing = False
            await asyncio.to_thread(shutil.rmtree, tmp, True)
        return self.installed

    @staticmethod
    async def _fetch(session, url, sha, size, path):
        async with net.open_public(session, url) as r:
            if r.status != 200:
                raise ValueError(f"{url.rsplit('/', 1)[-1]}: ответ {r.status}")
            seen, n = hashlib.sha256(), 0
            f = await asyncio.to_thread(open, path, "wb")
            try:
                async for part in r.content.iter_chunked(net.CHUNK):
                    n += len(part)
                    if n > size:
                        break
                    seen.update(part)
                    await asyncio.to_thread(f.write, part)
            finally:
                await asyncio.to_thread(f.close)
        if n != size or seen.hexdigest() != sha:
            raise ValueError(f"{url.rsplit('/', 1)[-1]}: файл не тот, что мы проверяли, — не беру")

    # ---------- распознавание ----------
    def command(self):
        return [sys.executable, "-I", "-u", str(WORKER), str(self.lib), str(self.home / "model")]

    def _start(self):
        free = _memory()
        if free is not None and free < NEED_MB:
            raise MemoryError(f"свободно всего {free:.0f} МБ памяти")
        # ключи бота помощнику не нужны — в его окружение они не попадают
        env = {k: os.environ[k] for k in ("PATH", "SYSTEMROOT", "LANG", "LD_LIBRARY_PATH", "TEMP", "TMP") if k in os.environ}
        return subprocess.Popen(self.command(), stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

    def _ask(self, words, sound):
        fresh = self.proc is None or self.proc.poll() is not None
        if fresh:
            self.close()
            self.proc = self._start()
        p = self.proc
        timer = threading.Timer(START_SEC if fresh else PHRASE_SEC, p.kill)  # завис — закрываем, следующая фраза запустит нового
        timer.start()
        try:
            p.stdin.write(struct.pack("<II", len(words), len(sound)) + words + sound)
            p.stdin.flush()
            line = p.stdout.readline()
        finally:
            timer.cancel()
        if not line:
            raise OSError(f"помощник закрылся (код {p.poll()})")
        return fresh, json.loads(line)

    def hear(self, pcm, words=None):
        """Фраза (48 кГц, стерео) → текст из слов words, незнакомое — [unk]; words=None — свободная речь, как есть.
        Долгое: звать из потока. Сбой — None."""
        words = json.dumps(sorted(set(words)) if words is not None else None, ensure_ascii=False).encode()
        with self.lock:
            if not self.ready:
                return None
            sound, t = mono16k(pcm), time.monotonic()
            try:
                fresh, r = self._ask(words, sound)
            except MemoryError as e:
                self.off = str(e)
                log.warning("Слух на месте выключен: %s", e)
                return None
            except (OSError, ValueError) as e:
                self.close()
                self.fails += 1
                if self.fails >= FAILS:
                    self.off = f"сбой: {str(e)[:100]}"
                    log.error("Слух на месте выключен до перезапуска, слушаю как раньше: %s", e)
                else:
                    log.warning("Слух на месте: %s", e)
                return None
            self.fails, self.count = 0, self.count + 1
            self.missing = self.missing if r.get("miss") is None else tuple(r["miss"])
            sec = len(sound) / 32000
            if not fresh and sec >= 0.8:
                pace = (time.monotonic() - t) / sec
                self.speed = pace if self.speed is None else self.speed * 0.8 + pace * 0.2
                self.slow = self.slow + 1 if pace > SLOW else 0
                if self.slow >= SLOW_AFTER:
                    self.off = "процессор хостинга не успевает"
                    log.warning("Слух на месте выключен: %s (%.1f от длины фразы)", self.off, self.speed)
                    self.close()
            text = str(r.get("text") or "").strip()
            return f"{text} {UNK}".strip() if float(r.get("rest") or 0) > REST_MAX and UNK not in text else text

    def close(self):
        """Отпустить помощника и его память; следующая фраза запустит нового."""
        p, self.proc = self.proc, None
        if p is None:
            return
        for x in (p.stdin, p.stdout):
            try:
                x.close()
            except OSError:
                pass
        if p.poll() is None:
            p.kill()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            pass

    def state(self):
        """Для проверки со стороны (API владельца бота)."""
        return {"installed": self.installed, "ready": self.ready, "off": self.off, "phrases": self.count,
                "speed": round(self.speed, 2) if self.speed is not None else None, "running": self.proc is not None and self.proc.poll() is None}


ears = Ears()
