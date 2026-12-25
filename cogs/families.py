# -*- coding: utf-8 -*-
"""Несколько семей на одном боте.
• Бота добавили на новый сервер → приветствие владельцу (в ЛС и в системный канал) с кнопкой «Подключить семью».
/семья подключить — владелец сервера включает полный функционал семьи (данные у каждой семьи свои).
/семья профиль    — название семьи, родительный падеж, игровой сервер, титул для пиара.
/семья роли       — привязать УЖЕ существующие роли сервера к ролям бота (бот подсказывает по названиям);
                    привязанные роли /настройка не пересоздаёт и их права не трогает.
/семья проверка   — всё, что мешает боту работать, одним экраном + кнопки «исправить» (core/health.py).
/семья экспорт    — настройки семьи файлом (без ключей и ID этого сервера); /семья импорт — загрузить их
                    (переезд на новый сервер, готовая настройка от другой семьи; core/portable.py).
/семья отключить  — выключить (данные не удаляются, можно подключить обратно)."""
import logging
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

import io

from core import config, health, layout, portable, projects
from core.family import FIELDS

log = logging.getLogger("family-bot.families")

# подсказки: какие названия ролей на чужом сервере похожи на роль бота
HINTS = {
    "leader": ["глава", "лидер", "босс", "основатель", "leader", "owner"],
    "deputy": ["зам", "deputy"],
    "council": ["совет", "council"],
    "hr_head": ["кадр"],
    "treasurer": ["казн", "финанс", "бухгалт"],
    "diplomat": ["диплом"],
    "recruiter": ["рекрут", "набор", "recruit"],
    "events": ["организ", "мероприят", "ивент", "event"],
    "mentor": ["настав", "mentor"],
    "senior": ["старш", "senior"],
    "member": ["член семьи", "участник", "состав", "member"],
    "newbie": ["нович", "новен", "испыт", "newbie"],
    "vacation": ["отпуск"],
    "friend": ["друг", "друз", "friend"],
    "guest": ["гост", "guest"],
    "live": ["эфир", "стрим", "live"],
}
# подсказка — это начало слова; а эти — слово целиком: «Замужем», «Главарь квеста», «Советник по моде» — не руководство
WHOLE = {"зам": r"зам(ы|глав\w*|ест\w*)?$", "глава": r"глава( семьи)?$", "совет": r"совет(а|ы)?( семьи)?$"}
MAP_KEYS = [k for k, *_ in config.ROLES if not k.startswith("n_")]  # роли-уведомления привязывать незачем
PAGE = 4


def _clean(s, n):
    return " ".join(str(s or "").split())[:n]


def suggest(guild, key, taken):
    """Существующая роль сервера, похожая на роль бота key (или None)."""
    start = re.compile("|".join(WHOLE.get(w, w) for w in HINTS.get(key, [])) or r"(?!)")
    for r in sorted(guild.roles, key=lambda r: -r.position):
        if r.is_default() or r.managed or r.id in taken:
            continue
        if any(start.match(w) for w in re.findall(r"[a-zа-я]+(?: семьи)?", (r.name or "").lower().replace("ё", "е"))):
            return r
    return None


def can_manage(bot, inter):
    return inter.user.id == inter.guild.owner_id or bot.has(inter.user, ["leader", "deputy"])


def server_owner(inter):
    return inter.guild is not None and inter.user.id == inter.guild.owner_id


# ─────────────── профиль ───────────────
class ProfileModal(discord.ui.Modal, title="Профиль семьи"):
    def __init__(self, bot, guild):
        super().__init__()
        self.bot, self.guild = bot, guild
        p = bot.family(guild)
        self.inputs = {}
        for key, (label, _default) in FIELDS.items():
            ti = discord.ui.TextInput(label=label, default=p[key], max_length=40, required=True)
            self.inputs[key] = ti
            self.add_item(ti)

    async def on_submit(self, inter: discord.Interaction):
        vals = {k: _clean(ti.value, 40) for k, ti in self.inputs.items()}
        if not all(vals.values()):
            return await inter.response.send_message("❌ Все поля обязательны.", ephemeral=True)
        for k, v in vals.items():
            self.bot.db.gset(self.guild, f"family:{k}", v)
        from core import projects
        p = projects.info(self.bot.db, self.guild.id)
        forum = "" if projects.forum_ok(self.bot.db, self.guild.id) else f"\nℹ️ {projects.why_no_forum(self.bot.db, self.guild.id)}"
        await inter.response.send_message(
            f"✅ Профиль сохранён: семья **{vals['name']}** (семья {vals['gen']}), проект **{p['name']}**, сервер "
            f"**{vals['server']}**, титул «{vals['title']}».{forum}\nДальше: `/семья роли` (если роли уже есть) → "
            "`/настройка`.", ephemeral=True)
        from cogs.control import refresh_brand
        self.bot.spawn(refresh_brand(self.bot, self.guild), name="profile-refresh")


# ─────────────── проверка («здоровье» семьи) ───────────────
FIXES = {"wizard": "🧙 Мастер настройки", "profile": "📝 Профиль", "roles": "🎭 Роли", "build": "🏗 Собрать сервер",
         "ai": "🔑 Ключ ИИ"}


