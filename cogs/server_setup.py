# -*- coding: utf-8 -*-
"""/настройка — собирает сервер: роли, каналы, права, оформление, панели. Приветствие новичков."""
import asyncio
import functools
import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from core import appemoji, config, images, layout, livepanel, panelart, uploads
from core.botcore import answer_after, role_why, staff_only

log = logging.getLogger("family-bot.setup")
PO = discord.PermissionOverwrite

# Каналы из прошлой версии бота: переименуем, а не создадим дубли
LEGACY = {
    "chronicle": ["🧬・история-семьи"],
    "selfroles": ["🎭・выбор-уведомлений"],
    "lawyer": ["🤖・спросить-бота"],
    "market": ["🛒・барахолка"],
}


def _keys(x):
    return set() if x == "all" else set(x or [])


def union(a, b):
    """Права одной роли, у которой несколько ключей (уровень + доступы): разрешено, если разрешает хотя бы один."""
    out = PO()
    for x in (b, a):
        for name, v in x or ():
            if v is not None and getattr(out, name) is not True:
                setattr(out, name, v)
    return out


def only_friends(bot, guild, roles):
    """Из ролей «Друг семьи» — те, у которых нет другого, семейного значения: им семейные войсы закрываем."""
    family = {i for k in config.FAMILY_RANKS for i in layout.key_ids(bot.db, guild, k)}
    return [r for r in roles if r.id not in family]


def build_overwrites(guild, R, view, send, kind="text", connect=None, speak=None):
    """Права канала по ролям. kind: text / voice / both (категория).
    view — кто видит, send — кто пишет, connect — кто заходит в войс, speak — кто говорит."""
    connect = view if connect is None else connect
    speak = connect if speak is None else speak
    text, voice = kind in ("text", "both"), kind in ("voice", "both")
    all_view = view == "all"
    e = PO(view_channel=all_view, mention_everyone=False, create_public_threads=False, create_private_threads=False)
    if text:
        e.update(send_messages=all_view and send == "all", send_messages_in_threads=all_view, add_reactions=all_view)
    if voice:
        conn = all_view and connect == "all"
        talk = all_view and speak == "all"  # перенесённый ботом кандидат должен говорить, даже без права входа
        e.update(connect=conn, speak=talk, stream=talk)
        if not text:
            e.send_messages = conn
    ow = {guild.default_role: e}
    for k in sorted(_keys(view) | _keys(send if text else []) | _keys(connect) | _keys(speak)):
        po = PO(view_channel=True, read_message_history=True)
        if text:
            can_send = send == "all" or k in _keys(send)
            po.update(send_messages=can_send, send_messages_in_threads=True, add_reactions=True, attach_files=can_send,
                      embed_links=can_send)
        if voice:
            can_conn = connect == "all" or k in _keys(connect) or k in _keys(speak)
            can_speak = can_conn and (speak == "all" or k in _keys(speak))
            po.update(connect=can_conn, speak=can_speak, stream=can_speak, use_voice_activation=True)
            if not text:
                po.send_messages = can_conn
        for role in (R.get(k) if isinstance(R.get(k), list) else [R.get(k)]):
            if role is not None:  # роли нет (семье не нужна) — просто без неё
                ow[role] = union(ow.get(role), po)
    ow[guild.me] = PO(view_channel=True, send_messages=True, connect=True, speak=True, manage_channels=True,
                      move_members=True, manage_messages=True, embed_links=True, attach_files=True,
                      manage_permissions=True, manage_threads=True, create_private_threads=True,
                      send_messages_in_threads=True, read_message_history=True)
    return ow


async def order_roles(guild, our_ids):
    """Роли семьи — в правильном порядке сразу под ролью бота (свежие позиции берём у Discord)."""
    await asyncio.sleep(1.5)
    roles = await guild.fetch_roles()
    by_id = {r.id: r for r in roles}
    my_ids = {r.id for r in guild.me.roles}
    bot_pos = max((by_id[i].position for i in my_ids if i in by_id), default=0)
    movable = [r for r in roles if 0 < r.position < bot_pos and not r.is_default()]
    ours = [by_id[i] for i in our_ids if i in by_id and 0 < by_id[i].position < bot_pos]
    stuck = [by_id[i].name for i in our_ids if i in by_id and by_id[i].position >= bot_pos]
    others = [r for r in sorted(movable, key=lambda r: r.position, reverse=True) if r.id not in set(our_ids)]
    desired = ours + others
    try:
        await guild.edit_role_positions(positions={r: len(desired) - i for i, r in enumerate(desired)})
    except discord.HTTPException as e:
        log.warning("Порядок ролей: %s", e)
        return "⚠️ Не удалось упорядочить роли — перетащи роль бота на самый верх и запусти /настройка ещё раз"
    if stuck:
        return ("⚠️ Роль бота ниже некоторых ролей (" + ", ".join(stuck[:3]) + "). Перетащи роль бота на самый верх "
                "и запусти /настройка ещё раз")
    return "✅ Роли упорядочены"


def find_category(bot, guild, cat):
    """Категория по сохранённому ID (переживает переименование), иначе по названию."""
    cid = bot.db.gget(guild, f"cat:{cat['name']}") or (bot.db.gget(guild, f"ch:{cat['key']}") if cat.get("key")
                                                       else None)
    c = guild.get_channel(int(cid)) if cid else None
    if isinstance(c, discord.CategoryChannel):
        return c
    return discord.utils.get(guild.categories, name=cat["name"])


# Каналы, добавленные после первой сборки сервера: при старте бот создаёт их сам (один раз, без «Собрать сервер»).
# Значение — модуль, без которого канал не нужен. Удалили канал руками — второй раз не создаём (флаг auto:<key>).
AUTO_CHANNELS = {"panel": None, "lead_panel": None, "app_archive": None, "treasury_log": "treasury", "garage": "garage", "jobs": "jobs", "audit": "journal", "voice_log": "journal",
                 "forumwatch": "forum", "friends_voice": None, "stream_creator": None, "meeting": None, "quest": "hr:quest", "game": "game", "company": "company:board",
                 "photo": "events:photo"}
OPTIONAL_CHANNELS = {"forumwatch": "forum", "quest": "hr:quest", "game": "game", "company": "company:board", "photo": "events:photo"}  # при сборке сервера — только если модуль включён


async def ensure_new_channels(bot, guild):
    """Досоздать каналы, появившиеся после первой сборки. По одному проходу на сервер: два модуля, включённые разом, не сделают канал дважды."""
    async with bot.__dict__.setdefault("_new_channels", {}).setdefault(guild.id, asyncio.Lock()):
        return await _new_channels(bot, guild)


