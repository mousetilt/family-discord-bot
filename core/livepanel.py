# -*- coding: utf-8 -*-
"""Живые картинки на панелях: собрать аватарки, нарисовать в потоке (core/panelart), приложить к сообщению и не править зря.

Как подключить панель:
  1) в `__init__` кога: `livepanel.register("ключ", self.refresh)` — корутина refresh(guild), она правит сообщение панели;
  2) при сборке: `jpg = await livepanel.picture(bot, guild, panelart.room, data, "ключ")` и `livepanel.attach(kw, jpg, edit=True)`;
     картинка идёт отдельным вложением НАД текстом (так Discord показывает её крупнее, чем внутри эмбеда);
  3) данные изменились: `livepanel.touch(bot, guild, "ключ")` — частые изменения склеиваются в одну правку;
  4) перед правкой: `if livepanel.same(guild, "ключ", [data, livepanel.style(bot, guild, "ключ")]): return` — те же цифры в том же
     оформлении второй раз не рисуем;
  5) раз в полчаса все панели проходит cogs/livepanels.py.
Шаги 2 и 4 вместе — `build` (картинка + короткий или полный текст), правка сообщения — `update`.
Тумблер семьи — `service:boards`. Выключен или рисование не вышло — панель остаётся с текстом и кнопками."""
import asyncio
import hashlib
import io
import logging
import time
from collections import OrderedDict

import aiohttp
import discord

from core import design, design_demo, newsart, uploads

log = logging.getLogger("family-bot.livepanel")
FEATURE = "service:boards"
AVA_KEEP, AVA_SEC, AVA_MAX, SAME_HOURS = 300, 6, 200 * 1024, 3
# всё, чем кончается неудачный запрос к Discord: и отказ, и обрыв связи
NET = (discord.DiscordException, aiohttp.ClientError, OSError, ValueError)
_reg: dict = {}               # ключ панели → корутина refresh(guild)
_wait: dict = {}              # (сервер, ключ) → когда назначена ближайшая правка (time.monotonic)
_seen: dict = {}              # (сервер, ключ) → (отпечаток данных, когда рисовали)
_ava: OrderedDict = OrderedDict()    # (id, ключ картинки) → байты
_paint: dict = {}             # сервер → нужен ли ещё один проход repaint
_draw: dict = {}              # цикл событий → замок: рисуем по одной, процессор у хостинга слабый


def on(bot, guild):
    return guild is not None and bool(bot.feature(guild, FEATURE))


async def _read(asset, key):
    """Маленькая картинка из Discord с памятью; не отдал — None (нарисуем букву). Анимированную берём неподвижной: format, а не
    static_format, иначе у людей с Nitro качался бы весь GIF."""
    if asset is None:
        return None
    if key in _ava:
        _ava.move_to_end(key)
        return _ava[key]
    try:
        data = await asyncio.wait_for(asset.replace(size=128, format="webp").read(), AVA_SEC)
    except (*NET, asyncio.TimeoutError, TypeError) as e:
        log.info("Аватар не загрузился: %s", str(e)[:100])
        return None
    if not isinstance(data, (bytes, bytearray)) or len(data) > AVA_MAX:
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


def own_icons(gid, theme):
    """Свои значки семьи из темы: имя → байты картинки. Файла нет — останется обычный значок."""
    return {k: data for k, name in (theme.get("own") or {}).items() if (data := uploads.read_design(gid, name))}


async def look(bot, guild, panel=None):
    """Оформление семьи для panelart: своя тема (core/design, сайт → «Оформление») с её картинками. Хохлома с гербом — только у главного
    сервера. panel — ключ панели из design_demo.PANELS: у неё может быть своё оформление и свой заголовок."""
    name, accent = newsart.family_look(bot, guild)
    home = bool(bot.is_home(guild))
    theme = design.load(bot.db, guild.id, panel, home, design.hexed(accent))
    if panel in design_demo.PANELS and not design_demo.PANELS[panel][3]:  # там в заголовке имя человека или комнаты
        theme.pop("title", None), theme.pop("sub", None)
    pics = {k: await asyncio.to_thread(uploads.read_design, guild.id, theme[k]) if theme.get(k) else None for k in ("image", "emblem")}
    pics["own"] = await asyncio.to_thread(own_icons, guild.id, theme)
    icon = None if home and theme["crest"] == "own" else await _read(guild.icon, ("icon", guild.id, getattr(guild.icon, "key", None)))
    return {"name": name, "accent": accent, "home": home, "crest": icon, "design": theme, **pics}