def health_embed(bot, guild, items):
    e = discord.Embed(title=f"🩺 Проверка — {health.summary(items)}", description=health.render(items),
                      color=0xE53935 if any(i.level == health.BAD for i in items) else
                      0xFDD835 if any(i.level == health.WARN for i in items) else 0x43A047)
    e.set_footer(text="Кнопки ниже исправляют то, что можно исправить отсюда. Остальное — подсказка в строке.")
    return e


class HealthView(discord.ui.View):
    def __init__(self, bot, guild, items):
        super().__init__(timeout=600)
        self.bot = bot
        need = [f for f in FIXES if any(i.fix == f for i in items)]
        for f in need[:4]:
            b = discord.ui.Button(label=FIXES[f], style=discord.ButtonStyle.primary)
            b.callback = self.make(f)
            self.add_item(b)
        again = discord.ui.Button(label="🔄 Проверить снова", style=discord.ButtonStyle.secondary)
        again.callback = self.again
        self.add_item(again)

    async def interaction_check(self, inter):
        if can_manage(self.bot, inter):
            return True
        await inter.response.send_message("⛔ Только для Главы, заместителя или владельца сервера.", ephemeral=True)
        return False

    async def again(self, inter):
        items = health.check(self.bot, inter.guild)
        await inter.response.edit_message(embed=health_embed(self.bot, inter.guild, items),
                                          view=HealthView(self.bot, inter.guild, items))

    def make(self, fix):
        async def run(inter):
            bot, g = self.bot, inter.guild
            if fix == "profile":
                return await inter.response.send_modal(ProfileModal(bot, g))
            if fix == "roles":
                return await inter.response.send_message(render_map(bot, g), view=RoleMapView(bot, g), ephemeral=True,
                                                         allowed_mentions=discord.AllowedMentions.none())
            if fix == "ai":
                from cogs.control import KeyModal
                return await inter.response.send_modal(KeyModal(bot))
            setup = bot.get_cog("ServerSetup")
            if not setup:
                return await inter.response.send_message("Модуль сборки сервера не загружен.", ephemeral=True)
            if fix == "build":
                if not inter.user.guild_permissions.administrator:
                    return await inter.response.send_message("⛔ Собрать сервер может только администратор.",
                                                             ephemeral=True)
                return await setup.build(inter)
            return await setup.open_wizard(inter)
        return run


# ─────────────── импорт настроек ───────────────
class ImportConfirm(discord.ui.View):
    def __init__(self, bot, user_id, data):
        super().__init__(timeout=300)
        self.bot, self.user_id, self.data = bot, user_id, data

    async def interaction_check(self, inter):
        return inter.user.id == self.user_id

    @discord.ui.button(label="Применить", style=discord.ButtonStyle.danger, emoji="📥")
    async def yes(self, inter: discord.Interaction, _):
        self.stop()
        n = portable.apply(self.bot.db, inter.guild, self.data)
        bad = n.bad
        log.warning("Импорт настроек семьи «%s»: %d ключей (%s), не взято: %s", inter.guild.name, n, inter.user, bad)
        skipped = ("\n⚠️ Не взял: " + "; ".join(bad[:12]) + (f" и ещё {len(bad) - 12}" if len(bad) > 12 else "")) if bad else ""
        look = " Прежнее оформление вернёт сайт → «Оформление» → «Вернуть прошлый»." if n.look else ""
        await inter.response.edit_message(content=f"✅ Применено настроек: **{n}**.{look} Панели обновляю. Проверить, всё ли "
                                                  f"на месте: `/семья проверка`.{skipped}"[:1990], view=None)
        try:
            from cogs.control import refresh_after_settings
            await refresh_after_settings(self.bot, inter.guild)
        except Exception:  # noqa: BLE001 — настройки уже записаны, панели обновятся при следующей сборке
            log.exception("Импорт настроек: панели не обновились")

    @discord.ui.button(label="Отмена", style=discord.ButtonStyle.secondary)
    async def no(self, inter: discord.Interaction, _):
        self.stop()
        await inter.response.edit_message(content="Отменил — ничего не менял.", view=None)


