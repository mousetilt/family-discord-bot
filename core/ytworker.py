# -*- coding: utf-8 -*-
"""Поиск музыки (yt-dlp) — в отдельном процессе-помощнике.
Раньше yt-dlp работал в общих потоках бота: несколько ссылок на медленный сайт занимали их все, и бот вставал целиком.
Теперь: не больше WORKERS процессов на бота, на запрос — TIMEOUT секунд, потом процесс убивается.

Обмен — строки JSON: {"op": "extract"|"flat"|"host", "q": …} в stdin → {"ok": …} или {"error": "…"} в stdout.
Помощник запускается при первом запросе (`python -m core.ytworker`), выходит после IDLE секунд тишины или вместе с
ботом (stdin закрылся). Ключей бота в его окружении нет, внутренние адреса ему закрыты."""
import asyncio
import http.client
import importlib
import ipaddress
import json
import logging
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path
from urllib.parse import urlsplit

log = logging.getLogger("family-bot.ytworker")

WORKERS, TIMEOUT, START, IDLE = 2, 20, 40, 300
LINE = 4 * 1024 * 1024  # самый длинный ответ помощника, байт
ROOT = Path(__file__).resolve().parent.parent
INNER = "эта ссылка ведёт на внутренний адрес — такие не открываю"
SECRET = re.compile(r"TOKEN|KEY|SECRET|PASS|WEBHOOK", re.I)
FAKE_IP = ipaddress.ip_network("198.18.0.0/15")  # так VPN-программы подменяют обычные сайты — это не внутренний адрес
YTDL = {"format": "bestaudio/best", "quiet": True, "no_warnings": True, "noplaylist": True,
        "default_search": "ytsearch", "source_address": "0.0.0.0"}
FLAT = {"extract_flat": "in_playlist"}  # одиночный трек разбирается целиком, набор — только списком ссылок
FIELDS = ("title", "url", "webpage_url", "duration", "thumbnail", "artist", "uploader")


class YtError(Exception):
    """Причина, которую можно показать человеку."""


class NotFound(YtError):
    """Помощник отработал, но сайт ничего не дал: текст — от yt-dlp."""


# ═════════════ адреса ═════════════
def ip_ok(ip):
    ip = ipaddress.ip_address(str(ip).split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return (ip.is_global and not ip.is_multicast) or (ip.version == 4 and ip in FAKE_IP)


def check_literal(url):
    """Ссылка снаружи и ведёт не на внутренний адрес → имя сайта. Без сети: имя, спрятанное в DNS, ловит помощник."""
    try:
        u = urlsplit(url)
        host = (u.hostname or "").rstrip(".").lower()
    except ValueError:
        host = ""
    if not host or u.scheme not in ("http", "https"):
        raise YtError("это не похоже на ссылку http(s)")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".lan")):
        raise YtError(INNER)
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        try:
            ip = ipaddress.ip_address(socket.inet_aton(host))  # «127.1», «2130706433» — тоже адреса
        except (OSError, UnicodeError):
            return host
    if not ip_ok(ip):
        raise YtError(INNER)
    return host


def guarded(real):
    """getaddrinfo без внутренних адресов: им пользуются все соединения yt-dlp, в том числе после перенаправлений."""
    def getaddrinfo(host, *a, **k):
        good = [x for x in real(host, *a, **k) if ip_ok(x[4][0])]
        if not good:
            raise socket.gaierror(socket.EAI_NONAME, INNER)
        return good
    return getaddrinfo


# ═════════════ сам помощник ═════════════
def slim(info):
    """Только нужное боту: полный ответ yt-dlp — мегабайты, и не всё в нём превращается в JSON."""
    def one(x):
        out = {k: x[k] for k in FIELDS if isinstance(x.get(k), (str, int, float))}
        h = x.get("http_headers")
        if isinstance(h, dict):
            out["http_headers"] = {str(k): str(v) for k, v in h.items()}
        return out
    info = info or {"entries": []}
    if info.get("entries") is None:
        return one(info)
    return {**one(info), "entries": [one(x) for x in info["entries"] if x]}


def follow(url):
    """Пройти перенаправления ссылки: ведут на внутренний адрес — отказ. Прочие сбои не наши: не откроется — скажет плеер
    (старые радиосерверы отвечают не по правилам HTTP, но играют)."""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=8):  # noqa: S310
            pass
    except (OSError, ValueError, http.client.HTTPException) as e:
        if INNER in str(e):
            raise YtError(INNER) from e


def handle(req, local=False):
    op, q = req["op"], str(req["q"])
    if re.match(r"https?://", q, re.I) and not local:
        host = check_literal(q)
        if op == "host":
            socket.getaddrinfo(host, 80)
            follow(q)
    if op == "host":
        return {}
    import yt_dlp
    opts = dict(YTDL)
    if op == "flat":
        opts.update(FLAT, playlistend=int(req.get("limit") or 25), noplaylist="list=" not in q)
    with yt_dlp.YoutubeDL(opts) as y:
        out = slim(y.extract_info(q, download=False))
    if not local and op == "extract":  # готовую ссылку на звук откроет ffmpeg — проверяем и её
        for x in out.get("entries") or [out]:
            if re.match(r"https?://", str(x.get("url") or ""), re.I):
                socket.getaddrinfo(check_literal(x["url"]), 80)
    return out