async def _new_channels(bot, guild):
    db = bot.db
    if not db.gget(guild, "role:leader"):
        return []  # сервер ещё не собирали — всё создаст /настройка
    R = family_roles(bot, guild)
    made = []
    for cat in config.STRUCTURE:
        for ctype, key, name, extra in cat["channels"]:
            if key not in AUTO_CHANNELS or bot.ch(guild, key) or db.gget(guild, f"auto:{key}")                     or layout.chan_off(db, guild, key):
                continue
            mod = AUTO_CHANNELS[key]
            if mod and not bot.feature(guild, mod):
                continue
            category = find_category(bot, guild, cat)
            if not category:
                continue
            ch = discord.utils.get(category.channels, name=name)
            try:
                if not ch:
                    ow = build_overwrites(guild, R, extra.get("view", cat["view"]), extra.get("send", cat["send"]),
                                          kind=ctype, connect=extra.get("connect"), speak=extra.get("speak"))
                    ow = {t: p for t, p in ow.items() if t is not None}  # роль удалили — просто без неё
                    if ctype == "voice":
                        ch = await guild.create_voice_channel(name, category=category, overwrites=ow,
                                                              user_limit=extra.get("limit", 0),
                                                              reason="Новый канал бота")
                    else:
                        ch = await guild.create_text_channel(name, category=category, overwrites=ow,
                                                             topic=extra.get("topic"), reason="Новый канал бота")
                    made.append(name)
            except discord.HTTPException as e:
                log.warning("Новый канал %s на %s: %s", key, guild.name, e)
                continue
            db.gset(guild, f"ch:{key}", ch.id)
            db.gset(guild, f"auto:{key}", 1)
    return made


FRIEND_DENY = dict(view_channel=False, connect=False)


async def hide_voices_from_friends(bot, guild):
    """Явный запрет роли «Друг семьи» на войсы из config.FRIEND_HIDDEN_VOICES (в т.ч. привязанные каналы семьи).
    Идемпотентно: трогает только каналы, где запрета ещё нет. Возвращает число исправленных каналов."""
    friend = bot.role(guild, "friend")
    if not friend or not only_friends(bot, guild, [friend]):
        return 0
    fixed = 0
    for key in config.FRIEND_HIDDEN_VOICES:
        ch = bot.ch(guild, key)
        if not isinstance(ch, discord.VoiceChannel):
            continue
        cur = ch.overwrites_for(friend)
        if cur.view_channel is False and cur.connect is False:
            continue
        try:
            await ch.set_permissions(friend, overwrite=PO(**FRIEND_DENY), reason="Друзья семьи не видят этот войс")
            fixed += 1
        except discord.HTTPException as e:
            log.warning("Скрыть войс %s от друзей на %s: %s", key, guild.name, e)
    return fixed


def family_roles(bot, guild, R=None):
    """Ключ бота → [роли сервера]: основная + свои роли семьи того же значения (сайт → Роли)."""
    out = {}
    for k, *_ in config.ROLES:
        roles = []
        main = (R or {}).get(k) if R is not None else bot.role(guild, k)
        if main is not None:
            roles.append(main)
        for rid in layout.key_ids(bot.db, guild, k):
            r = guild.get_role(rid)
            if r is not None and r not in roles and not r.is_default():
                roles.append(r)
        out[k] = roles
    return out


def _needs(bot, guild, key):
    """Канал придётся создавать: его нет, и он не помечен «не нужен»."""
    if key in OPTIONAL_CHANNELS and not bot.feature(guild, OPTIONAL_CHANNELS[key]):
        return False
    return not bot.ch(guild, key) and not layout.chan_off(bot.db, guild, key)


BUILT = "build:ours"  # роли, которым права в каналах дала последняя сборка


def merged(ch, ow, ours):
    """Права канала после повторной сборки: роли, которые ведёт бот (ours), @everyone и сам бот — по шаблону; личные права людей и
    чужие роли — как были."""
    keep = {t: p for t, p in getattr(ch, "overwrites", {}).items() if getattr(t, "id", 0) not in ours}
    return {**keep, **ow}


def strangers(guild, ch, ow, ours, left):
    """Роли, которые ведёт не бот, но с доступом в закрытый канал: снимать самим нельзя (вдруг так задумано), сказать — обязаны.
    left — {роль: [каналы]}."""
    hidden = ow.get(guild.default_role)
    if hidden is None or hidden.view_channel is not False:
        return
    for t, p in getattr(ch, "overwrites", {}).items():
        if not isinstance(t, (discord.Member, discord.Object)) and t.id not in ours and not t.is_bot_managed() and p.view_channel:
            left.setdefault(t.name, []).append(ch.name)


async def fix_rights(ch, ow, ours, fixed, **kw):
    """Поправить права канала бота; ничего не разошлось — не трогаем. fixed — сюда название, для отчёта."""
    new = merged(ch, ow, ours)
    if new == getattr(ch, "overwrites", None) and not kw:
        return
    if new != getattr(ch, "overwrites", None):
        fixed.append(ch.name)
        kw["overwrites"] = new
    await ch.edit(**kw)


