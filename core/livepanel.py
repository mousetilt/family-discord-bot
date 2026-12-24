# -*- coding: utf-8 -*-
"""Живые картинки на панелях: собрать аватарки, нарисовать в потоке (core/panelart), приложить к сообщению и не править зря.

Как подключить панель:
  1) в `__init__` кога: `livepanel.register("ключ", self.refresh)` — корутина refresh(guild), она правит сообщение панели;
  2) при сборке: `jpg = await livepanel.picture(bot, guild, panelart.room, data)` и `livepanel.attach(kw, jpg, edit=True)`;
     картинка идёт отдельным вложением НАД текстом (так Discord показывает её крупнее, чем внутри эмбеда);
  3) данные изменились: `livepanel.touch(bot, guild, "ключ")` — частые изменения склеиваются в одну правку;
  4) перед правкой: `if livepanel.same(guild, "ключ", data): return` — те же цифры второй раз не рисуем;
  5) раз в полчаса все панели проходит cogs/livepanels.py.
Тумблер семьи — `service:boards`. Выключен или рисование не вышло — панель остаётся с текстом и кнопками."""
import asyncio
import hashlib
import io
import logging
import time
from collections import OrderedDict

import discord

from core import newsart

log = logging.getLogger("family-bot.livepanel")
FEATURE = "service:boards"
AVA_KEEP, AVA_SEC, SAME_HOURS = 300, 6, 3
_reg: dict = {}               # ключ панели → корутина refresh(guild)
_wait: set = set()           # (сервер, ключ), для которых правка уже назначена
_seen: dict = {}              # (сервер, ключ) → (отпечаток данных, когда рисовали)
_ava: OrderedDict = OrderedDict()    # (id, ключ картинки) → байты
_draw: dict = {}              # цикл событий → замок: рисуем по одной, процессор у хостинга слабый


def on(bot, guild):
    return guild is not None and bool(bot.feature(guild, FEATURE))


async def _read(asset, key):
    """Маленькая картинка из Discord с памятью; не отдал — None (нарисуем букву)."""
    if asset is None:
        return None
    if key in _ava:
        _ava.move_to_end(key)
        return _ava[key]
    try:
        data = await asyncio.wait_for(asset.replace(size=128, static_format="webp").read(), AVA_SEC)
    except (discord.HTTPException, discord.DiscordException, asyncio.TimeoutError, OSError, ValueError, TypeError) as e:
        log.info("Аватар не загрузился: %s", str(e)[:100])
        return None
    if not isinstance(data, (bytes, bytearray)):
        return None
    _ava[key] = bytes(data)
    while len(_ava) > AVA_KEEP:
        _ava.popitem(last=False)
    return _ava[key]


async def avatars(members):
    """{id: байты или None} — по 4 сразу, повторно не качаем."""
    gate = asyncio.Semaphore(4)

    async def one(m):
        async with gate:
            a = m.display_avatar
            return m.id, await _read(a, (m.id, getattr(a, "key", None)))
    return dict(await asyncio.gather(*(one(m) for m in {m.id: m for m in members}.values())))


async def look(bot, guild):
    """Оформление семьи для panelart: своя хохлома с гербом — только у главного сервера."""
    name, accent = newsart.family_look(bot, guild)
    home = bool(bot.is_home(guild))
    return {"name": name, "accent": accent, "home": home,
            "crest": None if home else await _read(guild.icon, ("icon", guild.id, getattr(guild.icon, "key", None)))}


async def picture(bot, guild, draw, data):
    """draw — функция core/panelart. → JPEG или None (панель останется с текстом)."""
    if not on(bot, guild):
        return None
    try:
        style = await look(bot, guild)
        async with _draw.setdefault(id(asyncio.get_running_loop()), asyncio.Lock()):
            return await asyncio.to_thread(draw, style, {"updated": int(time.time()), **data})
    except Exception:  # noqa: BLE001 — картинка не должна ломать панель; причина — в журнале ошибок
        log.exception("Картинка панели %s", getattr(draw, "__name__", draw))
        return None


def attach(kw, jpg, name="panel.jpg", edit=False):
    """Положить картинку в аргументы send (file) или edit (attachments). Без картинки при правке — старую убрать."""
    if jpg:
        f = discord.File(io.BytesIO(jpg), filename=name)
        kw.update({"attachments": [f]} if edit else {"file": f})
    elif edit:
        kw["attachments"] = []
    return kw


def _print(v):
    if isinstance(v, dict):
        return {str(k): _print(x) for k, x in sorted(v.items(), key=lambda p: str(p[0])) if k != "updated"}
    if isinstance(v, (list, tuple)):
        return [_print(x) for x in v]
    return hashlib.md5(v).hexdigest() if isinstance(v, (bytes, bytearray)) else v


def same(guild, key, data, hours=SAME_HOURS):
    """Эти данные уже нарисованы недавно — править сообщение незачем. Новые — запоминает."""
    h, k, now = hashlib.md5(repr(_print(data)).encode()).hexdigest(), (guild.id, key), time.time()
    old = _seen.get(k)
    if old and old[0] == h and now - old[1] < hours * 3600:
        return True
    _seen[k] = (h, now)
    return False


def forget(guild, key):
    """Панель перевыложили или её удалили — следующая правка нужна в любом случае."""
    _seen.pop((guild.id, key), None)


def register(key, refresh):
    _reg[key] = refresh


def keys():
    return list(_reg)


async def _run(guild, key):
    fn = _reg.get(key)
    if fn is None:
        return
    try:
        await fn(guild)
    except Exception:  # noqa: BLE001 — одна панель не должна мешать остальным
        log.exception("Панель %s не обновилась", key)


def touch(bot, guild, *names, delay=15):
    """Данные изменились: перерисовать через delay секунд. Повторные вызовы за это время ничего не добавляют."""
    if not on(bot, guild):
        return

    async def later(key):
        try:
            await asyncio.sleep(delay)
        finally:
            _wait.discard((guild.id, key))
        await _run(guild, key)
    for key in names:
        if key in _reg and (guild.id, key) not in _wait:
            _wait.add((guild.id, key))
            bot.spawn(later(key), name=f"panel-{key}")


async def refresh_all(bot, guild, pause=2.0):
    """Все панели сервера по очереди (раз в полчаса)."""
    for key in keys():
        await _run(guild, key)
        await asyncio.sleep(pause)