def main():
    local = "--local" in sys.argv
    out = os.fdopen(os.dup(sys.stdout.fileno()), "w", encoding="ascii", newline="\n")
    sys.stdout = sys.stderr  # yt-dlp может что-то напечатать — в ответы это попасть не должно
    todo = queue.Queue()

    def read():
        for line in sys.stdin.buffer:
            todo.put(line)
        os._exit(0)  # бот закрылся или перезапускается — даже посреди запроса
    threading.Thread(target=read, daemon=True).start()
    if not local:
        socket.getaddrinfo = guarded(socket.getaddrinfo)
    importlib.import_module("yt_dlp")  # долго: «готов» говорим после, чтобы загрузка не съедала срок запроса
    out.write('{"ready": 1}\n')
    out.flush()
    while True:
        line = todo.get()
        try:
            ans = {"ok": handle(json.loads(line), local)}
        except Exception as e:  # noqa: BLE001 — любая причина уходит боту текстом
            ans = {"error": (INNER if INNER in str(e) else str(e))[:500] or type(e).__name__}
        out.write(json.dumps(ans) + "\n")
        out.flush()


# ═════════════ сторона бота ═════════════
class Worker:
    def __init__(self):
        self.proc = self.timer = None

    async def start(self, local):
        env = {k: v for k, v in os.environ.items() if not SECRET.search(k)}
        env["PYTHONUTF8"] = "1"
        extra = {"creationflags": subprocess.CREATE_NO_WINDOW} if sys.platform == "win32" \
            else {"start_new_session": True}  # своя группа: убиваем и то, что запустил сам yt-dlp
        self.proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "core.ytworker", *(["--local"] if local else []), cwd=str(ROOT), env=env, limit=LINE,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, **extra)
        await asyncio.wait_for(self.read(), START)

    @property
    def alive(self):
        return self.proc is not None and self.proc.returncode is None

    async def read(self):
        line = await self.proc.stdout.readline()
        if not line:
            raise ConnectionError("помощник закрылся")
        return json.loads(line)

    async def ask(self, req, seconds):
        async def go():
            self.proc.stdin.write((json.dumps(req) + "\n").encode())
            await self.proc.stdin.drain()
            return await self.read()
        return await asyncio.wait_for(go(), seconds)

    def kill(self):
        if self.timer:
            self.timer.cancel()
            self.timer = None
        if not self.alive:
            return
        try:
            if sys.platform == "win32":
                self.proc.kill()
            else:
                os.killpg(self.proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            log.info("Помощник музыки уже закрылся")


class Pool:
    """Помощники бота. local=True — только для тестов: разрешить адреса этого же компьютера."""

    def __init__(self, size=WORKERS, timeout=TIMEOUT, idle=IDLE, local=False):
        self.timeout, self.idle, self.local = timeout, idle, local
        self.slots = asyncio.Semaphore(size)
        self.workers, self.free, self.closed = [], [], False

    async def extract(self, query, playlist=False):
        """Трек, а с playlist — ещё и первые 25 треков набора, если ссылка ведёт на набор, — как extract_info у yt-dlp, но только нужные поля."""
        return await self.request("flat" if playlist else "extract", query)

    async def request(self, op, q, limit=25):
        if re.match(r"https?://", q, re.I) and not self.local:
            check_literal(q)
        async with self.slots:
            if self.closed:
                raise YtError("бот перезапускается")
            w = self.free.pop() if self.free else Worker()
            if w.timer:
                w.timer.cancel()
                w.timer = None
            if w not in self.workers:
                self.workers.append(w)
            fine = False
            try:
                if not w.alive:
                    await w.start(self.local)
                ans = await w.ask({"op": op, "q": q, "limit": limit}, self.timeout)
                fine = not self.closed
            except asyncio.TimeoutError:
                raise YtError("сайт отвечает слишком долго — попробуй другую ссылку или название песни") from None
            except (OSError, ValueError) as e:  # процесс не запустился, умер или ответил не тем
                log.warning("Помощник музыки: %s", e or type(e).__name__)
                raise YtError("поиск музыки споткнулся — попробуй ещё раз") from e
            finally:  # срок вышел, запрос отменили, процесс умер — помощник с незаконченным делом не нужен
                if fine:
                    self.free.append(w)
                    w.timer = asyncio.get_running_loop().call_later(self.idle, self.drop, w)
                else:
                    self.drop(w)
        if "error" in ans:
            raise NotFound(ans["error"])
        return ans["ok"]

    def drop(self, w):
        w.kill()
        for x in (self.free, self.workers):
            if w in x:
                x.remove(w)

    async def close(self):
        self.closed = True
        procs = [w.proc for w in self.workers if w.proc]
        for w in list(self.workers):
            self.drop(w)
        if procs:
            await asyncio.wait([asyncio.ensure_future(p.wait()) for p in procs], timeout=5)


if __name__ == "__main__":
    main()