async def build_server(bot, guild, progress):
    db = bot.db
    fixed, reset = [], []  # каналы, где права поправлены; роли, которым вернули права по шаблону
    R, skipped, lost = {}, [], []
    for key, name, color, perms, hoist in config.ROLES:
        # сначала по сохранённому ID: если роль переименовали вручную, дубль не создаём
        rid = db.gget(guild, f"role:{key}")
        role, same = guild.get_role(int(rid)) if rid else None, discord.utils.get(guild.roles, name=name)
        off = layout.role_off(db, guild, key)
        if not role and layout.role_idle(bot, guild, key):
            continue
        if not role and not off:
            role = same
        if not role and (off or layout.bind_only(db, guild)):
            skipped.append(name)  # семье такая роль не нужна (сайт → Роли) — не создаём и по названию не привязываем
            if same is not None:
                lost.append(name)
            continue
        if not role:
            role = await guild.create_role(
                name=name, colour=discord.Colour(color), permissions=discord.Permissions(**perms), hoist=hoist,
                mentionable=key.startswith("n_") or key in ("recruiter", "hr_head", "member", "mentor", "diplomat"),
                reason="Авто-настройка сервера")
        elif key != "leader" and not db.gget(guild, f"rolemap:{key}") \
                and role.permissions != discord.Permissions(**perms) and role < guild.me.top_role:
            # роли, которые семья сама привязала в /семья роли, не трогаем — у них свои права
            try:
                await role.edit(permissions=discord.Permissions(**perms), reason="Права роли по настройке")
                reset.append(role.name)
            except discord.HTTPException:
                pass
        R[key] = role
        layout.bind_role(db, guild, key, role.id, own=False)  # и снять «не нужна»: иначе бот своей роли не увидит
    await progress(f"✅ Роли ({len(R)})" + (f" · не создаю ненужные: {len(skipped)}" if skipped else ""))
    if lost:
        await progress("⚠️ Есть на сервере, но отмечены «не нужны», поэтому не использую: " + ", ".join(lost[:5])
                       + ". Нужны — выбери их: сайт → «Роли» или /семья роли")
    RR = family_roles(bot, guild, R)  # + свои роли семьи того же уровня — им те же права в каналах

    now = {r.id for rs in RR.values() for r in rs}
    # роли, которым права дала прошлая сборка, — тоже наши: сменили зама с роли А на Б — доступ А надо снять, иначе бывшие замы всё видят
    ours = {guild.default_role.id, guild.me.id, *now, *(int(x) for x in str(db.gget(guild, BUILT) or "").split(",") if x.isdigit())}
    left = {}

    # Бережно к готовому серверу: порядок ролей, @everyone, AFK и системные уведомления меняем только на домашнем.
    # На подключённом сервере своя иерархия — её не переворачиваем; привязанные роли (/семья роли) не двигаем нигде.
    home = bot.is_home(guild)
    own = [R[k].id for k, *_ in config.ROLES if k in R and not db.gget(guild, f"rolemap:{k}")]
    if home:
        await progress(await order_roles(guild, own))
        try:
            p = guild.default_role.permissions
            p.update(mention_everyone=False)
            await guild.default_role.edit(permissions=p, reason="Только руководство может пинговать @everyone")
        except discord.HTTPException:
            pass
    else:
        low = [R[k].name for k, *_ in config.ROLES if k in R and R[k] >= guild.me.top_role]
        await progress("⚠️ Роль бота ниже ролей: " + ", ".join(low[:3]) + " — перетащи её выше, иначе бот не сможет их "
                       "выдавать" if low else "✅ Порядок ролей сервера не трогаю — роль бота выше ролей семьи")

    for cat in config.STRUCTURE:
        ow = build_overwrites(guild, RR, cat["view"], cat["send"], kind="both")
        category = find_category(bot, guild, cat)
        if category:
            strangers(guild, category, ow, ours, left)
            await fix_rights(category, ow, ours, fixed)
        elif cat.get("key") or any(_needs(bot, guild, key) for _, key, _, _ in cat["channels"]):
            category = await guild.create_category(cat["name"], overwrites=ow)
        else:  # все каналы категории — свои (в других категориях) или не нужны: пустую категорию не плодим
            await progress(f"▫️ {cat['name']} — не нужна")
            continue
        db.gset(guild, f"cat:{cat['name']}", category.id)
        if cat.get("key"):
            db.gset(guild, f"ch:{cat['key']}", category.id)
        skipped_ch = 0
        for ctype, key, name, extra in cat["channels"]:
            if key in OPTIONAL_CHANNELS and not bot.ch(guild, key) and not bot.feature(guild, OPTIONAL_CHANNELS[key]):
                continue
            if layout.chan_off(db, guild, key) and not bot.ch(guild, key):
                skipped_ch += 1  # семье этот канал не нужен (сайт → Каналы)
                continue
            c_ow = build_overwrites(guild, RR, extra.get("view", cat["view"]), extra.get("send", cat["send"]),
                                   kind=ctype, connect=extra.get("connect"), speak=extra.get("speak"))
            if key in config.FRIEND_HIDDEN_VOICES:
                for fr in only_friends(bot, guild, RR.get("friend") or []):
                    c_ow[fr] = PO(**FRIEND_DENY)
            # сначала по сохранённому ID (канал могли переименовать или перенести), потом по названию
            ch = bot.ch(guild, key)
            want = discord.TextChannel if ctype == "text" else discord.channel.VocalGuildChannel  # трибуна — тоже войс
            if not isinstance(ch, want):
                db.gdel(guild, f"chmap:{key}")  # привязанного нет или он не того вида — дальше это уже канал бота
                ch = discord.utils.get(category.channels, name=name)
            if not ch:
                for old in LEGACY.get(key, []):
                    ch = discord.utils.get(guild.channels, name=old)
                    if ch:
                        await ch.edit(name=name, category=category)
                        break
            mapped = bool(ch and db.gget(guild, f"chmap:{key}"))  # канал семьи, привязанный в мастере — не трогаем
            if ctype == "text":
                if not ch:
                    ch = await guild.create_text_channel(name, category=category, overwrites=c_ow,
                                                         topic=extra.get("topic"),
                                                         slowmode_delay=extra.get("slowmode", 0))
                elif not mapped:
                    topic = extra.get("topic") or ch.topic
                    strangers(guild, ch, c_ow, ours, left)
                    await fix_rights(ch, c_ow, ours, fixed, **({"topic": topic} if topic != ch.topic else {}))
            else:
                if not ch:
                    ch = await guild.create_voice_channel(name, category=category, overwrites=c_ow,
                                                          user_limit=extra.get("limit", 0),
                                                          bitrate=int(guild.bitrate_limit))
                elif not mapped:
                    strangers(guild, ch, c_ow, ours, left)
                    await fix_rights(ch, c_ow, ours, fixed)
            db.gset(guild, f"ch:{key}", ch.id)
        await progress(f"✅ {cat['name']}" + (f" · не нужны: {skipped_ch}" if skipped_ch else ""))
    await hide_voices_from_friends(bot, guild)  # привязанные каналы семьи сборка не трогает — им запрет отдельно
    if fixed:
        await progress(f"✅ Права поправил в каналах ({len(fixed)}): " + ", ".join(fixed[:8]) + ("…" if len(fixed) > 8 else "")
                       + ". Личные права людей и ваши роли не трогал")
    else:
        await progress("✅ Права доступа в порядке — ничего не менял")
    db.gset(guild, BUILT, ",".join(map(str, sorted(now))))
    if left:
        await progress("⚠️ В закрытых каналах есть доступ и у ролей, которые веду не я: " + "; ".join(
            f"«{n}» — {', '.join(dict.fromkeys(c))}" for n, c in list(left.items())[:6])[:900] + ". Если это бывшая должность, убери ей доступ")
    if reset:
        await progress("✅ Права по шаблону вернул ролям бота: " + ", ".join(reset[:8]))

    if not home:
        return
    afk = bot.ch(guild, "afk")
    try:
        flags = guild.system_channel_flags
        flags.join_notifications = False
        await guild.edit(afk_channel=afk, afk_timeout=900, system_channel_flags=flags)
    except discord.HTTPException:
        pass


BRAND_V = "2"  # новое оформление домашней семьи (assets/family, tools/brand_family.py): сменили — бот один раз обновит сам
BRAND_COLOR = "D01418"  # красный с герба — полоска сообщений семьи


async def apply_branding(bot, guild, progress, force=False):
    if not bot.is_home(guild):
        return  # герб и аватар бота — домашней семьи; чужой сервер не трогаем
    if bot.db.gget(guild, "branding_done") and not force:
        return
    icon = (config.ASSETS / "family" / "icon.png").read_bytes()  # в круге и мелко читается портрет, а не весь герб
    try:
        await guild.edit(icon=icon)
        await progress("✅ Иконка сервера — герб семьи")
    except discord.HTTPException as e:
        log.warning("Иконка: %s", e)
    if "BANNER" in guild.features:
        try:
            await guild.edit(banner=(config.ASSETS / "banner.png").read_bytes())
            await progress("✅ Баннер сервера")
        except discord.HTTPException:
            pass
    if "INVITE_SPLASH" in guild.features:
        try:
            await guild.edit(splash=(config.ASSETS / "splash.png").read_bytes())
        except discord.HTTPException:
            pass
    # аватар бота — его собственный (бот общий для всех семей), не герб семьи
    if not bot.db.get("bot_avatar_set"):
        try:
            await bot.user.edit(avatar=(config.ASSETS / "brand" / "avatar.png").read_bytes())
            bot.db.set("bot_avatar_set", 1)
            await progress("✅ Аватар бота")
        except (discord.HTTPException, OSError):
            pass
    bot.db.gset(guild, "branding_done", 1)