def style(bot, guild, panel=None):
    """Отпечаток оформления для same(): сменили тему, цвет, название или иконку — панель рисуем заново, хотя цифры те же."""
    return [newsart.family_look(bot, guild), str(getattr(guild.icon, "key", None)),
            [str(bot.db.gget(guild.id, k) or "") for k in (design.BASE, *([design.PANEL + panel] if panel else []))]]


async def picture(bot, guild, draw, data, panel=None):
    """draw — функция core/panelart, panel — ключ панели (её оформление). → JPEG или None (панель останется с текстом)."""
    if not on(bot, guild):
        return None
    try:
        style = await look(bot, guild, panel)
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


def _place(bot, guild, channel):
    """channel — ключ канала семьи («jobs») или сам канал (музыка стоит и там, где её включили)."""
    return bot.ch(guild, channel) if channel is None or isinstance(channel, str) else channel


async def build(bot, guild, key, channel, draw, data, embed, view=None, edit=False):
    """Панель целиком — аргументы send или edit. embed(pic) → Embed: pic=True — короткий, под картинку, False — полный.
    draw=None — без живой картинки. Нет права прикладывать файлы или рисование не вышло — полный текст.
    При правке None: на панели уже всё это есть (сравниваем цифры, текст, кнопки и оформление семьи)."""
    c = _place(bot, guild, channel)
    pic = draw is not None and on(bot, guild) and bool(c and c.permissions_for(guild.me).attach_files)
    e = embed(pic)
    if same(guild, key, [style(bot, guild, key), data, e.to_dict(), view.to_components() if view is not None else None]) and edit:
        return None
    jpg = await picture(bot, guild, draw, data, key) if pic else None
    if pic and not jpg:
        e = embed(False)
    if not jpg:
        e.timestamp = discord.utils.utcnow()  # на картинке время обновления уже написано
    return attach({"embed": e, **({"view": view} if view is not None else {})}, jpg, f"{key}.jpg", edit)


async def update(bot, guild, key, channel, make):
    """Поправить сообщение панели: make(edit=True) → аргументы edit или None. → False, если панель удалили руками."""
    c, mid = _place(bot, guild, channel), bot.db.gget(guild, f"panel:{key}")
    if not c or not mid:
        return True
    kw = await make(edit=True)
    if kw is None:
        return True
    try:
        await c.get_partial_message(int(mid)).edit(**kw)
    except discord.NotFound:
        return False
    except NET as e:
        forget(guild, key)  # не дошло — в следующий раз попробуем снова, а не решим, что уже нарисовано
        log.warning("Панель %s на «%s» не обновилась: %s", key, guild.name, str(e)[:150])
    return True


def clip(lines, room=1000, sep="\n"):
    """Строки в поле эмбеда (предел Discord — 1024 знака) целиком; не влезли — «… и ещё N»."""
    for k in range(len(lines), 0, -1):
        text = sep.join(lines[:k]) + (f"{sep}… и ещё {len(lines) - k}" if k < len(lines) else "")
        if len(text) <= room:
            return text
    return lines[0][:room - 1] + "…" if lines else ""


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
    """Данные изменились: перерисовать через delay секунд. Повторные вызовы за это время ничего не добавляют, кроме тех, кому нужно
    раньше: нажали кнопку, пока ждём пять секунд из-за вошедшего в войс, — панель не должна тормозить."""
    if guild is None:  # картинки выключены — тоже обновляем: панель с текстом не должна врать, а same() не даст лишних правок
        return

    moment = time.monotonic()
    due = moment + delay

    async def later(key):
        try:
            await asyncio.sleep(delay)
        finally:
            if _wait.get((guild.id, key)) == due:
                _wait.pop((guild.id, key))
        await _run(guild, key)
    for key in names:
        planned = _wait.get((guild.id, key))
        if key in _reg and (planned is None or planned > due or planned < moment - 60):  # давно прошла — задачу оборвали
            _wait[(guild.id, key)] = due
            bot.spawn(later(key), name=f"panel-{key}")


async def refresh_all(bot, guild, pause=2.0):
    """Все панели сервера по очереди (раз в полчаса)."""
    for key in keys():
        await _run(guild, key)
        await asyncio.sleep(pause)


def repaint(bot, guild):
    """Сменили оформление — пройти все панели в фоне (правятся только те, что выглядят иначе). Нажали ещё раз, пока идёт прошлый
    проход, — начнём сначала один раз, а не запустим второй рядом."""
    if guild.id in _paint:
        _paint[guild.id] = True
        return

    async def run():
        try:
            while _paint[guild.id]:
                _paint[guild.id] = False
                await refresh_all(bot, guild, pause=0.5)
        finally:
            _paint.pop(guild.id, None)
    _paint[guild.id] = True
    bot.spawn(run(), name="panels-repaint")