# ─────────────── привязка ролей ───────────────
class RoleMapSelect(discord.ui.RoleSelect):
    def __init__(self, bot, guild, key):
        self.bot, self.key = bot, key
        rid = bot.db.gget(guild, f"role:{key}") if bot.db.gget(guild, f"rolemap:{key}") else None
        cur = guild.get_role(int(rid)) if rid else None
        super().__init__(placeholder=f"{config.ROLE_NAMES[key]} — какая роль у вас?"[:150], min_values=0, max_values=1,
                         default_values=[discord.Object(cur.id, type=discord.Role)] if cur else [])

    async def callback(self, inter: discord.Interaction):
        if not can_manage(self.bot, inter):
            return await inter.response.send_message("⛔ Только для владельца, Главы или заместителя.", ephemeral=True)
        db, g = self.bot.db, inter.guild
        if self.key == "leader" and not server_owner(inter):
            return await inter.response.send_message(
                "⛔ Роль «Глава семьи» назначает, меняет и снимает только владелец сервера. Остальные роли — можно.",
                ephemeral=True)
        if self.values:
            role = self.values[0]
            if role.managed or role.is_default():
                return await inter.response.send_message("❌ Эту роль привязать нельзя (служебная).", ephemeral=True)
            if why := layout.bind_refusal(db, g, inter.user, role, self.key):
                return await inter.response.send_message(f"⛔ Не привязал: {why}.", ephemeral=True)
            layout.bind_role(db, g, self.key, role.id)
            msg = f"✅ {config.ROLE_NAMES[self.key]} → {role.mention}"
        else:
            layout.unbind_role(db, g, self.key)
            msg = f"↩️ {config.ROLE_NAMES[self.key]}: привязка снята — `/настройка` создаст свою роль"
        await inter.response.send_message(msg, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class RoleMapView(discord.ui.View):
    def __init__(self, bot, guild, page=0):
        super().__init__(timeout=600)
        self.bot, self.guild, self.page = bot, guild, page
        pages = (len(MAP_KEYS) + PAGE - 1) // PAGE
        for key in MAP_KEYS[page * PAGE:(page + 1) * PAGE]:
            self.add_item(RoleMapSelect(bot, guild, key))
        prev = discord.ui.Button(label="◀", style=discord.ButtonStyle.secondary, disabled=page == 0, row=4)
        nxt = discord.ui.Button(label=f"▶ {page + 1}/{pages}", style=discord.ButtonStyle.secondary,
                                disabled=page >= pages - 1, row=4)
        auto = discord.ui.Button(label="Применить подсказки", emoji="✨", style=discord.ButtonStyle.primary, row=4)
        prev.callback = self._go(page - 1)
        nxt.callback = self._go(page + 1)
        auto.callback = self._auto
        for b in (prev, nxt, auto):
            self.add_item(b)

    def _go(self, page):
        async def cb(inter: discord.Interaction):
            await inter.response.edit_message(content=render_map(self.bot, inter.guild, page),
                                              view=RoleMapView(self.bot, inter.guild, page),
                                              allowed_mentions=discord.AllowedMentions.none())
        return cb

    async def _auto(self, inter: discord.Interaction):
        if not can_manage(self.bot, inter):
            return await inter.response.send_message("⛔ Только для владельца, Главы или заместителя.", ephemeral=True)
        g, db = inter.guild, self.bot.db
        n = 0
        for key, role in suggestions(self.bot, g).items():
            if key == "leader" and not server_owner(inter):
                continue  # Главу назначает только владелец сервера
            if layout.bind_refusal(db, g, inter.user, role, key):
                continue  # у роли больше власти, чем у нажавшего
            layout.bind_role(db, g, key, role.id)
            n += 1
        await inter.response.edit_message(content=render_map(self.bot, g, self.page) + f"\n\n✨ Привязано по подсказкам: {n}",
                                          view=RoleMapView(self.bot, g, self.page),
                                          allowed_mentions=discord.AllowedMentions.none())


def mapped(bot, guild):
    out = {}
    for key in MAP_KEYS:
        if bot.db.gget(guild, f"rolemap:{key}"):
            r = guild.get_role(int(bot.db.gget(guild, f"role:{key}") or 0))
            if r:
                out[key] = r
    return out


def suggestions(bot, guild):
    """Подсказки для ещё не привязанных ролей. Роль, которую бот создал сам, рабочая: замену ей не предлагаем."""
    have = mapped(bot, guild)
    for key in MAP_KEYS:
        rid = str(bot.db.gget(guild, f"role:{key}") or "")
        r = guild.get_role(int(rid)) if rid.isdigit() and not layout.role_off(bot.db, guild, key) else None
        if r and key not in have:
            have[key] = r
    taken = {r.id for r in have.values()}
    out = {}
    for key in MAP_KEYS:
        if key in have:
            continue
        r = suggest(guild, key, taken)
        if r:
            out[key] = r
            taken.add(r.id)
    return out


def render_map(bot, guild, page=0):
    have, sug = mapped(bot, guild), suggestions(bot, guild)
    lines = ["**🎭 Привязка ролей** — если на сервере уже есть свои роли, укажи, какая чему соответствует.",
             "Непривязанные роли `/настройка` создаст сама. Права привязанных ролей бот не меняет.", ""]
    for key in MAP_KEYS:
        if key in have:
            lines.append(f"✅ {config.ROLE_NAMES[key]} → {have[key].mention}")
        elif key in sug:
            lines.append(f"💡 {config.ROLE_NAMES[key]} → похоже на {sug[key].mention}")
    if len(lines) == 3:
        lines.append("Пока ничего не привязано и подсказок нет — `/настройка` создаст все роли сама.")
    return "\n".join(lines)[:1900]


# ─────────────── подключение ───────────────
class FamilyDecision(discord.ui.DynamicItem[discord.ui.Button], template=r"fam:(?P<a>ok|no):(?P<g>\d+)"):
    """Владелец бота разрешает или нет подключить семью на новом сервере."""

    def __init__(self, a, gid):
        super().__init__(discord.ui.Button(label="Разрешить" if a == "ok" else "Отказать",
                                           emoji="✅" if a == "ok" else "✖️",
                                           style=discord.ButtonStyle.success if a == "ok" else discord.ButtonStyle.danger,
                                           custom_id=f"fam:{a}:{gid}"))
        self.a, self.gid = a, gid

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], int(match["g"]))

    async def callback(self, inter: discord.Interaction):
        await inter.client.get_cog("Families").decide(inter, self.a == "ok", self.gid)