# роли-подписки: ключ → (значок на картинке, о чём зовём)
NOTIFY = {"n_gather": ("events", "когда собираемся в игре"),
          "n_events": ("gift", "ивенты, конкурсы, розыгрыши"),
          "n_news": ("news", "важные объявления"),
          "n_market": ("market", "новые объявления на рынке семьи"),
          "n_streams": ("live", "когда кто-то из семьи выходит в эфир"),
          "n_contracts": ("jobs", "когда контракт компании снова можно брать")}


class SelfRoleButton(discord.ui.DynamicItem[discord.ui.Button], template=r"selfrole:(?P<key>n_\w+)"):
    def __init__(self, key):
        super().__init__(discord.ui.Button(label=config.ROLE_NAMES.get(key, key), style=discord.ButtonStyle.secondary,
                                           custom_id=f"selfrole:{key}"))
        self.key = key

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["key"])

    async def callback(self, inter: discord.Interaction):
        await answer_after(inter, self.switch(inter))  # роль выдаёт Discord — сначала ответить на нажатие
        livepanel.touch(inter.client, inter.guild, "selfroles", delay=5)  # числа на картинке; нет роли — уйдёт и кнопка

    async def switch(self, inter):
        """Подписать или отписать нажавшего. → текст ответа."""
        bot: Any = inter.client
        g, user, role = inter.guild, inter.user, bot.role(inter.guild, self.key)
        if not role:
            return "Такой роли у семьи больше нет."
        name = panelart.plain(role.name)
        try:
            if role in user.roles:
                await user.remove_roles(role, reason="Кнопка «Уведомления»")
                return f"🔕 {name}: больше не зову."
            if not bot.auto_role(g, role):
                return (f"⛔ Роль «{role.name}» даёт власть над сервером или семьёй — по кнопке её не выдаю. "
                        "Скажи руководству.")
            await user.add_roles(role, reason="Кнопка «Уведомления»")
        except discord.HTTPException as e:
            log.info("Уведомления «%s»: роль %s — %s", g.name, role.name, str(e)[:120])
            return f"❌ Не вышло: {role_why(e)}."
        return f"🔔 {name}: буду звать."


# ─────────────── мастер /настройка ───────────────
def can_manage(bot, inter):
    return bool(inter.guild) and (inter.user.id == inter.guild.owner_id or bot.has(inter.user, ["leader", "deputy"])
                                  or inter.user.guild_permissions.administrator)


async def deny(inter):
    await inter.response.send_message("⛔ Только для владельца сервера, Главы или заместителя.", ephemeral=True)


CH_CATS = [c for c in config.STRUCTURE if c["channels"]]  # категории, где есть каналы для привязки
CH_PAGE = 3


def render_chmap(bot, guild, ci):
    cat = CH_CATS[ci]
    lines = [f"**📺 Привязка каналов · {cat['name']}**",
             "Если у семьи уже есть такой канал — выбери его: бот будет им пользоваться и не тронет его права. "
             "Непривязанные `/настройка` создаст сама.", ""]
    for ctype, key, name, _ in cat["channels"]:
        c = bot.ch(guild, key)
        if c and bot.db.gget(guild, f"chmap:{key}"):
            lines.append(f"✅ {name} → {c.mention}")
        elif c:
            lines.append(f"🤖 {name} — канал бота {c.mention}")
        else:
            lines.append(f"▫️ {name} — " + ("бот создаст" if _needs(bot, guild, key) else "не нужен: бот не создаст" if
                         layout.chan_off(bot.db, guild, key) else "появится, когда включите модуль"))
    return "\n".join(lines)[:1900]


class ChanCatSelect(discord.ui.Select):
    def __init__(self, ci):
        opts = [discord.SelectOption(label=c["name"][:100], value=str(i), default=i == ci) for i, c in enumerate(CH_CATS)]
        super().__init__(placeholder="Категория…", options=opts[:25], row=0)

    async def callback(self, inter: discord.Interaction):
        ci = int(self.values[0])
        await inter.response.edit_message(content=render_chmap(inter.client, inter.guild, ci),
                                          view=ChanMapView(inter.client, inter.guild, ci))


class ChanMapSelect(discord.ui.ChannelSelect):
    def __init__(self, bot, guild, key, name, ctype, row):
        self.key, self.name = key, name
        cur = bot.ch(guild, key) if bot.db.gget(guild, f"chmap:{key}") else None
        types = [discord.ChannelType.text, discord.ChannelType.news] if ctype == "text" else \
            [discord.ChannelType.voice, discord.ChannelType.stage_voice]
        super().__init__(placeholder=f"{name} — какой канал у вас?"[:150], channel_types=types, min_values=0,
                         max_values=1, row=row,
                         default_values=[discord.Object(cur.id, type=discord.abc.GuildChannel)] if cur else [])

    async def callback(self, inter: discord.Interaction):
        bot, g = inter.client, inter.guild
        if not can_manage(bot, inter):
            return await deny(inter)
        if self.values:
            c = self.values[0]
            bot.db.gset(g, f"ch:{self.key}", c.id)
            bot.db.gset(g, f"chmap:{self.key}", 1)
            bot.db.gdel(g, f"choff:{self.key}")
            msg = f"✅ {self.name} → <#{c.id}>"
        else:
            bot.db.gdel(g, f"chmap:{self.key}")
            bot.db.gdel(g, f"ch:{self.key}")
            bot.db.gdel(g, f"choff:{self.key}")
            msg = f"↩️ {self.name}: привязка снята — `/настройка` создаст свой канал"
        log.warning("Каналы «%s»: %s (%s)", g.name, msg, inter.user)
        await inter.response.send_message(msg, ephemeral=True)


