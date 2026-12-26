# -*- coding: utf-8 -*-
"""Ядро бота: доступ к ролям/каналам, общие действия (ранг, исключение, выговор), события семьи."""
import asyncio
import datetime as dt
import functools
import logging
import time

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands

from . import config
from .ai import AI, KEYED
from .db import DB, gid_of as guild_id_of
from . import family as family_mod
from .family import brand as family_brand, feature as family_feature, keep, profile as family_profile
from .kb import KnowledgeBase
from . import billing, layout, livepanel, secret

log = logging.getLogger("family-bot")


def now():
    return discord.utils.utcnow()


def now_iso():
    return now().isoformat()


def parse_dt(s):
    return dt.datetime.fromisoformat(s) if s else None


def fmt_hours(sec):
    sec = int(sec or 0)
    h, m = divmod(sec // 60, 60)
    return f"{h} ч {m} мин" if h else f"{m} мин"


MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября", "ноября",
          "декабря"]
MONTHS_NOM = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь",
              "Ноябрь", "Декабрь"]


def ru_date(d):
    return f"{d.day} {MONTHS[d.month - 1]} {d.year}"


def staff_only(keys):
    async def pred(inter: discord.Interaction):
        if inter.client.has(inter.user, keys):
            return True
        await inter.response.send_message("⛔ Недостаточно прав.", ephemeral=True)
        return False
    pred.keys = keys  # type: ignore[attr-defined]  # кому можно: панель не показывает кнопку, которая откажет (cogs/hub.may_use)
    return app_commands.check(pred)


def family_only():
    async def pred(inter: discord.Interaction):
        if inter.client.has(inter.user, config.FAMILY_PLUS):
            return True
        await inter.response.send_message("Эта команда только для семьи.", ephemeral=True)
        return False
    return app_commands.check(pred)


def guarded(fn):
    """Для фоновых задач (tasks.loop): ошибка в одном проходе не должна останавливать задачу навсегда."""
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            return await fn(*args, **kwargs)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Фоновая задача %s: ошибка, следующий проход — по расписанию", fn.__name__)
    return wrapper


_BRAND = None  # FamilyBot.brand — подставляет профиль семьи в текст ЛС участнику сервера


async def answer_after(inter, coro, ephemeral=True, **kwargs):
    """Ответ, который считается дольше 3 с (ЛС, журнал, панели): сначала defer, потом текст из coro.
    Иначе Discord отвечает 10062 Unknown interaction, а человек видит «Приложение не отвечает»."""
    if not inter.response.is_done():
        try:
            await inter.response.defer(ephemeral=ephemeral, thinking=True)
        except discord.HTTPException:
            pass
    text = await coro
    try:
        await inter.followup.send(text, ephemeral=ephemeral, **kwargs)
    except discord.HTTPException:
        pass


# для текста, который написал человек или ИИ: зовём только людей — ни ролей, ни @everyone
ONLY_USERS = discord.AllowedMentions(everyone=False, roles=False, users=True, replied_user=False)


async def safe_dm(user, *args, **kwargs):
    try:
        if _BRAND and isinstance(user, discord.Member):
            if args and isinstance(args[0], str):
                args = (_BRAND(user.guild, args[0]),) + tuple(args[1:])
            if isinstance(kwargs.get("content"), str):
                kwargs["content"] = _BRAND(user.guild, kwargs["content"])
        await user.send(*args, **kwargs)
        return True
    except (discord.HTTPException, AttributeError):
        return False


MAIL_MAX, MAIL_NOW, MAIL_PAUSE = 300, 5, 1.0  # рассылка в ЛС: предел за раз · столько шлём сразу · пауза между письмами


async def mail_out(people, send_one):
    """Разослать ЛС по одному с паузой (Discord не любит пачки). → те, до кого не дошло."""
    failed = []
    for i, m in enumerate(people):
        if i:
            await asyncio.sleep(MAIL_PAUSE)
        try:
            await send_one(m)
        except (discord.DiscordException, OSError) as e:
            log.info("Рассылка: %s не получил — %s", getattr(m, "id", "?"), str(e)[:120])
            failed.append(m)
    return failed


def not_reached(failed):
    """Кому не дошло — именами (до 15)."""
    if not failed:
        return ""
    more = f" и ещё {len(failed) - 15}" if len(failed) > 15 else ""
    return f"Не дошло до {len(failed)}: " + ", ".join(m.display_name for m in failed[:15]) + more + " — закрыта личка."


IMAGE_MAX = 10 * 1024 * 1024


def image_error(att):
    """Проверка картинки к объявлению: None — годится, иначе текст ошибки."""
    if att is None:
        return None
    ctype = (getattr(att, "content_type", "") or "").lower()
    name = (getattr(att, "filename", "") or "").lower()
    if not (ctype.startswith("image/") or name.endswith((".png", ".jpg", ".jpeg", ".gif", ".webp"))):
        return "❌ Прикрепи картинку (png, jpg, gif или webp)."
    if (getattr(att, "size", 0) or 0) > IMAGE_MAX:
        return "❌ Картинка больше 10 МБ — сожми её или пришли поменьше."
    return None


async def attach_image(embed, att):
    """Картинку из слэш-команды — в embed (крупно, под текстом). → файл для send(file=…) или None."""
    if att is None:
        return None
    try:
        f = await att.to_file()
    except discord.HTTPException:
        return None
    embed.set_image(url=f"attachment://{f.filename}")
    return f