class ConnectButton(discord.ui.DynamicItem[discord.ui.Button], template=r"fam:connect"):
    def __init__(self):
        super().__init__(discord.ui.Button(label="Подключить семью", emoji="🏠", style=discord.ButtonStyle.success,
                                           custom_id="fam:connect"))

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls()

    async def callback(self, inter: discord.Interaction):
        if not inter.guild:
            return await inter.response.send_message("Нажми эту кнопку на своём сервере, а не в ЛС: "
                                                     "или просто введи там `/семья подключить`.", ephemeral=True)
        await inter.client.get_cog("Families").connect(inter)


class Families(commands.Cog):
    group = app_commands.Group(name="семья", description="Подключение семьи к боту и её профиль",
                               default_permissions=discord.Permissions(manage_guild=True), guild_only=True)

    def __init__(self, bot):
        self.bot = bot

    # ---------- первая встреча ----------
    # ---------- команды на серверах, где семья не подключена: только /семья ----------
    async def sync_foreign(self, guild):
        if self.bot.is_family(guild):
            return
        cmd = self.bot.tree.get_command("семья")
        if not cmd:
            return
        self.bot.tree.clear_commands(guild=guild)
        self.bot.tree.add_command(cmd, guild=guild)
        try:
            await self.bot.tree.sync(guild=guild)
        except discord.HTTPException as e:
            log.warning("Команды на «%s»: %s", guild.name, e)

    @commands.Cog.listener()
    async def on_ready(self):
        for g in self.bot.guilds:
            if not self.bot.is_family(g):
                await self.sync_foreign(g)
            else:
                await self.ask_project(g)

    async def ask_project(self, g):
        """Один раз: проект в профиле больше не считается «Россией Онлайн» — семья должна знать, куда делись законы."""
        db = self.bot.db
        if db.gget(g, "project:asked"):
            return
        raw = projects.lost_ro(db, g.id)
        if raw:
            ch = self.bot.ch(g, "botcmd") or self.bot.ch(g, "logs")
            text = (f"🎮 В профиле семьи записан проект «{discord.utils.escape_markdown(raw[:40])}». Я понимаю его как "
                    "другой проект, а не «Россия Онлайн»: общие правила и законы «России Онлайн» юристу не видны, "
                    "проверка форума выключена.\nЕсли вы играете на «Россия Онлайн» — впишите это название целиком: "
                    "`/семья профиль`. Если проект другой — всё верно, ничего делать не нужно.")
            try:
                if ch is None:
                    raise LookupError("нет канала бот-команд")
                await ch.send(text, allowed_mentions=discord.AllowedMentions.none())
            except (discord.HTTPException, LookupError) as e:
                log.warning("«%s»: не спросил про проект «%s» — %s", g.name, raw, e)
                return  # спросим при следующем запуске
        db.gset(g, "project:asked", 1)

    @commands.Cog.listener()
    async def on_guild_join(self, guild):
        if self.bot.is_family(guild):
            return
        await self.sync_foreign(guild)
        e = discord.Embed(
            title="🎩 Швейцар на месте",
            description=(f"Привет, **{guild.name}**! Я бот для RP-семей «России Онлайн»: заявки с экзаменом, наставники, "
                         "ЧС, рынок, дипломатия, летопись, музыка, голосовой помощник и ИИ-юрист.\n\n"
                         "**Как запустить (владелец сервера):**\n"
                         "🚀 Проще всего — на сайте: кнопка «Настроить на сайте» ниже. Там всё по шагам, с подсказками "
                         "ИИ, без команд.\n\nИли в Discord:\n"
                         "1. Нажми «Подключить семью» ниже (или `/семья подключить`).\n"
                         "2. `/настройка` — мастер проведёт по шагам: профиль семьи, привязка своих ролей и каналов "
                         "(чтобы бот не плодил дубли), модули, бесплатный ключ ИИ и сборка сервера.\n"
                         "3. `/помощь` — что умеет бот; `/панель` — кнопки руководства.\n\n"
                         "Перетащи роль бота повыше в списке ролей — иначе он не сможет выдавать роли."),
            color=config.COLOR)
        v = discord.ui.View(timeout=None)
        v.add_item(ConnectButton())
        web = self.bot.get_cog("Web")
        site = web.base_url() + f"/setup/{guild.id}" if web and getattr(web, "started", False) else None
        if site:
            v.add_item(discord.ui.Button(label="Настроить на сайте", emoji="🚀", url=site))
        ch = guild.system_channel
        if not ch or not ch.permissions_for(guild.me).send_messages:
            ch = next((c for c in guild.text_channels if c.permissions_for(guild.me).send_messages), None)
        if ch:
            try:
                await ch.send(embed=e, view=v)
            except discord.HTTPException:
                pass
        owner = guild.owner
        if owner is None:
            try:
                owner = await self.bot.fetch_user(guild.owner_id)
            except discord.HTTPException:
                owner = None
        if owner:
            try:  # в ЛС кнопки «Подключить семью» нет — свой текст; ссылка обычная: письмо могут открыть и через неделю
                ov = discord.ui.View()
                if site:
                    ov.add_item(discord.ui.Button(label="Настроить на сайте", emoji="🚀", url=site))
                how = ("Проще всего — кнопкой ниже: войдёшь через Discord и пройдёшь по шагам, с подсказками ИИ. Или на самом "
                       if site else "Напиши на самом ")
                await owner.send(f"🎩 Меня добавили на твой сервер **{guild.name}**. Пока я там ничего не меняю — сначала подключи "
                                 f"семью.\n{how}сервере: `/семья подключить`, потом `/настройка` — мастер проведёт дальше.\n"
                                 "Перетащи роль бота повыше в списке ролей — иначе он не сможет выдавать роли.", view=ov)
            except discord.HTTPException:
                pass

    async def connect(self, inter: discord.Interaction):
        g, bot = inter.guild, self.bot
        if bot.is_family(g):
            return await inter.response.send_message(
                "✅ Семья на этом сервере уже подключена. Дальше: `/семья профиль`, `/семья роли`, `/настройка`.",
                ephemeral=True)
        if inter.user.id != g.owner_id:
            return await inter.response.send_message("⛔ Подключить семью может только владелец сервера.", ephemeral=True)
        if g.id != bot.home_id and not self.auto_approve(g):
            # ручной режим (или семью отключал владелец бота) — сначала одобряет он, даже если его сервера бот сейчас не видит
            return await self.request_approval(inter, bot.get_guild(bot.home_id) if bot.home_id else None)
        await inter.response.defer(ephemeral=True, thinking=True)
        await self.enable_family(g, inter.user)
        sug = suggestions(bot, g)
        hint = (f"\n\n💡 Вижу на сервере похожие роли ({len(sug)}) — привяжи их в `/настройка` → «Роли», чтобы не было "
                f"дублей." if sug else "")
        await inter.followup.send(
            "🎉 Семья подключена! Дальше — `/настройка`: мастер проведёт по шагам (профиль семьи, свои роли и каналы, "
            "модули, ключ ИИ, сборка сервера).\n"
            "Перетащи роль бота повыше в списке ролей сервера." + hint, ephemeral=True)

    # ---------- одобрение новой семьи владельцем бота ----------
    def auto_approve(self, g):
        """Подключать сразу, без заявки? По умолчанию — да (`fam:manual`=1 у владельца бота — только по заявке);
        семью, которую владелец бота отклонил или отключил (`family:denied`), — только по заявке. Одобряем молча."""
        db = self.bot.db
        if db.gget(g, "family:approved"):
            return True
        if db.get("fam:manual") == "1" or db.gget(g, "family:denied"):
            return False
        db.gset(g, "family:approved", 1)
        log.info("Семья «%s» (%s) подключена автоматически", g.name, g.id)
        return True

    async def request_approval(self, inter, home):
        g, bot = inter.guild, self.bot
        last = bot.db.gget(g, "family:requested")
        if last and last.isdigit() and time.time() - int(last) < 86400:
            return await inter.response.send_message("⏳ Заявка уже у владельца бота — как только он ответит, я напишу "
                                                     "тебе в ЛС и сюда.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        if home is None:  # некуда написать, но заявка видна владельцу бота на сайте
            bot.db.gset(g, "family:requested", int(time.time()))
            return await inter.followup.send("⏳ Заявка сохранена и ждёт решения владельца бота — он увидит её на сайте.", ephemeral=True)
        if not await self.send_request(g, inter.user, home):
            bot.db.gdel(g, "family:requested")  # можно повторить, не дожидаясь суток
            return await inter.followup.send("⏳ Не смог достучаться до владельца бота. Напиши ему сам — пусть "
                                             "откроет ЛС; потом снова `/семья подключить`.", ephemeral=True)
        await inter.followup.send("📨 Заявка отправлена владельцу бота. Как только он разрешит — я напишу тебе в ЛС, "
                                  "и можно будет запускать `/настройка`.", ephemeral=True)

    async def send_request(self, g, user, home, via=""):
        """Заявка владельцу бота (бот-команды домашнего + ЛС владельцу) с кнопками. False — некуда доставить."""
        bot = self.bot
        bot.db.gset(g, "family:requested", int(time.time()))
        e = discord.Embed(title="🏠 Новая семья просит подключить бота",
                          description=f"Сервер **{g.name}** (`{g.id}`) · участников: {g.member_count}\n"
                                      f"Владелец: {user} (`{user.id}`){via}\n\n"
                                      "Разрешить — у семьи заработает полный функционал (данные отдельные, ИИ — на "
                                      "её ключах). Отказать — бот на сервере работать не будет. Решить можно и на "
                                      "сайте: раздел «Бот».",
                          color=config.COLOR)
        if g.icon:
            e.set_thumbnail(url=g.icon.url)
        sent, copies = False, []
        for target in (bot.ch(home, "botcmd"), home.owner) if home else ():
            if not target:
                continue
            v = discord.ui.View(timeout=None)
            v.add_item(FamilyDecision("ok", g.id))
            v.add_item(FamilyDecision("no", g.id))
            try:
                m = await target.send(embed=e, view=v)
                copies.append(f"{m.channel.id}:{m.id}")
                sent = True
            except discord.HTTPException:
                pass
        bot.db.gset(g, "family:reqmsg", ",".join(copies))
        if not sent:  # некуда спросить — одобрять сами не будем (иначе одобрение можно обойти), ждём
            log.error("Заявку семьи «%s» (%s) некуда доставить: ни канала бот-команд, ни ЛС владельца домашнего "
                      "сервера", g.name, g.id)
        return sent

    async def site_connect(self, g, user):
        """Подключение с сайта (владелец сервера). → "ok" подключена · "sent" заявка ушла · "pending" уже ждёт ·
        "fail" не смог доставить заявку."""
        bot = self.bot
        if bot.is_family(g):
            return "ok"
        home = bot.get_guild(bot.home_id) if bot.home_id else None
        if g.id != bot.home_id and not self.auto_approve(g):
            last = bot.db.gget(g, "family:requested")
            if last and str(last).isdigit() and time.time() - int(last) < 86400:
                return "pending"
            if await self.send_request(g, user, home, via=" · заявка с сайта"):
                return "sent"
            return "fail"  # в Discord не доставили, но заявка видна владельцу бота на сайте (раздел «Бот»)
        await self.enable_family(g, user)
        return "ok"

    async def resolve(self, g, ok, by):
        """Решение по заявке (кнопка в Discord или сайт): включить семью / отказать и сообщить владельцу сервера."""
        bot = self.bot
        bot.db.gdel(g, "family:requested")  # решено — заявки больше нет: иначе после отключения её «ждали» бы вечно
        await self.close_requests(g, f"{'✅ Разрешено' if ok else '❌ Отказано'} — {getattr(by, 'mention', by)}")
        owner = g.owner or await self._fetch(g.owner_id)
        if ok:
            bot.db.gset(g, "family:approved", 1)
            bot.db.gdel(g, "family:denied")
            await self.enable_family(g, owner)
            text = (f"🎉 Владелец бота разрешил подключить семью на сервере **{g.name}**! Дальше — сайт бота: "
                    "«Настроить сервер» проведёт по шагам (или `/настройка` в Discord).")
        else:
            bot.db.gset(g, "family:denied", 1)  # повторно — снова через заявку
            text = f"😔 Владелец бота не разрешил подключить семью на сервере **{g.name}**."
        log.warning("Заявка семьи «%s»: %s (%s)", g.name, "одобрена" if ok else "отклонена", by)
        if owner:
            try:
                await owner.send(text)
            except discord.HTTPException:
                pass
        ch = g.system_channel
        if ch and ch.permissions_for(g.me).send_messages:
            try:
                await ch.send(text)
            except discord.HTTPException:
                pass

    async def close_requests(self, g, text):
        """Заявка ушла двумя сообщениями (бот-команды и ЛС) — после решения гасим обе, чтобы по второй не решили иначе."""
        bot = self.bot
        raw = str(bot.db.gget(g, "family:reqmsg") or "")
        bot.db.gdel(g, "family:reqmsg")
        for pair in filter(None, raw.split(",")):
            try:
                cid, mid = (int(x) for x in pair.split(":"))
                ch = bot.get_channel(cid) or await bot.fetch_channel(cid)
                await ch.get_partial_message(mid).edit(content=text, view=None)
            except (ValueError, discord.HTTPException) as e:
                log.info("Заявка «%s»: сообщение не поправил — %s", g.name, str(e)[:100])

    async def shut(self, g):
        """Семья отключена (сама или владельцем бота) — бот на её сервере прекращает всё сразу: события ему больше не приходят, и
        слушатель войса не узнал бы даже о том, что все вышли. Протокол собрания закрывается с отчётом."""
        bot = self.bot
        jv, music, apps, web = (bot.get_cog(n) for n in ("Jarvis", "Music", "Applications", "Web"))
        if web:
            ear = web.ears.get(g.id)
            if ear:
                ear.on = False
        try:
            if jv:
                await jv.stop(g, "семью отключили от бота")
            if music:
                music.hold.pop(g.id, None)
                p, vc = music.player(g), music.vc(g)
                p.reset()
                if vc:
                    vc.stop()
                    await vc.disconnect(force=True)
        except Exception:  # noqa: BLE001 — голос не закрылся: семью всё равно отключаем
            log.exception("Отключение «%s»: войс", g.name)
        for key in [k for k in (apps.sessions if apps else {}) if k[0] == g.id]:
            apps.sessions.pop(key, None)
        for key in [k for k in bot.voice_sessions if k[0] == g.id]:
            m = g.get_member(key[1])
            act = bot.get_cog("Activity")
            if act and m:
                act.flush(m)
            bot.voice_sessions.pop(key, None)
        bot.set_family(g, False)
        bot._synced_ids.discard(g.id)
        try:
            await self.sync_foreign(g)
        except discord.HTTPException:
            pass

    async def revoke(self, g, by):
        """Владелец бота отключает семью (сайт, раздел «Бот»): данные сохраняются, повторное подключение — по заявке."""
        bot = self.bot
        if bot.is_home(g):
            return False
        bot.db.gdel(g, "family:approved")
        bot.db.gdel(g, "family:requested")
        bot.db.gset(g, "family:denied", 1)
        await self.shut(g)
        log.warning("Семья «%s» (%s) отключена владельцем бота (%s)", g.name, g.id, by)
        return True

    def pending(self):
        """Серверы с заявкой на подключение (для сайта)."""
        out = []
        for g in self.bot.guilds:
            if self.bot.is_family(g):
                continue
            if self.bot.db.gget(g, "family:requested"):
                out.append(g)
        return out

    async def decide(self, inter, ok, gid):
        bot = self.bot
        home = bot.get_guild(bot.home_id) if bot.home_id else None
        m = home.get_member(inter.user.id) if home else None
        if not m or not (m.id == home.owner_id or bot.has(m, ["leader", "deputy"])):
            return await inter.response.send_message("⛔ Решает владелец бота (Глава или заместитель домашнего сервера).",
                                                     ephemeral=True)
        g = bot.get_guild(gid)
        if not g:
            return await inter.response.edit_message(content="Бота уже убрали с этого сервера.", view=None)
        if bot.is_family(g):
            return await inter.response.edit_message(content=f"✅ Семья «{g.name}» уже подключена." + (
                "" if ok else " Чтобы её отключить: сайт бота → «Бот» → карточка семьи → «🚫 Отключить»."), view=None)
        if bot.db.gget(g, "family:denied") and not bot.db.gget(g, "family:requested") and not ok:
            return await inter.response.edit_message(content=f"❌ По семье «{g.name}» уже отказано.", view=None)
        await inter.response.edit_message(content=f"{'✅ Разрешено' if ok else '❌ Отказано'} — {inter.user.mention}",
                                          view=None)
        await self.resolve(g, ok, inter.user)

    async def _fetch(self, uid):
        try:
            return await self.bot.fetch_user(uid)
        except discord.HTTPException:
            return None

    async def enable_family(self, g, who):
        bot = self.bot
        bot.db.gdel(g, "family:requested")
        bot.set_family(g, True)
        if not bot.is_home(g) and not bot.db.gget(g, "family:name"):
            # пока профиль не заполнен, чужая семья не должна везде зваться «Ульяновы» — берём имя сервера
            nm = (g.name or "").strip()[:40]
            if nm:
                bot.db.gset(g, "family:name", nm)
                bot.db.gset(g, "family:gen", nm)
                bot.db.gset(g, "family:title", nm)
        try:
            await bot.sync_commands(g)
        except discord.HTTPException as e:
            log.warning("Семья «%s»: команды не зарегистрировались: %s", g.name, e)
        log.warning("Подключена семья на сервере «%s» (%s), владелец %s", g.name, g.id, who)
        home = bot.get_guild(bot.home_id) if bot.home_id else None
        if home and home.id != g.id:
            await bot.log(home, f"🏠 Бота подключила новая семья: сервер **{g.name}** (`{g.id}`), владелец {who}.")

    # ---------- команды ----------
    @group.command(name="подключить", description="Включить бота для семьи на этом сервере (владелец сервера)")
    async def enable(self, inter: discord.Interaction):
        await self.connect(inter)

    @group.command(name="профиль", description="Название семьи, родительный падеж, игровой сервер, титул")
    async def profile(self, inter: discord.Interaction):
        if not self.bot.is_family(inter.guild):
            return await inter.response.send_message("Сначала подключи семью: `/семья подключить`.", ephemeral=True)
        if not can_manage(self.bot, inter):
            return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца сервера.",
                                                     ephemeral=True)
        await inter.response.send_modal(ProfileModal(self.bot, inter.guild))

    @group.command(name="проверка", description="Что мешает боту работать у семьи — и кнопки, чтобы исправить")
    async def health_cmd(self, inter: discord.Interaction):
        if not self.bot.is_family(inter.guild):
            return await inter.response.send_message("Сначала подключи семью: `/семья подключить`.", ephemeral=True)
        if not can_manage(self.bot, inter):
            return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца сервера.",
                                                     ephemeral=True)
        items = health.check(self.bot, inter.guild)
        await inter.response.send_message(embed=health_embed(self.bot, inter.guild, items),
                                          view=HealthView(self.bot, inter.guild, items), ephemeral=True)

    @group.command(name="сайт", description="Сайт-панель бота: личная ссылка для входа (10 минут, один раз)")
    async def site_cmd(self, inter: discord.Interaction):
        if not self.bot.is_family(inter.guild):
            return await inter.response.send_message("Сначала подключи семью: `/семья подключить`.", ephemeral=True)
        if not can_manage(self.bot, inter):
            return await inter.response.send_message("⛔ Сайт — для владельца сервера, Главы и заместителя.",
                                                     ephemeral=True)
        web = self.bot.get_cog("Web")
        if not web or not web.started:
            return await inter.response.send_message("🌐 Сайт сейчас не запущен — попробуй позже.", ephemeral=True)
        from cogs.web import MAGIC_MIN, magic_link
        v = discord.ui.View()
        v.add_item(discord.ui.Button(label="Открыть панель", emoji="🌐", url=magic_link(web.base_url(), inter.user)))
        await inter.response.send_message(
            f"Твоя личная ссылка на сайт-панель — работает **{MAGIC_MIN} минут и один раз**, никому не пересылай. "
            f"Дальше сайт помнит тебя неделю.\nАдрес сайта: {web.base_url()}", view=v, ephemeral=True)

    @group.command(name="экспорт", description="Настройки семьи файлом: для переезда или чтобы поделиться (без ключей)")
    @app_commands.rename(people="с_данными_людей")
    @app_commands.describe(people="Добавить прозвища и личные настройки людей (их ID): только для своего переезда")
    async def export_cmd(self, inter: discord.Interaction, people: bool = False):
        if not self.bot.is_family(inter.guild):
            return await inter.response.send_message("Сначала подключи семью: `/семья подключить`.", ephemeral=True)
        if not can_manage(self.bot, inter):
            return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца сервера.",
                                                     ephemeral=True)
        payload = portable.export(self.bot.db, inter.guild.id, self.bot.family(inter.guild)["name"], people)
        n = len(payload["settings"])
        await inter.response.send_message(
            f"📤 Настройки семьи: **{n}** ({portable.describe(payload['settings']) or 'пусто'}). Ключей ИИ, паролей и "
            f"ID ролей/каналов этого сервера в файле нет, {'прозвища и ID людей — ЕСТЬ: файл только для себя' if people else 'данных людей тоже'}. Загрузить на другом сервере: `/семья импорт`.",
            file=discord.File(io.BytesIO(portable.dumps(payload)), filename="настройки-семьи.json"), ephemeral=True)

    @group.command(name="импорт", description="Загрузить настройки семьи из файла /семья экспорт")
    @app_commands.rename(upload="файл")
    async def import_cmd(self, inter: discord.Interaction, upload: discord.Attachment):
        if not self.bot.is_family(inter.guild):
            return await inter.response.send_message("Сначала подключи семью: `/семья подключить`.", ephemeral=True)
        if not can_manage(self.bot, inter):
            return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца сервера.",
                                                     ephemeral=True)
        if upload.size > portable.MAX_BYTES:
            return await inter.response.send_message("❌ Файл слишком большой для настроек.", ephemeral=True)
        try:
            data, src = portable.parse(await upload.read())
        except (ValueError, discord.HTTPException) as e:
            return await inter.response.send_message(f"❌ Не могу прочитать: {e}.", ephemeral=True)
        if not data:
            return await inter.response.send_message("В файле нет настроек, которые можно перенести.", ephemeral=True)
        await inter.response.send_message(
            f"📥 В файле{f' семьи «{src}»' if src else ''}: **{len(data)}** настроек ({portable.describe(data)}). "
            "Они заменят текущие с теми же названиями, остальное не тронется. Применить?",
            view=ImportConfirm(self.bot, inter.user.id, data), ephemeral=True)

    @group.command(name="роли", description="Привязать существующие роли сервера к ролям бота")
    async def roles(self, inter: discord.Interaction):
        if not self.bot.is_family(inter.guild):
            return await inter.response.send_message("Сначала подключи семью: `/семья подключить`.", ephemeral=True)
        if not can_manage(self.bot, inter):
            return await inter.response.send_message("⛔ Только для Главы, заместителя или владельца сервера.",
                                                     ephemeral=True)
        await inter.response.send_message(render_map(self.bot, inter.guild), view=RoleMapView(self.bot, inter.guild),
                                          ephemeral=True, allowed_mentions=discord.AllowedMentions.none())

    @group.command(name="отключить", description="Выключить бота для семьи на этом сервере (данные сохранятся)")
    async def disable(self, inter: discord.Interaction):
        g, bot = inter.guild, self.bot
        if bot.is_home(g):
            return await inter.response.send_message("⛔ Это домашний сервер бота — его отключить нельзя.", ephemeral=True)
        if inter.user.id != g.owner_id:
            return await inter.response.send_message("⛔ Только владелец сервера.", ephemeral=True)
        if not bot.is_family(g):
            return await inter.response.send_message("Семья здесь и так не подключена.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        await self.shut(g)
        await inter.followup.send("🔌 Семья отключена. Данные сохранены — подключить обратно: `/семья подключить`.",
                                  ephemeral=True)


async def setup(bot):
    bot.add_dynamic_items(ConnectButton, FamilyDecision)
    await bot.add_cog(Families(bot))