class ChanMapView(discord.ui.View):
    def __init__(self, bot, guild, ci=0, page=0):
        super().__init__(timeout=600)
        self.ci, self.page = ci, page
        chans = CH_CATS[ci]["channels"]
        pages = max(1, (len(chans) + CH_PAGE - 1) // CH_PAGE)
        self.add_item(ChanCatSelect(ci))
        part = chans[page * CH_PAGE:(page + 1) * CH_PAGE]  # ряд 0 — категории, 1–3 — каналы, 4 — листалка
        for i, (ctype, key, name, _) in enumerate(part):
            self.add_item(ChanMapSelect(bot, guild, key, name, ctype, row=i + 1))
        if pages > 1:
            prev = discord.ui.Button(label="◀", style=discord.ButtonStyle.secondary, disabled=page == 0, row=4)
            nxt = discord.ui.Button(label=f"▶ {page + 1}/{pages}", style=discord.ButtonStyle.secondary,
                                    disabled=page >= pages - 1, row=4)
            prev.callback, nxt.callback = self._go(page - 1), self._go(page + 1)
            self.add_item(prev)
            self.add_item(nxt)
        if off := [key for _, key, *_ in chans if layout.chan_off(bot.db, guild, key) and not bot.ch(guild, key)]:
            back = discord.ui.Button(label=f"Вернуть ненужные ({len(off)})", emoji="↩️", style=discord.ButtonStyle.secondary, row=4)
            back.callback = self._back(off)
            self.add_item(back)

    def _back(self, keys):
        async def cb(inter: discord.Interaction):
            if not can_manage(inter.client, inter):
                return await deny(inter)
            for key in keys:
                inter.client.db.gdel(inter.guild, f"choff:{key}")
            await inter.response.edit_message(content=render_chmap(inter.client, inter.guild, self.ci),
                                              view=ChanMapView(inter.client, inter.guild, self.ci, self.page))
        return cb

    def _go(self, page):
        async def cb(inter: discord.Interaction):
            await inter.response.edit_message(content=render_chmap(inter.client, inter.guild, self.ci),
                                              view=ChanMapView(inter.client, inter.guild, self.ci, page))
        return cb


def audit(bot, guild):
    """Быстрая проверка: права бота, положение его роли, дубли ролей и каналов. Возвращает (строки, есть_проблемы)."""
    me, out, bad = guild.me, [], False
    p = me.guild_permissions
    if p.administrator:
        out.append("✅ У бота права администратора")
    else:
        need = ["manage_roles", "manage_channels", "moderate_members", "move_members", "manage_messages",
                "kick_members", "ban_members", "manage_guild", "view_audit_log"]
        miss = [n for n in need if not getattr(p, n)]
        out.append("⚠️ Боту не хватает прав: " + ", ".join(miss) if miss else "✅ Права бота в порядке")
        bad |= bool(miss)
    above = [r for r in guild.roles if r > me.top_role and not r.managed]
    ours = set()
    for key, *_ in config.ROLES:
        rid = bot.db.gget(guild, f"role:{key}")
        if rid:
            ours.add(int(rid))
    blocked = [r.name for r in above if r.id in ours]
    if blocked:
        out.append("❌ Роли семьи выше роли бота — их он выдать не сможет: " + ", ".join(blocked[:5])
                   + ". Перетащи роль бота выше в настройках сервера.")
        bad = True
    elif above:
        out.append(f"💡 Над ролью бота ещё {len(above)} роль(ей) — это нормально, если это не роли семьи")
    else:
        out.append("✅ Роль бота на самом верху")
    names = {}
    for r in guild.roles:
        names.setdefault(r.name, 0)
        names[r.name] += 1
    dup = [n for n in config.ROLE_NAMES.values() if names.get(n, 0) > 1]
    if dup:
        out.append("⚠️ Дубли ролей: " + ", ".join(dup[:5]) + " — лишние можно удалить")
        bad = True
    cnames = {}
    for c in guild.channels:
        cnames[c.name] = cnames.get(c.name, 0) + 1
    want = {name for cat in config.STRUCTURE for _, _, name, _ in cat["channels"]}
    cdup = [n for n in want if cnames.get(n, 0) > 1]
    if cdup:
        out.append("⚠️ Дубли каналов: " + ", ".join(sorted(cdup)[:5]))
        bad = True
    if not bot.intents.members:
        out.append("⚠️ Выключен интент участников (Server Members Intent) — роли и активность работать не будут")
        bad = True
    return out, bad


def wizard_embed(bot, guild):
    db, fam = bot.db, bot.family(guild)
    prof = bool(db.gget(guild, "family:name")) or bot.is_home(guild)
    fam_mod = bot.get_cog("Families")
    nroles = sum(1 for k, *_ in config.ROLES if db.gget(guild, f"rolemap:{k}"))
    nchan = sum(1 for cat in CH_CATS for _, key, *_ in cat["channels"] if db.gget(guild, f"chmap:{key}"))
    built = sum(1 for cat in CH_CATS for _, key, *_ in cat["channels"] if bot.ch(guild, key))
    total = built + sum(1 for cat in CH_CATS for _, key, *_ in cat["channels"] if _needs(bot, guild, key))
    from core.family import MODULES, module_on
    mods = sum(module_on(db, guild.id, m) for m in MODULES)
    ai = bot.ai_for(guild)
    _, bad = audit(bot, guild)
    steps = [
        ("1", "🏠 Семья", prof, f"«{fam['name']}», сервер {fam['server']}" if prof else "заполни название и сервер"),
        ("2", "🎭 Роли", True, f"привязано своих ролей: {nroles}" if nroles else "свои роли не привязаны — бот создаст"),
        ("3", "📺 Каналы", True, f"привязано своих каналов: {nchan}" if nchan else "свои каналы не привязаны — бот создаст"),
        ("4", "⚙️ Модули", True, f"включено модулей: {mods}/{len(MODULES)}"),
        ("5", "🤖 ИИ", ai.on, ai.name if ai.on else "нет ключа — ИИ-функции выключены"),
        ("6", "🔐 Проверка", not bad, "замечаний нет" if not bad else "есть замечания — открой"),
        ("7", "🏗 Собрать сервер", built >= total, f"каналов на месте: {built}/{total}"),
    ]
    lines = ["Проходи шаги по порядку, любой можно повторить. Выбор в шагах сохраняется сразу, а роли и каналы "
             "на сервере создаются только кнопкой «Собрать сервер».", ""]
    for n, title, ok, note in steps:
        lines.append(f"{'✅' if ok else '▫️'} **{n}. {title}** — {note}")
    if not fam_mod:
        lines.append("\n⚠️ Модуль семей не загружен — шаги 1–2 недоступны.")
    return bot.embed("🧙 Мастер настройки", "\n".join(lines), config.COLOR, guild)


class WizardView(discord.ui.View):
    def __init__(self, cog):
        super().__init__(timeout=1800)
        self.cog = cog
        for label, emoji, fn, style, row in (
                ("Семья", "🏠", self.s_profile, discord.ButtonStyle.secondary, 0),
                ("Роли", "🎭", self.s_roles, discord.ButtonStyle.secondary, 0),
                ("Каналы", "📺", self.s_channels, discord.ButtonStyle.secondary, 0),
                ("Модули", "⚙️", self.s_modules, discord.ButtonStyle.secondary, 0),
                ("ИИ", "🤖", self.s_ai, discord.ButtonStyle.secondary, 1),
                ("Проверка", "🔐", self.s_audit, discord.ButtonStyle.secondary, 1),
                ("Собрать сервер", "🏗", self.s_build, discord.ButtonStyle.success, 1),
                ("Обновить", "🔄", self.s_refresh, discord.ButtonStyle.secondary, 1)):
            b = discord.ui.Button(label=label, emoji=emoji, style=style, row=row)
            b.callback = fn
            self.add_item(b)

    async def interaction_check(self, inter: discord.Interaction) -> bool:
        if can_manage(inter.client, inter):
            return True
        await deny(inter)
        return False

    async def s_refresh(self, inter):
        await inter.response.edit_message(embed=wizard_embed(inter.client, inter.guild), view=self)

    async def s_profile(self, inter):
        from cogs.families import ProfileModal
        await inter.response.send_modal(ProfileModal(inter.client, inter.guild))

    async def s_roles(self, inter):
        from cogs.families import RoleMapView, render_map
        await inter.response.send_message(render_map(inter.client, inter.guild), view=RoleMapView(inter.client, inter.guild),
                                          ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    async def s_channels(self, inter):
        await inter.response.send_message(render_chmap(inter.client, inter.guild, 0),
                                          view=ChanMapView(inter.client, inter.guild, 0), ephemeral=True)

    async def s_modules(self, inter):
        from cogs.control import ModulesView, render
        await inter.response.send_message(render(inter.client, inter.guild), view=ModulesView(inter.client, inter.guild),
                                          ephemeral=True)

    async def s_ai(self, inter):
        bot = inter.client
        # и на домашнем — модалка: свой ключ (в т.ч. Claude) главнее ключей хоста; основной провайдер — /ии основной
        from cogs.control import KeyModal
        await inter.response.send_modal(KeyModal(bot))

    async def s_audit(self, inter):
        from cogs.families import HealthView, health_embed
        from core import health
        items = health.check(inter.client, inter.guild)  # полная проверка, как /семья проверка
        v = HealthView(inter.client, inter.guild, items)
        b = discord.ui.Button(label="Права по каналам", emoji="🔐", style=discord.ButtonStyle.secondary)

        async def perms(i):
            await self.cog.perms_cmd.callback(self.cog, i)
        b.callback = perms
        v.add_item(b)
        await inter.response.send_message(embed=health_embed(inter.client, inter.guild, items), view=v,
                                          ephemeral=True)

    async def s_build(self, inter):
        if not inter.user.guild_permissions.administrator:
            return await inter.response.send_message("⛔ Собрать сервер может только администратор.", ephemeral=True)
        await self.cog.build(inter)


class BuildBusy(Exception):
    """Этот сервер уже собирают (из Discord или с сайта)."""


BUSY_TEXT = "Сборка уже идёт — дождись конца, вторая наделала бы копий каналов и ролей."


class ServerSetup(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.building = set()  # ID серверов, которые собираем прямо сейчас (общий замок Discord и сайта)
        self._ensured = False
        livepanel.register("selfroles", self.refresh_notify)

    @commands.Cog.listener()
    async def on_ready(self):
        """После обновления: досоздать новые каналы и обновить панели, не заставляя жать «Собрать сервер»."""
        if self._ensured:
            return
        self._ensured = True
        appemoji.want_all(self.bot)  # до панелей: кнопки сразу в стиле семьи
        hub = self.bot.get_cog("Hub")
        for g in list(self.bot.home_guilds):
            try:
                healed = layout.heal_bound(self.bot.db, g)
                if healed:
                    log.warning("«%s»: привязанные роли снова видны боту: %s", g.name, ", ".join(healed))
                    await self.bot.log(g, "🎭 Снова учитываю роли, которые были привязаны, но помечены «не нужны»: **"
                                       + "**, **".join(config.ROLE_NAMES[k] for k in healed)
                                       + "**. Какая-то и правда не нужна — сними её: сайт → «Роли».")
                made = await ensure_new_channels(self.bot, g)
                if made:
                    log.info("«%s»: созданы каналы %s", g.name, ", ".join(made))
                if self.bot.db.gget(g, "role:leader"):
                    hidden = await hide_voices_from_friends(self.bot, g)
                    if hidden:
                        log.info("«%s»: войсов скрыто от друзей семьи — %s", g.name, hidden)
                if hub and self.bot.db.gget(g, "role:leader"):
                    await hub.post_panels(g, False)  # панели с новой версией сами переставятся
                    apps = self.bot.get_cog("Applications")
                    if apps:
                        await apps.post_panels(g, False)  # панель заявок — тоже по версии
                        self.bot.spawn(apps.archive_old(g), name="app-archive-old")  # решённые — из «заявок» в архив
                await self.refresh_brand(g)  # сменилось оформление домашней семьи — один раз поставить на сервер
            except Exception:
                log.exception("Досоздание каналов на %s", g.name)

    # ---------- семья сама удалила канал/роль бота — запоминаем «не нужен», сборка их больше не создаёт ----------
    async def _mass(self, g):
        """Больше 3 удалений за минуту — похоже на снос сервера: не помечаем ничего и снимаем пометки, поставленные за эту
        минуту, — тогда «Собрать сервер» вернёт всё."""
        now_ = asyncio.get_running_loop().time()
        hits = [h for h in self.__dict__.setdefault("_del", {}).get(g.id, []) if now_ - h[0] < 60] + [(now_, [])]
        self._del[g.id] = hits
        if len(hits) <= 3:
            return False
        marks = [key for _, keys in hits for key in keys]
        for _, keys in hits:
            keys.clear()
        for key in marks:
            self.bot.db.gdel(g.id, key)
        if marks:
            log.warning("«%s»: удаляют много ролей и каналов подряд — пометки «не нужны» сняты", g.name)
            await self.bot.log(g, "⚠️ Каналы и роли удаляют одно за другим — похоже на снос. Пометки «больше не создаю» снял: `/настройка` → "
                                  "«Собрать сервер» вернёт всё.")
        return True

    def _unwanted(self, g, key):
        """Помечаем «не нужно»; _mass снимет, если это окажется сносом."""
        self.bot.db.gset(g.id, key, 1)
        self._del[g.id][-1][1].append(key)

    @commands.Cog.listener()
    async def on_guild_channel_delete(self, channel):
        g = channel.guild
        if not self.bot.is_family(g):
            return
        db = self.bot.db
        keys = [r["key"][3:] for r in db.all("SELECT key FROM guild_settings WHERE guild_id=? AND key LIKE 'ch:%' "
                                              "AND value=?", g.id, str(channel.id))]
        keys = [k for k in keys if any(k == key for key, *_ in layout.purposes())]
        if not keys or await self._mass(g):
            return
        for k in keys:
            db.gdel(g.id, f"ch:{k}")
            db.gdel(g.id, f"chmap:{k}")
            self._unwanted(g, f"choff:{k}")
        log.info("«%s»: канал %s удалён вручную → не создаём (%s)", g.name, channel.name, ", ".join(keys))
        await self.bot.log(g, f"🗑 Канал «{channel.name}» удалён — я его больше не создаю. Вернуть: сайт → «Каналы» "
                              "→ «Чего у вас нет».")

    @commands.Cog.listener()
    async def on_guild_role_delete(self, role):
        g, db = role.guild, self.bot.db
        if not self.bot.is_family(g):
            return
        mine = {k: ids for k in dict.fromkeys(list(layout.KEYS) + [k for k, *_ in config.ROLES]) if role.id in (ids := layout.key_ids(db, g, k))}
        if not mine or await self._mass(g):  # чужие для бота роли сносом не считаем
            return
        hit = []
        for key, ids in mine.items():
            rest = [x for x in ids if x != role.id and g.get_role(x)]
            db.gdel(g.id, f"role:{key}")
            db.gdel(g.id, f"rolex:{key}")
            db.gdel(g.id, f"rolemap:{key}")
            if rest:  # остались другие роли этого уровня — главной станет первая из них
                db.gset(g.id, f"role:{key}", rest[0])
                db.gset(g.id, f"rolemap:{key}", 1)
                if rest[1:]:
                    db.gset(g.id, f"rolex:{key}", ",".join(map(str, rest[1:])))
            else:
                self._unwanted(g, f"roleoff:{key}")
                hit.append(key)
        db.gdel(g.id, f"rolelvl:{role.id}")
        livepanel.touch(self.bot, g, "selfroles", "roster")  # кнопка этой роли и ранг в составе больше не нужны
        if hit:
            log.info("«%s»: роль %s удалена вручную → не создаём (%s)", g.name, role.name, ", ".join(hit))
            await self.bot.log(g, f"🗑 Роль «{role.name}» удалена — я её больше не создаю. Вернуть: сайт → «Роли».")

    async def open_wizard(self, inter: discord.Interaction):
        if not can_manage(self.bot, inter):
            return await deny(inter)
        await inter.response.send_message(embed=wizard_embed(self.bot, inter.guild), view=WizardView(self),
                                          ephemeral=True)

    async def refresh_texts(self, guild):
        """Правила и «о семье» поменяли в /настройки — правим закреплённые сообщения на месте (картинки остаются)."""
        bot = self.bot
        for key, title, body, color in (("rules", f"📜 Правила семьи {config.FAMILY}", bot.rules_text(guild), config.COLOR),
                                        ("welcome", f"🏛 Семья {config.FAMILY}", bot.welcome_text(guild), config.GOLD)):
            c, mid = bot.ch(guild, key), bot.db.gget(guild, f"panel:{key}")
            if not c or not mid:
                continue
            try:
                msg = await c.fetch_message(int(mid))
                e = bot.embed(title, body[:4000], color, guild)
                if msg.embeds and msg.embeds[0].image:
                    e.set_image(url=msg.embeds[0].image.url)
                if msg.embeds and msg.embeds[0].thumbnail:
                    e.set_thumbnail(url=msg.embeds[0].thumbnail.url)
                await msg.edit(embed=e)
            except (discord.HTTPException, ValueError):
                pass

    async def refresh_brand(self, guild):
        """Сменилось оформление домашней семьи — один раз поставить его на сервер: иконка, баннер, цвет, картинки панелей.
        Свои картинки и цвет, заданные на сайте, не трогаем."""
        bot, db = self.bot, self.bot.db
        if not bot.is_home(guild) or db.gget(guild, "brand:v") == BRAND_V:
            return False
        if not db.gget(guild, "family:color"):
            db.gset(guild, "family:color", BRAND_COLOR)

        async def quiet(_):
            return None
        await apply_branding(bot, guild, quiet, force=True)
        for key in ("rules", "welcome"):
            c, mid = bot.ch(guild, key), db.gget(guild, f"panel:{key}")
            if not c or not mid:
                continue
            kw = self.text_panel(guild, key)
            try:
                await c.get_partial_message(int(mid)).edit(embed=kw["embed"], attachments=[kw["file"]] if "file" in kw else [])
            except (discord.HTTPException, ValueError) as e:
                log.warning("Новое оформление: панель %s не обновил — %s", key, e)
        apps = bot.get_cog("Applications")
        if apps:
            await apps.post_panels(guild, True)
        db.gset(guild, "brand:v", BRAND_V)
        log.info("Новое оформление семьи поставлено на «%s»", guild.name)
        return True

    def text_panel(self, guild, key):
        """Панель «Правила» / «О семье»: текст семьи + её картинка (своя с сайта, стандартная или без)."""
        from core import uploads
        bot = self.bot
        if key == "rules":
            e = bot.embed(f"📜 Правила семьи {config.FAMILY}", bot.rules_text(guild)[:4000], config.COLOR, guild)
        else:
            e = bot.embed(f"🏛 Семья {config.FAMILY}", bot.welcome_text(guild)[:4000], config.GOLD, guild)
        pic = uploads.resolve(bot.db, guild.id, key)
        if not pic:
            return {"embed": e}
        path, name, mode = pic
        (e.set_image if mode == "image" else e.set_thumbnail)(url=f"attachment://{name}")
        return {"embed": e, "file": discord.File(path, filename=name)}

    async def repost_text(self, guild, key):
        """Сменили картинку на сайте — панель пересоздаём (картинку в готовом сообщении Discord не заменить)."""
        async def make():
            return self.text_panel(guild, key)
        return await self.bot.panel_once(guild, key, key, True, make, version=4)

    async def post_panels(self, guild, repost):
        bot = self.bot

        async def rules():
            return self.text_panel(guild, "rules")

        async def welcome():
            return self.text_panel(guild, "welcome")

        await bot.panel_once(guild, "rules", "rules", repost, rules, version=4)  # 4: без чужого герба
        await bot.panel_once(guild, "welcome", "welcome", repost, welcome, version=4)
        await bot.panel_once(guild, "selfroles", "selfroles", repost, functools.partial(self.notify_panel, guild), version=4)
        await self.refresh_notify(guild)

    # ---------- панель «Уведомления» ----------
    async def notify_panel(self, guild, edit=False):
        """Сколько людей подписано и кнопки — только для ролей, которые есть у семьи."""
        bot = self.bot
        have = {k: r for k in NOTIFY if (r := bot.role(guild, k)) is not None and not layout.role_idle(bot, guild, k)}
        names = {k: panelart.plain(config.ROLE_NAMES[k]) for k in have}
        subs = [(names[k], sum(not m.bot for m in r.members), NOTIFY[k][0]) for k, r in have.items()]
        # полоска под числом — доля семьи; подписаться может и гость, поэтому не меньше самого большого числа
        data = {"items": subs, "total": max([len(bot.family_members(guild))] + [n for _, n, _ in subs])}
        view = discord.ui.View(timeout=None)
        for k in have:
            view.add_item(SelfRoleButton(k))

        def embed(pic):
            rows = "\n".join(f"🔔 **{names[k]}** — {NOTIFY[k][1]}" for k in have)
            if not have:
                rows = "Ролей для уведомлений у семьи пока нет. Создаст их «Собрать сервер» в `/настройка`."
            elif not pic:
                rows = f"Нажми кнопку, чтобы включить или выключить пинги:\n\n{rows}"
            return bot.embed(None if pic else "🔔 Уведомления", rows, config.COLOR, guild)
        return await livepanel.build(bot, guild, "selfroles", "selfroles", panelart.notify if have else None, data, embed, view, edit)

    async def refresh_notify(self, guild):
        await livepanel.update(self.bot, guild, "selfroles", "selfroles", functools.partial(self.notify_panel, guild))

    @app_commands.command(name="настройка", description="Мастер настройки: семья, роли, каналы, модули, ИИ, сборка сервера")
    @app_commands.rename(repost="перепостить_панели", branding="обновить_оформление")
    @app_commands.describe(repost="Сразу собрать сервер и заново отправить все панели (без мастера)",
                           branding="Сразу собрать сервер и заново поставить герб на иконку и баннер (без мастера)")
    @app_commands.default_permissions(administrator=True)
    async def setup_cmd(self, inter: discord.Interaction, repost: bool = False, branding: bool = False):
        if repost or branding:  # старый путь: сразу собрать
            if not inter.user.guild_permissions.administrator:
                return await inter.response.send_message("⛔ Только для администратора.", ephemeral=True)
            return await self.build(inter, repost, branding)
        await self.open_wizard(inter)

    async def run_build(self, guild, progress, repost=False, branding=False):
        """Сборка без Discord-окна (её же зовёт сайт): роли, каналы, права, оформление, панели всех модулей.
        Одна на сервер: пока идёт первая, вторая — BuildBusy."""
        if guild.id in self.building:
            raise BuildBusy(BUSY_TEXT)
        self.building.add(guild.id)
        try:
            await self._run_build(guild, progress, repost, branding)
        finally:
            self.building.discard(guild.id)

    async def _run_build(self, guild, progress, repost, branding):
        await build_server(self.bot, guild, progress)
        await apply_branding(self.bot, guild, progress, force=branding)
        for cog in [self, *(c for c in self.bot.cogs.values() if c is not self)]:
            if hasattr(cog, "post_panels"):
                try:  # сломалась одна панель — остальные всё равно ставим
                    await cog.post_panels(guild, repost)
                except Exception:
                    log.exception("Панель модуля %s", type(cog).__name__)
        await progress("✅ Панели отправлены")

    async def build(self, inter: discord.Interaction, repost=False, branding=False):
        """Сборка сервера (роли, каналы, права, оформление, панели) с прогрессом в эфемерном сообщении."""
        if inter.guild and inter.guild.id in self.building:
            return await inter.response.send_message(f"⏳ {BUSY_TEXT}", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        lines = []

        async def progress(t):
            lines.append(t)
            try:
                await inter.edit_original_response(content="⚙️ Собираю сервер...\n" + "\n".join(lines[-25:]))
            except discord.HTTPException:
                pass

        try:
            await self.run_build(inter.guild, progress, repost, branding)
            await inter.edit_original_response(
                content="🎉 **Сервер готов!**\n" + "\n".join(lines[-25:]) +
                        "\n\nВыдай себе роль 👑 Глава семьи. Стандартные каналы Discord («основной» и т.п.) можно удалить."
                        "\nДля ИИ-юриста загрузи правила проекта: `/база правила-проекта`")
        except BuildBusy:
            await inter.edit_original_response(content=f"⏳ {BUSY_TEXT}")
        except discord.Forbidden:
            await inter.edit_original_response(content="❌ Боту не хватает прав. Дай ему роль с правами Администратора "
                                                       "и перетащи её на самый верх списка ролей.")
        except Exception as e:  # лимит каналов, сбой Discord: сказать причину, а не оставить «Собираю сервер…» навсегда
            log.exception("Сборка «%s» остановилась", inter.guild.name)
            why = str(e)[:300] if isinstance(e, discord.HTTPException) else type(e).__name__
            await inter.edit_original_response(content=(f"❌ Сборка остановилась: {why}\nИсправь причину и запусти ещё раз — готовое бот не "
                                                        "пересоздаёт.\n\nУже сделано:\n" + ("\n".join(lines[-20:]) or "—"))[:1990])

    @app_commands.command(name="права", description="Проверить доступ: какие роли что видят, где пишут и говорят")
    @app_commands.default_permissions(administrator=True)
    @staff_only(["leader", "deputy"])
    async def perms_cmd(self, inter: discord.Interaction):
        g, bot = inter.guild, self.bot
        check = [("guest", "👤"), ("friend", "🤝"), ("newbie", "🆕"), ("member", "👥"), ("senior", "🛡"),
                 ("recruiter", "📨"), ("council", "🏛")]
        roles = [(e, bot.role(g, k)) for k, e in check]

        def who(ch, attr):
            out = "".join(e for e, r in roles if r and getattr(ch.permissions_for(r), attr))
            return out or "—"

        def line(ch):
            if isinstance(ch, discord.VoiceChannel):
                return f"👁 {who(ch, 'view_channel')} · 🎙 {who(ch, 'speak')}"
            return f"👁 {who(ch, 'view_channel')} · ✍️ {who(ch, 'send_messages')}"

        e = bot.embed("🔐 Права доступа по ролям",
                      "👤 Гость · 🤝 Друг · 🆕 Новичок · 👥 Член · 🛡 Старший · 📨 Рекрутер · 🏛 Совет\n"
                      "Глава и Заместитель видят всё (у них права администратора) — поэтому ты как Глава видишь все "
                      "каналы. Проверить глазами: Настройки сервера → Роли → ⋯ у роли → «Просмотреть сервер как роль».",
                      config.COLOR, g)
        for cat in config.STRUCTURE:
            category = find_category(bot, g, cat)
            if not category:
                continue
            base = line(category)
            extra = [f"`{c.name[:28]}` {line(c)}" for c in category.channels if line(c) != base]
            e.add_field(name=cat["name"], value=(base + ("\n" + "\n".join(extra) if extra else ""))[:1024],
                        inline=False)
        await inter.response.send_message(embed=e, ephemeral=True)

    @commands.Cog.listener()
    async def on_member_join(self, member: discord.Member):
        bot = self.bot
        if member.bot:
            return
        guest = bot.role(member.guild, "guest")
        if guest and bot.auto_role(member.guild, guest):
            try:
                await member.add_roles(guest)
            except discord.HTTPException:
                pass
        days = (discord.utils.utcnow() - member.created_at).days
        await bot.log(member.guild, f"📥 {member.mention} зашёл на сервер (аккаунту {days} дн."
                                    f"{' ⚠️' if days < 7 else ''})", color=config.GREEN)
        c = bot.ch(member.guild, "guest_q")
        apply = bot.ch(member.guild, "apply")
        guard = bot.get_cog("Security")
        if c and not (guard and guard.raid_active(member.guild) is True):  # в рейд фейков не встречаем: ни карточек, ни упоминаний
            try:
                avatar = await member.display_avatar.replace(size=256, static_format="png").read()
            except livepanel.NET:
                avatar = None
            card = await asyncio.to_thread(images.welcome_card, avatar, "Добро пожаловать", member.display_name,
                                           f"Гость №{member.guild.member_count} · семья "
                                           f"{self.bot.family(member.guild)['name']}",
                                           uploads.card_bg(bot.db, member.guild.id))
            try:
                await c.send(content=f"👋 {member.mention}, рады видеть! Хочешь к нам — жми кнопку в "
                                     f"{apply.mention if apply else '#подать-заявку'}. Вопросы — пиши сюда.",
                             file=discord.File(card, filename="welcome.png"))
            except livepanel.NET as e:
                log.info("Приветствие новичка не ушло: %s", str(e)[:150])


async def setup(bot):
    bot.add_dynamic_items(SelfRoleButton)
    await bot.add_cog(ServerSetup(bot))