FOREIGN_COMMANDS = {"семья"}  # единственные команды на серверах, где семья не подключена


def owner_ids(bot, home=None):
    """Владельцы бота: владелец главного сервера и разработчик (/разработчик кому). Один ответ для сайта, заказов и обновления."""
    home = home or (bot.get_guild(bot.home_id) if bot.home_id else None)
    ids = {home.owner_id} if home else set()
    dev = str(bot.db.get("dev:user") or "")
    return ids | ({int(dev)} if dev.isdecimal() else set())


def event_guild_id(args):
    """ID сервера, к которому относится событие (или None для личных сообщений и служебных событий)."""
    for a in args:
        if isinstance(a, discord.Guild):
            return a.id
        g = getattr(a, "guild", None)
        if isinstance(g, discord.Guild):
            return g.id
        gid = getattr(a, "guild_id", None)
        if isinstance(gid, int):
            return gid
    return None


class Warned(int):
    """Сколько выговоров стало у человека. note — что при этом не вышло (« ⚠️ …»), пусто — всё в порядке."""
    note = ""


def warn_note(n):
    """Приписка к ответу «выговор выдан»: запись есть, а канал её не увидел."""
    return getattr(n, "note", "")


class RoleError(Exception):
    """Роль не выдать и не снять — причина словами для человека. Поднимается ДО любых изменений."""


def fresh(member):
    """Этот же человек с нынешними ролями: кнопка или меню помнят его таким, каким он был при открытии."""
    now_ = member.guild.get_member(member.id) if isinstance(member, discord.Member) else None
    return now_ if now_ is not None and now_.id == member.id else member


async def present(member):
    """Этот же человек, каким он состоит на сервере сейчас, или None — ушёл, выгнали или проверить не вышло. Для прав: кнопка в личке
    живёт и у того, кого с сервера уже убрали, а старый объект помнит все его прежние роли."""
    if not isinstance(member, discord.Member):
        return member
    now_ = member.guild.get_member(member.id)
    if now_ is not None:
        return now_ if now_.id == member.id else member
    try:
        return await member.guild.fetch_member(member.id)  # список участников ещё не догрузился — спрашиваем Discord
    except (discord.HTTPException, aiohttp.ClientError, OSError):
        return None


def role_why(e):
    """Почему не вышло с ролью — словами: своя причина или отказ Discord."""
    if isinstance(e, discord.Forbidden):
        return "Discord не дал: роль бота ниже нужной или нет права «Управлять ролями» — подними роль бота выше"
    return str(e)[:300] if isinstance(e, RoleError) else f"Discord ответил ошибкой: {str(e)[:150]}"


def fail_text(e):
    """Что сказать человеку про сбой команды: причину словами, без внутренностей (пути, SQL, коды Discord) — они уже в журнале ошибок."""
    if isinstance(e, RoleError):  # не сбой бота, а настройка сервера
        return f"❌ {e}"
    if isinstance(e, discord.Forbidden):
        return "❌ Боту не хватает прав. Перетащи роль бота на самый верх списка ролей."
    return (f"❌ Что-то пошло не так ({type(e).__name__}). Ошибка уже записана и уйдёт разработчику — "
            "попробуй ещё раз чуть позже.")


class FamilyTree(app_commands.CommandTree):
    async def interaction_check(self, inter: discord.Interaction) -> bool:
        bot = inter.client
        if inter.guild is None or bot.is_family(inter.guild):
            return True
        cmd = inter.command
        parent = getattr(cmd, "root_parent", None)
        root = parent.name if parent else (cmd.name if cmd else "")
        if root in FOREIGN_COMMANDS:
            return True
        await inter.response.send_message("Семья на этом сервере не подключена. Владелец сервера может подключить её "
                                          "командой `/семья подключить`.", ephemeral=True)
        return False


class FamilyBot(commands.Bot):
    def __init__(self, presences=True):
        intents = discord.Intents.default()
        intents.members = True
        intents.presences = presences  # статус «Стримит» для анонсов эфиров
        intents.voice_states = True
        intents.message_content = True
        # @everyone/@here — только там, где это явно разрешено в самой отправке (объявления с «пинг всех»)
        super().__init__(command_prefix="!!ulyanov!!", intents=intents, help_command=None, tree_cls=FamilyTree,
                         allowed_mentions=discord.AllowedMentions(everyone=False, roles=True, users=True,
                                                                  replied_user=False))
        self.presences_on = presences
        self.db = DB(config.DB_PATH, config.GUILD_ID)
        secret.rekey_all(self.db)
        self.ai = AI(self.db)
        self.kb = KnowledgeBase(self.db)
        self.voice_sessions = {}
        # подключённые семьи (кроме домашней) — в памяти, чтобы не лезть в базу на каждое событие
        self.families = {int(r["guild_id"]) for r in self.db.all(
            "SELECT guild_id FROM guild_settings WHERE key='family:enabled' AND value='1'")}
        self._synced_ids = set()
        billing.ensure(self.db)
        self._ai_cache = {}  # guild_id -> (ключи, AI) для семей со своими ключами
        parse = self._connection.parsers["INTERACTION_CREATE"]
        self._connection.parsers["INTERACTION_CREATE"] = lambda data: self._pressed(parse, data)
        self.own_removed = {}  # что удалил или забанил сам бот: id → monotonic (защита от сноса таким не тревожит)
        for name in ("delete_channel", "delete_role", "ban"):
            self._mark_own(name)
        global _BRAND
        _BRAND = self.brand

    def _pressed(self, parse, data):
        """Кнопка или окно на сервере, где семью отключили: библиотека отдаёт их модулям мимо dispatch, и старая «Подать заявку»
        вела бы в тупик. Отвечаем здесь. Работают только кнопки самого подключения (fam:…)."""
        gid = int(data.get("guild_id") or 0)
        if data.get("type") in (3, 5) and gid and not self.is_family_id(gid) and \
                not str((data.get("data") or {}).get("custom_id") or "").startswith("fam:"):
            self.spawn(self._not_connected(discord.Interaction(data=data, state=self._connection)), name="not-connected")
            return
        parse(data)

    async def _not_connected(self, inter):
        try:
            await inter.response.send_message("Семья на этом сервере сейчас не подключена, поэтому кнопка не работает. Владелец "
                                              "сервера может вернуть бота: `/семья подключить`.", ephemeral=True)
        except discord.HTTPException as e:
            log.info("Кнопка на отключённом сервере: %s", str(e)[:120])

    def _mark_own(self, name):
        """Запомнить id канала, роли или человека, которых удаляет сам бот, — откуда бы его ни попросили. Помечаем до запроса:
        событие об удалении приходит раньше ответа."""
        call = getattr(self.http, name)

        async def marked(*a, **kw):
            uid, t = int(a[1] if name == "delete_role" else a[0]), time.monotonic()
            self.own_removed = {k: v for k, v in self.own_removed.items() if t - v < 120}
            self.own_removed[uid] = t
            try:
                return await call(*a, **kw)
            except Exception:  # не удалили — если это сейчас сделает кто-то другой, считать надо
                self.own_removed.pop(uid, None)
                raise
        setattr(self.http, name, marked)

    def did_it(self, uid):
        """Это удаление (бан) — дело рук самого бота? Отметка одноразовая."""
        return self.own_removed.pop(uid, None) is not None

    # ---------- фоновые задачи ----------
    def spawn(self, coro, name=None):
        """Фоновая задача «запустил и забыл», но под присмотром: ссылка хранится (иначе сборщик мусора может
        прибить задачу на середине), упавшая — пишется в журнал ошибок (→ отчёт разработчику), а не теряется молча."""
        task = asyncio.get_running_loop().create_task(coro, name=name)
        tasks = self.__dict__.setdefault("_bg_tasks", set())
        tasks.add(task)
        task.add_done_callback(self._bg_done)
        return task

    def _bg_done(self, task):
        self.__dict__.get("_bg_tasks", set()).discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("Фоновая задача %s упала", task.get_coro().__qualname__ if task.get_coro() else task.get_name(),
                      exc_info=exc)

    # ---------- свой сервер и серверы союзников ----------
    @property
    def home_id(self):
        if config.GUILD_ID:
            return config.GUILD_ID
        hid = self.db.get("home_guild")
        if hid:
            return int(hid)
        return self.guilds[0].id if len(self.guilds) == 1 else None

    @property
    def home_guilds(self):
        """Все серверы, где работает семья (домашний + подключённые). По ним ходят фоновые задачи."""
        return [g for g in self.guilds if self.is_family_id(g.id)]

    def is_home(self, guild):
        """Главный (домашний) сервер — где живёт владелец бота. Он неизвестен — главным не считаем никого: у главного
        перезапуск, копия всей базы и ключи хоста."""
        return guild is None or (self.home_id is not None and guild.id == self.home_id)

    def is_family_id(self, gid):
        return gid in self.families or (self.home_id is not None and gid == self.home_id)

    def is_family(self, guild):
        """Сервер, где работает полный функционал семьи."""
        return guild is None or self.is_family_id(guild.id)

    def set_family(self, guild, on):
        self.db.gset(guild, "family:enabled", "1" if on else "0")
        (self.families.add if on else self.families.discard)(guild.id)

    # ---------- ИИ и модули семьи ----------
    def ai_for(self, guild):
        """ИИ этой семьи. Домашний сервер — ключи из /ии ключ, если заданы (главнее), иначе/в запас — ключи хоста;
        остальные — только свои ключи (/ии ключ), иначе ИИ выключен."""
        if guild is None:
            return self.ai
        ai = self._ai_for(guild)
        ai.claude_limit, ai.claude_scope = self.num(guild, "claude_daily"), guild_id_of(guild)
        gid = guild_id_of(guild)
        if gid != self.home_id and not secret.read(self.db, "ai:claude", gid):
            # Claude хоста по подписке: семья может только уменьшить лимит, не поднять выше тарифа
            cap = billing.claude_cap(self.db)
            ai.claude_limit = min(ai.claude_limit, cap) if ai.claude_limit else cap
        from .projects import info as project_info
        ai.project = project_info(self.db, guild_id_of(guild))
        return ai

    def _ai_for(self, guild):
        gid = guild_id_of(guild)
        keys = {p: secret.read(self.db, f"ai:{p}", gid) for p in KEYED}
        keys = {p: k for p, k in keys.items() if k}
        primary = self.db.gget(gid, "ai:primary") or None  # /ии основной; нет — AI_PROVIDER / бесплатный
        home = gid == self.home_id
        tier = "pro" if home else self.plan(gid)
        if home:
            if not keys and not primary:
                return self.ai
            # свой ключ главнее; ключ хоста (в т.ч. ANTHROPIC_API_KEY) — запасной. Бесплатным чужим семьям ключи
            # хоста не даём (решение владельца: лимит и платный Claude хоста не делим) — у них только свои.
            keys = {**{p: k for p, k in self.ai.keys.items() if p in KEYED}, **keys}
        elif tier in billing.PAID:
            # подписка: «Плюс» — бесплатные ключи хоста, «Про» — ещё и Claude хоста; свой ключ семьи главнее
            host = {p: k for p, k in self.ai.keys.items() if p in KEYED and (p != "claude" or tier == "pro")}
            keys = {**host, **keys}
            if tier == "pro" and "claude" in host and not primary:
                primary = "claude"
        sig = (home, tier, primary) + tuple(sorted(keys.items()))
        cached = self._ai_cache.get(gid)
        if cached and cached[0] == sig:
            return cached[1]
        ai = AI(self.db, keys=keys, scope=None if home else gid, primary=primary)  # дневной лимит домашнего — общий, как раньше
        self._ai_cache[gid] = (sig, ai)
        return ai

    def plan(self, guild):
        """Тариф семьи: free · plus · pro (core/billing). Главный сервер — всегда pro."""
        gid = guild_id_of(guild)
        try:
            return billing.tier_of(self.db, gid, home=gid == self.home_id)
        except Exception:  # noqa: BLE001 — база не готова и т.п.: бесплатный
            return "free"

    def feature(self, guild, key):
        """Включён ли модуль у этой семьи (/настройки)."""
        return guild is None or family_feature(self.db, guild_id_of(guild), key)

    def num(self, guild, key):
        """Число семьи из /настройки → «🔢 Числа» (core/family.NUMBERS)."""
        return family_mod.number(self.db, guild_id_of(guild) if guild is not None else self.home_id, key)

    def rules_text(self, guild):
        """Правила семьи: свои (/настройки → «📜 Тексты») или стандартные — под семью."""
        own = family_mod.text(self.db, guild_id_of(guild), "rules") if guild is not None else None
        if own:
            return own
        return self.brand(guild, config.RULES_TEXT.replace("3 активных выговора",
                                                          f"{self.num(guild, 'warn_limit')} активных выговора"))

    def welcome_text(self, guild):
        own = family_mod.text(self.db, guild_id_of(guild), "welcome") if guild is not None else None
        return own or self.brand(guild, config.WELCOME_TEXT)

    def checklist(self, guild):
        return family_mod.checklist(self.db, guild_id_of(guild))

    def situational(self, guild):
        return family_mod.situational(self.db, guild_id_of(guild))

    # ---------- профиль семьи ----------
    def family(self, guild):
        """{'name','gen','server','title'} семьи этого сервера."""
        return family_profile(self.db, guild_id_of(guild) if guild is not None else self.home_id)

    def brand(self, guild, text):
        """Текст, написанный под семью по умолчанию, → под семью этого сервера."""
        if guild is None:
            return text
        return family_brand(self.db, guild_id_of(guild), text)

    async def sync_commands(self, guild):
        """Полный набор команд на сервере семьи."""
        self.tree.clear_commands(guild=guild)
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        self._synced_ids.add(guild.id)

    def dispatch(self, event_name, /, *args, **kwargs):
        """События с серверов, где семья не подключена, получает только модуль подключения семей."""
        gid = event_guild_id(args)
        if gid is None or self.is_family_id(gid):
            return super().dispatch(event_name, *args, **kwargs)
        allowed = {c for c in (self.get_cog("Families"),) if c}
        if not allowed:
            return
        ev = "on_" + event_name
        for fn in self.extra_events.get(ev, []):
            if getattr(fn, "__self__", None) in allowed:
                self._schedule_event(fn, ev, *args, **kwargs)

    # служебные и «личные» команды — подкомандами двух групп: у Discord лимит 100 команд на сервер, а эти и так
    # редко набирают руками (руководство — с панели и /помощь). Сами команды живут в своих модулях как раньше.
    COMMAND_GROUPS = {
        "бот": ("Служебное: статус, обновление, перезапуск, копия базы, ошибки, голос озвучки", True,
                ["статус", "перезапуск", "обновить", "модуль", "ошибки", "копия", "голос", "швейцар-статус",
                 "заказ", "заказы", "сайт"]),
        "помощник": ("Швейцар и ты: визиты в войс, пересказ, досье, прозвища", False,
                     ["визиты", "пересказ", "досье", "забудь_меня", "любимчики", "прозвище", "кабинет"]),
    }

    def regroup(self):
        """Переносит команды из COMMAND_GROUPS в группы. Повторный вызов безопасен (после перезагрузки модуля его
        команды снова оказываются в корне — переносим ещё раз, со свежей привязкой к модулю)."""
        for gname, (desc, admin, names) in self.COMMAND_GROUPS.items():
            grp = self.tree.get_command(gname)
            if not isinstance(grp, app_commands.Group):
                grp = app_commands.Group(name=gname, description=desc, guild_only=True,
                                         default_permissions=discord.Permissions(administrator=True) if admin else None)
                self.tree.add_command(grp)
            for n in names:
                cmd = self.tree.get_command(n)
                if not isinstance(cmd, app_commands.Command):
                    continue
                self.tree.remove_command(n)
                if grp.get_command(n):
                    grp.remove_command(n)
                b = cmd.binding
                grp.add_command(cmd._copy_with(parent=grp, binding=b, bindings={b: b} if b is not None else {},
                                               set_on_binding=False))

    async def load_extension(self, name, *, package=None):
        await super().load_extension(name, package=package)
        self.regroup()

    async def reload_extension(self, name, *, package=None):
        await super().reload_extension(name, package=package)
        self.regroup()

    async def setup_hook(self):
        # сборщик ошибок — первым: модуль, который не загрузится раньше errorwatch, тоже должен попасть в отчёт
        from cogs.errorwatch import ErrorCollector
        self.error_collector = ErrorCollector()
        logging.getLogger().addHandler(self.error_collector)
        # свои эмодзи (assets/emoji) — до загрузки модулей, чтобы панели сразу вышли с ними; долго — догрузятся в фоне
        from . import appemoji
        try:
            await asyncio.wait({self.spawn(appemoji.sync(self), name="app-emoji")}, timeout=60)
        except Exception:  # noqa: BLE001
            log.exception("Эмодзи приложения")
        from . import keycare
        self.spawn(keycare.seal_later(self), name="seal-keys")
        self.spawn(keycare.tell_lost(self), name="lost-keys")
        for ext in config.EXTENSIONS:
            try:
                await self.load_extension(ext)
            except Exception:
                log.exception("Модуль %s не загрузился", ext)
        self.tree.on_error = self.on_app_error
        self.invite = (f"https://discord.com/oauth2/authorize?client_id={self.application_id}"
                       f"&permissions=8&scope=bot%20applications.commands")
        self._synced = False
        if config.GUILD_ID:
            g = discord.Object(config.GUILD_ID)
            self.tree.copy_global_to(guild=g)
            try:
                await self.tree.sync(guild=g)
                self._synced = True
                self._synced_ids.add(config.GUILD_ID)
            except discord.Forbidden:
                log.error("Нет доступа к серверу GUILD_ID=%s — после подключения проверю, на каких серверах бот.",
                          config.GUILD_ID)
            except (*livepanel.NET, app_commands.AppCommandError):  # сбой Discord или одна плохая команда — не повод не запуститься
                log.exception("Команды при запуске не зарегистрированы — повторю после подключения")

    def remember_home(self):
        """Запомнить домашний сервер: GUILD_ID пропадёт из окружения, а бот стоит на нескольких серверах — главным останется он же."""
        hid = config.GUILD_ID or (self.guilds[0].id if len(self.guilds) == 1 else None)
        if hid and str(self.db.get("home_guild") or "") != str(hid) and \
                (config.GUILD_ID or not self.db.get("home_guild")):
            self.db.set("home_guild", str(hid))
        if self.home_id:
            self.db.adopt_orphans(self.home_id)
        elif self.guilds:
            text = ("Не знаю, какой сервер главный: база пустая, а бот стоит на нескольких. Задай GUILD_ID (ID главного сервера) "
                    "в окружении хостинга и перезапусти бота — до этого команды главного сервера закрыты.")
            log.error(text)
            print("❌ " + text, flush=True)

    async def on_guild_join(self, _guild):
        self.remember_home()  # бот стартовал без серверов: первый, куда его позвали, — главный

    async def on_ready(self):
        log.info("Бот запущен как %s (серверов: %d)", self.user, len(self.guilds))
        self.remember_home()
        from .projects import name as project_name
        game = project_name(self.db, self.home_id) if self.home_id else "Россия Онлайн"
        name = game if self.families else f"{game} · семья {config.FAMILY}"
        await self.change_presence(activity=discord.Game(name=name))
        print("\n================================================")
        print("Серверы, на которых стоит бот:")
        for g in self.guilds:
            print(f"  • {g.name} — ID {g.id}{'  ✅ (GUILD_ID из .env)' if g.id == config.GUILD_ID else ''}")
        if not self.guilds:
            print("  (ни одного!)\n❌ Бот не добавлен на сервер. Открой ссылку в браузере и добавь его:\n  " + self.invite)
        else:
            for g in self.home_guilds:
                if g.id in self._synced_ids:
                    continue
                try:
                    await self.sync_commands(g)
                    print(f"✅ Команды зарегистрированы на сервере «{g.name}».")
                except discord.HTTPException:
                    print(f"❌ «{g.name}»: нет права на команды. Пригласи бота ещё раз:\n  {self.invite}")
            self._synced = True
            if config.GUILD_ID not in [g.id for g in self.guilds] and len(self.guilds) == 1:
                print(f"💡 Поставь в .env: GUILD_ID={self.guilds[0].id}")
        print("================================================\n", flush=True)

    async def on_app_error(self, inter: discord.Interaction, error):
        if isinstance(error, app_commands.CheckFailure):
            return
        orig = getattr(error, "original", error)
        if isinstance(orig, RoleError):  # не сбой бота, а настройка сервера — причину говорим как есть
            log.info("Команда /%s: %s", inter.command.name if inter.command else "?", orig)
            text = fail_text(orig)
            try:
                await (inter.followup.send if inter.response.is_done() else inter.response.send_message)(text, ephemeral=True)
            except discord.HTTPException as e:
                log.info("Команда: ответ не дошёл — %s", e)
            return
        log.exception("Ошибка команды /%s", inter.command.name if inter.command else "?", exc_info=orig)
        text = fail_text(orig)
        try:
            if inter.response.is_done():
                await inter.followup.send(text, ephemeral=True)
            else:
                await inter.response.send_message(text, ephemeral=True)
        except discord.HTTPException:
            pass

    # ---------- роли и каналы ----------
    def role(self, guild, key):
        if self.db.gget(guild, f"roleoff:{key}"):
            return None  # у семьи такой роли нет (сайт → Роли): не ищем и по названию
        rid = self.db.gget(guild, f"role:{key}")
        r = guild.get_role(int(rid)) if rid else None
        return r or discord.utils.get(guild.roles, name=config.ROLE_NAMES.get(key, ""))

    def ch(self, guild, key):
        cid = self.db.gget(guild, f"ch:{key}")
        return guild.get_channel(int(cid)) if cid else None

    def role_ids(self, guild, keys):
        """ID ролей сервера для ролей бота: основная (role:<k>) + дополнительные с тем же значением (rolex:<k>, сайт)."""
        out = set()
        for k in keys:
            for raw in [self.db.gget(guild, f"role:{k}")] + str(self.db.gget(guild, f"rolex:{k}") or "").split(","):
                raw = str(raw or "").strip()
                if raw.isdigit():
                    out.add(int(raw))
        return out

    def has(self, member, keys):
        if not isinstance(member, discord.Member):
            return False
        if not self.is_family(member.guild):
            return False  # роли семьи есть только на серверах семей
        if member.guild_permissions.administrator:
            return True
        ids = self.role_ids(member.guild, keys)
        return any(r.id in ids for r in member.roles)

    def in_family(self, member):
        if not isinstance(member, discord.Member):
            return False
        ids = self.role_ids(member.guild, config.FAMILY_RANKS)
        return any(r.id in ids for r in member.roles)

    def family_members(self, guild):
        ids = self.role_ids(guild, config.FAMILY_RANKS)
        return [m for m in guild.members if not m.bot and any(r.id in ids for r in m.roles)]

    def rank_index(self, member):
        """Место в иерархии семьи: 0 — Глава … 10 — Новичок, 99 — не в семье. Владелец сервера — выше всех.
        Считаем по рангам, а не по самой высокой роли: «🔴 В эфире» и личные роли бустеров стоят высоко,
        но власти не дают."""
        if not isinstance(member, discord.Member):
            return 99
        if member.id == member.guild.owner_id:
            return -1
        have = {r.id for r in member.roles}
        for i, k in enumerate(config.ROSTER_ORDER):
            if self.role_ids(member.guild, [k]) & have:
                return i
        return 99

    def outranks(self, actor, target):
        """Может ли actor применять кадровые меры к target (строго выше по иерархии)."""
        return self.rank_index(actor) < self.rank_index(target)

    def rank_deny(self, by, member, key):
        """Почему by не может дать человеку ранг key («» — может): не из семьи — выше новичка только через приём."""
        if key != "newbie" and not self.in_family(member) and not self.has(by, ["leader", "deputy"]):
            return ("Этот человек не в семье. Сначала прими его: заявка или `/принять`. "
                    "Сразу выше новичка ставят только Глава и заместитель.")
        return ""

    def can_unwarn(self, by, uid):
        """Может ли by снять выговор человеку uid → (можно, причина отказа): не себе и только тем, кто ниже. Владельцу сервера — всё."""
        guild = by.guild
        if by.id == guild.owner_id:
            return True, ""
        if uid == by.id:
            return False, "Себе выговор не снимают — попроси того, кто выше."
        m = guild.get_member(uid)
        if m is not None and not self.outranks(by, m):
            return False, "Снять выговор можно только тому, кто ниже тебя по иерархии."
        return True, ""

    def can_post(self, actor, target, post):
        """Может ли actor выдать/снять должность post участнику target → (можно, причина отказа)."""
        if self.has(actor, ["leader", "deputy"]):
            return True, ""
        if not self.has(actor, config.POST_GIVERS):
            return False, "Должности выдают руководство и старший состав."
        if post not in config.JUNIOR_POSTS:
            return False, "Эту должность выдают только Глава и заместитель."
        if target.id == actor.id:
            return False, "Себе должность выдать нельзя."
        if not self.in_family(target):
            return False, "Этот человек не в семье."
        if self.has(target, config.LEAD + ["hr_head"]):
            return False, "Должности руководства меняют только Глава и заместитель."
        return True, ""

    def rank_name(self, member):
        for key in config.ROSTER_ORDER:
            r = self.role(member.guild, key)
            if r and r in member.roles:
                return r.name
        return "—"

    # ---------- оформление ----------
    def family_color(self, guild):
        """Фирменный цвет семьи (сайт → «Профиль семьи»), иначе None."""
        try:
            raw = str(self.db.gget(getattr(guild, "id", guild), "family:color") or "")
            return int(raw, 16) if len(raw) == 6 else None
        except (ValueError, TypeError, AttributeError):
            return None

    def embed(self, title=None, description=None, color=config.COLOR, guild=None):
        if guild is not None and color == config.COLOR:
            color = self.family_color(guild) or color  # главный цвет бота → цвет семьи
        e = discord.Embed(title=title, description=description, color=color)
        icon = guild.icon.url if guild and guild.icon else None
        footer = config.FOOTER
        if guild is not None:
            e.title, e.description = self.brand(guild, e.title), self.brand(guild, e.description)
            try:
                footer = (self.db.gget(getattr(guild, "id", guild), "family:footer") or "").strip() or footer
            except AttributeError:
                pass
        e.set_footer(text=self.brand(guild, footer), icon_url=icon)
        return e

    async def log(self, guild, text, key="logs", color=0x607D8B):
        c = self.ch(guild, key)
        if c:
            try:
                await c.send(embed=discord.Embed(description=text, color=color, timestamp=now()))
            except livepanel.NET:  # и обрыв связи: дело уже сделано, журнал его не отменяет
                pass

    async def panel_once(self, guild, key, channel_key, repost, make_kwargs, version=1):
        """Отправляет панель один раз. Если панель устарела (новая версия) или repost — пересоздаёт. Прочитать старую не вышло
        (сбой Discord, нет права на историю) — оставляем её: вторая панель хуже несвежей. → сообщение или None."""
        c = self.ch(guild, channel_key)
        if not c:
            return None
        old = self.db.gget(guild, f"panel:{key}")
        old_ver, before = int(self.db.gget(guild, f"panelv:{key}") or 0), None
        if old:
            try:
                before = await c.fetch_message(int(old))
                if not repost and old_ver >= version:
                    return before
            except discord.NotFound:
                pass  # панель удалили руками или канал сменился
            except livepanel.NET as e:
                log.warning("Панель %s на «%s»: старую не прочитать (%s) — новую не ставлю", key, guild.name, str(e)[:150])
                return None
        kwargs = await make_kwargs() if callable(make_kwargs) else make_kwargs
        msg = await c.send(**kwargs)
        self.db.gset(guild, f"panel:{key}", msg.id)
        self.db.gset(guild, f"panelv:{key}", version)
        if before is not None:  # старую убираем, когда новая уже стоит
            try:
                await before.delete()
            except livepanel.NET as e:
                log.info("Панель %s на «%s»: старая не удалена — %s", key, guild.name, str(e)[:150])
        return msg

    # ---------- общие действия ----------
    def emit(self, guild, kind, **data):
        """Событие семьи → летопись, наставничество и т.д."""
        self.dispatch("family_event", guild, kind, data)

    def key_roles(self, member, keys):
        """Роли человека, дающие ему эти ключи: основные (role:) и дополнительные (rolex:, сайт → «Роли»)."""
        ids = self.role_ids(member.guild, keys) | {r.id for r in (self.role(member.guild, k) for k in keys) if r}
        return [r for r in member.roles if r.id in ids]

    async def set_post(self, member, key, added, reason=None):
        """Выдать должность или снять её целиком — вместе с дополнительными ролями. → роли, которые изменились."""
        member = fresh(member)
        g = member.guild
        if added:
            role = self.role(g, key)
            if role is None:
                raise RoleError(f"у семьи нет роли «{config.ROLE_NAMES.get(key, key)}» — назначь её: сайт → «Роли»")
            roles = [role] if role not in member.roles else []
        else:
            roles = self.key_roles(member, [key])
            ranks = {r.id for r in self.key_roles(member, list(config.BASE_RANKS))}
            shared = [r.name for r in roles if r.id in ranks]
            if shared:  # одна роль — и ранг, и должность: сняли бы — человек вылетел бы из семьи
                raise RoleError(f"должность даёт роль «{shared[0]}», а она же — ранг в семье. "
                                "Смени ранг или раздели роли: сайт → «Роли»")
        if roles:
            self.role_check(g, roles)
            await (member.add_roles if added else member.remove_roles)(*roles, reason=reason)
        return roles

    def role_check(self, guild, roles):
        """Сможет ли бот выдать/снять эти роли; нет — RoleError, пока ничего не тронуто."""
        high = [r.name for r in roles if r.managed or r >= guild.me.top_role]
        if high:
            raise RoleError(f"роль «{high[0]}» боту не подчиняется — подними роль бота выше неё в настройках сервера")

    def auto_role(self, guild, role):
        """Можно ли боту самому выдать роль (отпуск, гость, эфир, уведомления): роль с властью — никогда."""
        if layout.gives_power(self.db, guild, role):
            log.warning("«%s»: роль «%s» даёт власть над сервером или семьёй — сам не выдаю", guild.name, role.name)
            return False
        return True

    async def set_rank(self, member, key, by, reason=None, silent=False):
        """Сменить ранг: сначала выдаём новую роль, потом снимаем старые — при сбое человек остаётся в семье.
        Не вышло — RoleError (ничего не тронуто) или ошибка Discord; журнала, ЛС и события тогда нет."""
        member = fresh(member)
        g, name = member.guild, config.BASE_RANKS.get(key, key)
        role = self.role(g, key)
        if role is None:
            raise RoleError(f"у семьи нет роли «{name}» — назначь её: сайт → «Роли» или `/семья роли`")
        keep = {role.id} | {r.id for r in self.key_roles(member, [key])}  # одна роль может стоять у двух рангов — свою не снимаем
        remove = [r for r in self.key_roles(member, [k for k in config.BASE_RANKS if k != key] + ["guest"])
                  if r.id not in keep]
        new = [role] if role not in member.roles else []
        if new and not layout.may_give(self.db, g, by, role):
            raise RoleError(f"роль «{role.name}» даёт власть над сервером или семьёй — выдать её может владелец сервера "
                            "или администратор. Проверь привязку: сайт → «Роли»")
        self.role_check(g, new + remove)
        if new:
            await member.add_roles(role, reason=reason)
        if remove:
            await member.remove_roles(*remove, reason=reason)
        if not silent:
            await self.log(g, f"🔁 {member.mention} → **{name}** ({by.mention if by else 'бот'})"
                              f"{' · ' + reason if reason else ''}", "hrlog", 0x1E88E5)
            await safe_dm(member, f"🔁 Твой ранг в семье {config.FAMILY} изменён: **{name}**")
        self.emit(g, "rank", member=member, rank=key, by=by)

    async def expel(self, member, by, reason):
        member = fresh(member)
        g = member.guild
        roles = self.key_roles(member, config.FAMILY_RANKS + ["vacation"])
        self.role_check(g, roles)
        if roles:
            await member.remove_roles(*roles, reason=reason)
        guest, note = self.role(g, "guest"), ""
        if guest and not self.auto_role(g, guest):
            note = f"\n⚠️ Роль «{guest.name}» не выдана: она даёт власть над сервером или семьёй"
        elif guest:
            try:
                await member.add_roles(guest)
            except discord.HTTPException as e:  # из семьи уже исключён — доводим до журнала и события
                log.warning("Исключение: роль гостя не выдана — %s", e)
                note = f"\n⚠️ Роль «{guest.name}» выдать не вышло: {role_why(e)}"
        await self.log(g, f"🚪 {member.mention} исключён из семьи ({by.mention if by else 'бот'}): {reason}{note}",
                       "hrlog", config.RED)
        await safe_dm(member, f"🚪 Ты исключён из семьи {config.FAMILY}. Причина: {keep(self.db, g.id, reason)}")
        self.emit(g, "expelled", member=member, by=by, reason=reason)

    async def give_warn(self, guild, member, moderator, reason, trace=None):
        """Выговор: запись в базе — главное, карточка и сообщения — потом и по отдельности (не ушли — выговор всё равно выдан).
        trace — словарь: сюда кладём id записи. → Warned: сколько активных выговоров, .note — куда написать не вышло."""
        trace = {} if trace is None else trace
        trace["id"] = self.db.q("INSERT INTO warns(guild_id, user_id, moderator_id, reason, created_at) VALUES(?,?,?,?,?)",
                                guild.id, member.id, moderator.id, reason, now_iso()).lastrowid
        livepanel.touch(self, guild, "ch_warns")
        n = self.db.one("SELECT COUNT(*) n FROM warns WHERE guild_id=? AND user_id=? AND active=1", guild.id, member.id)["n"]
        lim = self.num(guild, "warn_limit")
        e = self.embed(f"⚖️ Выговор ({n}/{lim})",
                       f"**Кому:** {member.mention}\n**Выдал:** {moderator.mention}\n**Причина:** {keep(self.db, guild.id, reason)}",
                       config.RED, guild)
        c, failed = self.ch(guild, "warns"), []
        if c:
            try:
                await c.send(embed=e)
            except livepanel.NET as ex:
                log.warning("Выговор записан, но канал его не увидел: %s", ex)
                failed.append(c.mention)
        await safe_dm(member, f"⚖️ Ты получил выговор в семье {config.FAMILY} ({n}/{lim}).\nПричина: {keep(self.db, guild.id, reason)}")
        if n >= lim:
            council = self.ch(guild, "council_chat")
            if council:
                try:
                    from cogs.staff import limit_view  # кнопки решения: исключить · дать шанс · снять выговор
                    view = limit_view(member.id)
                except Exception:  # noqa: BLE001 — без кнопок сообщение всё равно нужно
                    view = discord.utils.MISSING
                try:
                    await council.send(f"🚨 У {member.mention} **{n} активных выговора** (лимит {lim}). Решите:",
                                       view=view)
                except livepanel.NET as ex:
                    log.warning("Лимит выговоров: совету написать не вышло — %s", ex)
                    failed.append(council.mention)
        out = Warned(n)
        if failed:
            out.note = f" ⚠️ Выговор записан, но в {' и '.join(failed)} написать не смог — проверь права бота."
        return out

    def blacklist_find(self, guild, discord_id=None, static=None, nick=None):
        """Активная запись ЧС по Discord ID, Static ID или нику."""
        rows = self.db.all("SELECT * FROM blacklist WHERE guild_id=? AND active=1", guild_id_of(guild))
        n = norm_nick(nick) if nick else None
        t = now()
        rows = [r for r in rows if not (r["until"] and parse_dt(r["until"]) < t)]
        # своя запись — раньше чужой с таким же Static ID или ником
        if own := next((r for r in rows if discord_id and r["discord_id"] and int(r["discord_id"]) == int(discord_id)), None):
            return own
        for r in rows:
            if static and r["static_id"] and str(r["static_id"]).strip() == str(static).strip():
                return r
            if n and r["nick"] and norm_nick(r["nick"]) == n:
                return r
        return None


def norm_nick(s):
    return "".join(ch for ch in (s or "").lower().replace("ё", "е") if ch.isalnum())
