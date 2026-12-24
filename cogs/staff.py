# -*- coding: utf-8 -*-
"""Кадры и дисциплина: ранги, должности, исключение, выговоры, мут, отпуск, объявления, авто-состав."""
import asyncio
import datetime as dt
import functools
import logging

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, livepanel, panelart, quest, warnlist
from core.botcore import (RoleError, answer_after, attach_image, guarded, image_error, now, now_iso, role_why, safe_dm,
                          staff_only, warn_note)
from core.names import short_names
from core.webmanage import more_power, no_new_power

log = logging.getLogger("family-bot.staff")

LIMIT_ACTS = {"expel": ("Исключить", "🚪", discord.ButtonStyle.danger),
              "chance": ("Дать шанс", "🤝", discord.ButtonStyle.secondary),
              "unwarn": ("Снять один выговор", "⚪", discord.ButtonStyle.secondary)}


class WarnLimitButton(discord.ui.DynamicItem[discord.ui.Button], template=r"wl:(?P<a>expel|chance|unwarn):(?P<uid>\d+)"):
    """Кнопки под сообщением совету «у X лимит выговоров» — решение в один клик (с проверкой прав и иерархии)."""
    def __init__(self, a, uid):
        label, emoji, style = LIMIT_ACTS[a]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"wl:{a}:{uid}"))
        self.a, self.uid = a, int(uid)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], match["uid"])

    async def callback(self, inter: discord.Interaction):
        await inter.client.get_cog("Staff").limit_decide(inter, self.a, self.uid)


class ExpelReason(discord.ui.Modal, title="Исключение из семьи"):
    reason = discord.ui.TextInput(label="Причина", default="Лимит выговоров", max_length=300)

    def __init__(self, cog, member):
        super().__init__()
        self.cog, self.member = cog, member

    async def on_submit(self, inter: discord.Interaction):
        if not await self.cog.limit_claim(inter):
            return
        await inter.response.defer()
        try:
            await self.cog.bot.expel(self.member, inter.user, self.reason.value)
        except (RoleError, *livepanel.NET) as e:  # кнопки решения остаются
            self.cog.limit_claim_back(inter)
            return await inter.followup.send(f"❌ Не исключён: {role_why(e)}", ephemeral=True)
        await self.cog.limit_close(inter, f"🚪 Исключён ({inter.user.mention}): {self.reason.value}")


# подписи под аватарками состава: «Начальник отдела кадров» под картинку не влезет
POSTS = {"leader": "Глава", "deputy": "Зам", "council": "Совет", "hr_head": "Кадры", "treasurer": "Казна", "diplomat": "Дипломат",
         "recruiter": "Рекрутёр", "events": "Сборы", "mentor": "Наставник"}
FACES = 7  # столько аватарок в ряду на картинке
MANY = {"👥 Член семьи": "Члены семьи", "🆕 Новичок": "Новички"}  # названия рангов на картинке — во множественном числе


def post_label(key, name):
    """Подпись под аватаркой: название роли, если семья придумала своё и оно короткое, иначе наше."""
    own = panelart.plain(name, 24)
    return own if name != config.ROLE_NAMES[key] and own and panelart.bold(21).getlength(own) <= 136 else POSTS[key]


def roster_data(ranks, away, faces, family=""):
    """Состав для panelart.summary. ranks — [(ключ, название, [люди])], away — кто в отпуске, faces — {id: аватарка}."""
    p, base, posts = panelart, [r for r in ranks if r[0] in config.BASE_RANKS], [r for r in ranks if r[0] not in config.BASE_RANKS]
    names = short_names([m for _, _, people in posts for m in people], family, unique=False)
    heads = [(p.under_face(names[m.id]), faces.get(m.id), post_label(k, name)) for k, name, people in posts for m in people]
    fresh = [m for k, _, people in base if k == "newbie" for m in people]
    bars = ([("Руководство", len(heads))] if heads else []) + [
        (MANY.get(name) or p.plain(name, 24), len(people), p.GREEN if k == "newbie" else None) for k, name, people in base]
    blocks, wide = [{"kind": "bars", "title": "По рангам", "items": bars, "empty": "Роли семьи пока ни у кого нет"}], None
    tall, low = 76 + max(56, len(bars) * {2: 56, 3: 42}.get(len(bars), 30)), 0
    strip = {"kind": "people", "title": "Руководство и должности", "items": heads, "r": 55}
    few = 0 < len(heads) <= 3  # два-три человека на всю ширину — пустая полоса: ставим их рядом с рангами
    who = away or fresh        # отпускников по тексту не собрать, поэтому они важнее; новички — если все на месте
    lines = p.wrap_names(list(short_names(who, family).values()), p.medium(24), p.W - 2 * p.PAD - 48 if few else 496, 3)
    side = {"title": "Сейчас в отпуске" if away else "Новички", "items": [(s,) for s in lines]}
    if few:
        blocks.append(strip)
        tall, wide, low = 244, side if who else None, 42 * len(lines) + 70 if who else 0
    else:
        if who:
            blocks.append(side)
            tall = max(tall, 42 * len(lines) + 70)
        if heads:
            wide, low = strip, 244
    return {"title": "Состав семьи", "icon": "crown", "sub": "Кто с нами и кто за что отвечает", "key": "roster", "blocks": blocks,
            "tiles": [("В семье", str(sum(len(people) for _, _, people in ranks))), ("Новичков", str(len(fresh)), p.GREEN if fresh else None),
                      ("В отпуске", str(len(away)), p.BLUE if away else None)],
            "wide": wide, "wide_h": low, "h": 156 + 128 + tall + (low + 16 if low else 0) + 66}


def limit_view(uid):
    v = discord.ui.View(timeout=None)
    for a in LIMIT_ACTS:
        v.add_item(WarnLimitButton(a, uid))
    return v


class AnnounceModal(discord.ui.Modal, title="Объявление"):
    head = discord.ui.TextInput(label="Заголовок", max_length=200)
    body = discord.ui.TextInput(label="Текст", style=discord.TextStyle.paragraph, max_length=3500)

    def __init__(self, ping_everyone, voice=False, image=None):
        super().__init__()
        self.ping_everyone = ping_everyone
        self.voice = voice
        self.image = image  # картинка из /объявление картинка:

    async def on_submit(self, inter: discord.Interaction):
        bot = inter.client
        await inter.response.defer(ephemeral=True, thinking=True)  # сразу: публикация бывает дольше 3 с (10062, #6)
        c = bot.ch(inter.guild, "news") or inter.channel
        e = bot.embed(f"📢 {self.head.value}", self.body.value, config.GOLD, inter.guild)
        e.set_author(name=inter.user.display_name, icon_url=inter.user.display_avatar.url)
        e.timestamp = now()
        news = bot.role(inter.guild, "n_news")
        content = "@everyone" if self.ping_everyone else (news.mention if news else None)
        kw = {}
        f = await attach_image(e, self.image)
        if f:
            kw["file"] = f
        await c.send(content=content, embed=e, allowed_mentions=discord.AllowedMentions(everyone=True, roles=True), **kw)
        await inter.followup.send("✅ Опубликовано." + (" Зачитываю в голосовых каналах…" if self.voice else ""),
                                  ephemeral=True)
        music = bot.get_cog("Music")
        if self.voice and music:
            await music.announce(inter.guild, [c.id for c in music.voice_targets(inter.guild)],
                                 text=f"Объявление семьи. {self.head.value}. {self.body.value[:400]}")


class Staff(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self._roster_tasks = {}  # guild_id -> отложенное обновление состава
        self._roster_locks = {}
        self.limit_done = set()  # сообщения «лимит выговоров», по которым уже решили: второе нажатие не должно решить ещё раз
        livepanel.register("roster", self.update_roster)
        self.vacation_loop.start()

    def cog_unload(self):
        self.vacation_loop.cancel()

    # ---------- состав ----------
    async def post_panels(self, guild, repost):
        await self.bot.panel_once(guild, "roster", "roster", repost, functools.partial(self.roster, guild), version=2)
        await self.update_roster(guild)

    async def update_roster(self, guild):
        async with self._roster_locks.setdefault(guild.id, asyncio.Lock()):  # две пересборки не обгоняют друг друга
            await livepanel.update(self.bot, guild, "roster", "roster", functools.partial(self.roster, guild))

    def holders(self, guild, key, pool):
        """Кто из pool носит роль бота key — основную или дополнительную с тем же значением (сайт → «Роли»)."""
        role = self.bot.role(guild, key)
        ids = self.bot.role_ids(guild, [key]) | ({role.id} if role else set())
        return [m for m in pool if any(r.id in ids for r in m.roles)]

    async def roster(self, guild, edit=False):
        """Картинка: сколько нас, кто в отпуске, руководство в лицах. Под ней — весь состав по рангам, на имя можно нажать."""
        bot, rest, ranks = self.bot, [m for m in guild.members if not m.bot], []
        for k in config.ROSTER_ORDER:  # каждый — один раз, по старшему рангу
            people = sorted(self.holders(guild, k, rest), key=lambda m: m.display_name.lower())
            if people:
                role, taken = bot.role(guild, k), {m.id for m in people}
                ranks.append((k, role.name if role else config.ROLE_NAMES[k], people))
                rest = [m for m in rest if m.id not in taken]
        everyone = [m for _, _, people in ranks for m in people]
        away = self.holders(guild, "vacation", everyone)
        heads = [m for k, _, people in ranks if k not in config.BASE_RANKS for m in people]
        faces = await livepanel.avatars(heads[:FACES]) if livepanel.on(bot, guild) else {}
        data = roster_data(ranks, away, faces, bot.family(guild)["name"])
        gone = {m.id for m in away}
        rows = [(name, [m.mention + (" 🌙" if m.id in gone else "") for m in people]) for _, name, people in ranks]

        def embed(pic):
            text = "\n".join(f"**{name}:** {', '.join(people)}" for name, people in rows)
            if pic and len(text) < 4000:
                return bot.embed(None, text + ("\n\n🌙 — в отпуске" if away else ""), config.COLOR, guild)
            e = bot.embed(None if pic else f"👥 Состав семьи {bot.family(guild)['name']} — {len(everyone)} чел.",
                          "Обновляется автоматически · 🌙 — в отпуске", config.COLOR, guild)
            left = 5400  # у эмбеда общий предел — 6000 знаков
            for name, people in rows:
                value = livepanel.clip(people, max(60, min(1000, left)))
                left -= len(value) + len(name) + 10
                e.add_field(name=name if pic else f"{name} — {len(people)}", value=value, inline=False)
            return e
        return await livepanel.build(bot, guild, "roster", "roster", panelart.summary, data, embed, None, edit)

    def schedule_roster(self, guild):
        t = self._roster_tasks.get(guild.id)  # у каждой семьи свой таймер — иначе состав второй не обновлялся
        if t and not t.done():
            return

        async def later():
            await asyncio.sleep(20)
            self._roster_tasks.pop(guild.id, None)  # роль сменят, пока рисуем, — назначится ещё одна правка
            await self.update_roster(guild)
        self._roster_tasks[guild.id] = self.bot.spawn(later(), name="roster")

    @commands.Cog.listener()
    async def on_member_update(self, before, after):
        if set(before.roles) != set(after.roles):
            self.schedule_roster(after.guild)

    @commands.Cog.listener()
    async def on_member_remove(self, member):
        if self.bot.in_family(member):
            await self.bot.log(member.guild, f"📤 {member} покинул сервер (**был в семье!**)", "hrlog", config.RED)
            self.bot.emit(member.guild, "left", member=member)
            self.schedule_roster(member.guild)
        else:
            await self.bot.log(member.guild, f"📤 {member} покинул сервер", color=config.RED)

    # ---------- команды ----------
    @app_commands.default_permissions(manage_messages=True)
    @app_commands.command(name="объявление", description="Опубликовать объявление в #объявления")
    @app_commands.rename(everyone="пинг_всех", voice="зачитать_в_войсах", image="картинка")
    @app_commands.describe(image="Фото к объявлению (необязательно) — будет крупно под текстом")
    @staff_only(config.LEAD)
    async def announce(self, inter: discord.Interaction, everyone: bool = False, voice: bool = False,
                       image: discord.Attachment | None = None):
        err = image_error(image)
        if err:
            return await inter.response.send_message(err, ephemeral=True)
        await inter.response.send_modal(AnnounceModal(everyone, voice, image))

    @app_commands.default_permissions(manage_nicknames=True)
    @app_commands.command(name="ранг", description="Установить ранг (Новичок / Член семьи / Старший состав)")
    @app_commands.rename(member="участник", rank="ранг")
    @app_commands.choices(rank=[app_commands.Choice(name=v, value=k) for k, v in config.BASE_RANKS.items()])
    @staff_only(config.LEAD + ["hr_head"])
    async def rank(self, inter: discord.Interaction, member: discord.Member, rank: app_commands.Choice[str]):
        if member.id == inter.user.id or member.bot:
            return await inter.response.send_message("⛔ Себе ранг не меняют — попроси руководство.", ephemeral=True)
        if not self.bot.outranks(inter.user, member):
            return await inter.response.send_message("⛔ Нельзя менять ранг тому, кто не ниже тебя по иерархии.",
                                                     ephemeral=True)
        if why := self.bot.rank_deny(inter.user, member, rank.value) or quest.rank_block(self.bot, member, rank.value):
            return await inter.response.send_message(why, ephemeral=True)
        role = self.bot.role(inter.guild, rank.value)
        if role is not None and not no_new_power(inter.guild, inter.user, role):
            return await inter.response.send_message(f"⛔ Нельзя: {more_power(role)}.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        await self.bot.set_rank(member, rank.value, inter.user)
        await inter.followup.send(f"✅ {member.mention} теперь {rank.name}", ephemeral=True)

    @app_commands.default_permissions(create_events=True)
    @app_commands.command(name="должность", description="Выдать/снять должность (рекрутер, кадры, дипломат, наставник…)")
    @app_commands.rename(member="участник", post="должность")
    @app_commands.choices(post=[app_commands.Choice(name=v, value=k) for k, v in config.STAFF_POSTS.items()])
    @staff_only(config.POST_GIVERS)
    async def post(self, inter: discord.Interaction, member: discord.Member, post: app_commands.Choice[str]):
        ok, why = self.bot.can_post(inter.user, member, post.value)
        if not ok:
            return await inter.response.send_message(f"⛔ {why}", ephemeral=True)
        role = self.bot.role(inter.guild, post.value)
        if not role:
            return await inter.response.send_message("Роль не найдена — запусти /настройка.", ephemeral=True)
        added = not self.bot.key_roles(member, [post.value])
        if added and not no_new_power(inter.guild, inter.user, role):
            return await inter.response.send_message(f"⛔ Нельзя: {more_power(role)}.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        await self.bot.set_post(member, post.value, added)
        act = "назначен на должность" if added else "снята должность"
        await self.bot.log(inter.guild, f"🎖 {member.mention} — {act} **{post.name}** ({inter.user.mention})", "hrlog",
                           0x8E24AA)
        self.bot.emit(inter.guild, "post", member=member, post=post.value, added=added, by=inter.user)
        await inter.followup.send(f"✅ {member.mention}: {act} {post.name}", ephemeral=True)

    # ---------- лимит выговоров: решение кнопками ----------
    async def limit_decide(self, inter, action, uid):
        bot, g = self.bot, inter.guild
        m = g.get_member(uid) if g else None
        if not m:
            return await self.limit_close(inter, "Человека уже нет на сервере.", defer=True)
        need = ["leader", "deputy"] if action == "expel" else config.LEAD + ["hr_head"]
        if not bot.has(inter.user, need):
            return await inter.response.send_message("⛔ " + ("Исключают Глава и заместитель." if action == "expel"
                                                             else "Решает руководство или начальник отдела кадров."),
                                                     ephemeral=True)
        if not bot.outranks(inter.user, m):
            return await inter.response.send_message("⛔ Он не ниже тебя по иерархии.", ephemeral=True)
        if action == "expel":
            return await inter.response.send_modal(ExpelReason(self, m))
        if not await self.limit_claim(inter):
            return
        await inter.response.defer()
        if action == "unwarn":
            r = bot.db.one("SELECT id FROM warns WHERE guild_id=? AND user_id=? AND active=1 ORDER BY id DESC LIMIT 1",
                           g.id, m.id)
            if r:
                warnlist.lift(bot.db, g.id, r["id"])
                livepanel.touch(bot, g, "ch_warns")
                await bot.log(g, f"⚪ Снят выговор №{r['id']} с {m.mention} ({inter.user.mention}, по лимиту)", "warns")
            return await self.limit_close(inter, f"⚪ Снят последний выговор ({inter.user.mention}).")
        await bot.log(g, f"🤝 {m.mention}: лимит выговоров — решили дать шанс ({inter.user.mention})", "hrlog", 0x26A69A)
        await safe_dm(m, f"🤝 У тебя лимит выговоров, но руководство семьи {config.FAMILY} решило дать тебе шанс. "
                         "Следующий выговор — разговор будет другой.")
        await self.limit_close(inter, f"🤝 Дали шанс ({inter.user.mention}).")

    async def limit_claim(self, inter):
        """Решение под сообщением принимают один раз. → False — уже решили (человеку сказано)."""
        if inter.message.id in self.limit_done:
            await inter.response.send_message("Тут уже решили.", ephemeral=True)
            return False
        self.limit_done.add(inter.message.id)
        return True

    def limit_claim_back(self, inter):
        """Решение не выполнилось — можно решать снова."""
        self.limit_done.discard(inter.message.id)

    async def limit_close(self, inter, text, defer=False):
        """Убрать кнопки и дописать решение в сообщение совету."""
        if defer and not inter.response.is_done():
            await inter.response.defer()
        try:
            await inter.message.edit(content=f"{inter.message.content}\n**Решение:** {text}", view=None)
        except (discord.HTTPException, AttributeError):
            pass

    @app_commands.default_permissions(kick_members=True)
    @app_commands.command(name="исключить", description="Исключить участника из семьи")
    @app_commands.rename(member="участник", reason="причина")
    @staff_only(["leader", "deputy"])
    async def expel(self, inter: discord.Interaction, member: discord.Member, reason: str):
        if not self.bot.outranks(inter.user, member):
            return await inter.response.send_message("⛔ Нельзя исключить того, кто не ниже тебя по иерархии.",
                                                     ephemeral=True)
        await inter.response.defer(ephemeral=True)
        await self.bot.expel(member, inter.user, reason)
        await inter.followup.send(f"✅ {member.mention} исключён.", ephemeral=True)

    @app_commands.default_permissions(moderate_members=True)
    @app_commands.command(name="выговор", description="Выдать выговор")
    @app_commands.rename(member="участник", reason="причина", fine="штраф")
    @app_commands.describe(fine="Сразу выписать штраф, например 30к (если казна включена)")
    @staff_only(config.LEAD + ["hr_head"])
    async def warn(self, inter: discord.Interaction, member: discord.Member, reason: str, fine: str = None):
        if member.bot:
            return await inter.response.send_message("Боту выговор не выдать 🙂", ephemeral=True)
        if not self.bot.outranks(inter.user, member):
            return await inter.response.send_message("⛔ Нельзя выдать выговор тому, кто не ниже тебя по иерархии.",
                                                     ephemeral=True)
        await inter.response.defer(ephemeral=True)
        n = await self.bot.give_warn(inter.guild, member, inter.user, reason)
        extra = ""
        tr = self.bot.get_cog("Treasury")
        if fine and tr:  # выговор + штраф
            extra = "\n" + await tr.speech(inter.guild, inter.user, {"type": "fine_add", "amount": fine,
                                                                      "reason": reason}, member)
        await inter.followup.send(f"✅ Выговор выдан ({n}/{self.bot.num(inter.guild, 'warn_limit')}).{warn_note(n)}{extra}",
                                  ephemeral=True)

    @app_commands.default_permissions(manage_messages=True)  # участникам — кнопкой (панель) или речью
    @app_commands.command(name="выговоры", description="Все, у кого есть выговоры, или выговоры одного человека")
    @app_commands.rename(member="участник", everyone="все")
    async def warns(self, inter: discord.Interaction, member: discord.Member = None, everyone: bool = None):
        boss = self.bot.has(inter.user, warnlist.VIEW)
        if boss and (member or everyone is not False) and member != inter.user:
            return await self.warns_window(inter, member.id if member else None)
        if everyone and not member:
            return await inter.response.send_message("⛔ Чужие выговоры видит только руководство.", ephemeral=True)
        member = member or inter.user
        if member != inter.user and not self.bot.has(inter.user, config.LEAD + ["hr_head"]):
            return await inter.response.send_message("⛔ Чужие выговоры видит только руководство.", ephemeral=True)
        rows = self.bot.db.all("SELECT * FROM warns WHERE guild_id=? AND user_id=? ORDER BY id DESC LIMIT 15",
                               inter.guild.id, member.id)
        text = "\n".join(f"{'🔴' if r['active'] else '⚪'} №{r['id']} · {r['created_at'][:10]} · {r['reason']}" for r in rows)
        await inter.response.send_message(embed=self.bot.embed(f"Выговоры — {member.display_name}", text or "Чисто ✨",
                                                               config.COLOR, inter.guild), ephemeral=True)

    async def warns_window(self, inter, uid=None):
        v = warnlist.WarnsView(self.bot, inter.guild, inter.user, uid)
        await inter.response.send_message(embed=v.embed, view=v, ephemeral=True)

    @app_commands.default_permissions(manage_messages=True)
    @app_commands.command(name="снять-выговор", description="Снять выговор: выбери человека из списка, номер не нужен")
    @app_commands.rename(warn_id="номер")
    @staff_only(config.LEAD)
    async def unwarn(self, inter: discord.Interaction, warn_id: int = None):
        if warn_id is None:
            return await self.warns_window(inter)
        r = self.bot.db.one("SELECT * FROM warns WHERE guild_id=? AND id=?", inter.guild.id, warn_id)
        if not r:
            return await inter.response.send_message("Не найден.", ephemeral=True)
        ok, why = self.bot.can_unwarn(inter.user, r["user_id"])
        if not ok:
            return await inter.response.send_message(f"⛔ {why}", ephemeral=True)
        if not warnlist.lift(self.bot.db, r["guild_id"], warn_id):
            return await inter.response.send_message("Этот выговор уже снят.", ephemeral=True)
        livepanel.touch(self.bot, inter.guild, "ch_warns")
        await inter.response.send_message("✅ Снят.", ephemeral=True)
        await self.bot.log(inter.guild, f"⚪ Снят выговор №{warn_id} с <@{r['user_id']}> ({inter.user.mention})", "warns")

    @app_commands.default_permissions(moderate_members=True)
    @app_commands.command(name="мут", description="Временно запретить писать и говорить")
    @app_commands.rename(member="участник", minutes="минут", reason="причина")
    @staff_only(config.LEAD + ["hr_head"])
    async def mute(self, inter: discord.Interaction, member: discord.Member,
                   minutes: app_commands.Range[int, 1, 10080], reason: str):
        if not self.bot.outranks(inter.user, member):
            return await inter.response.send_message("⛔ Нельзя замутить того, кто не ниже тебя по иерархии.",
                                                     ephemeral=True)
        try:
            await member.timeout(dt.timedelta(minutes=minutes), reason=reason)
        except discord.Forbidden:
            return await inter.response.send_message("❌ Discord не даёт мутить администраторов и тех, чья роль выше "
                                                     "роли бота.", ephemeral=True)
        await inter.response.send_message(f"🔇 {member.mention} замучен на {minutes} мин.", ephemeral=True)
        await self.bot.log(inter.guild, f"🔇 {member.mention} мут на {minutes} мин ({inter.user.mention}): {reason}")

    @app_commands.default_permissions(manage_messages=True)  # участникам — кнопкой (панель) или речью
    @app_commands.command(name="отпуск", description="Отпуск на любой срок (не будешь считаться неактивным)")
    @app_commands.rename(days="дней", reason="причина", until="до", member="участник")
    @app_commands.describe(days="Сколько дней (до 3650). Можно не указывать, если задано «до»",
                           until="До даты или срок: 15.03.2027 · 3 месяца · год · бессрочно (армия)",
                           member="Кому оформить (руководство и кадры). Пусто — себе")
    async def vacation(self, inter: discord.Interaction, reason: str,
                       days: app_commands.Range[int, 1, 3650] | None = None, until: str | None = None,
                       member: discord.Member | None = None):
        await answer_after(inter, self.start_vacation(inter.guild, member or inter.user, days, reason, until,
                                                      by=inter.user), ephemeral=True)

    def may_vacation(self, by, member):
        """Себе — любой из семьи; другому — руководство и кадры."""
        return by is None or by.id == member.id or self.bot.has(by, config.HR)

    async def start_vacation(self, guild, member, days=None, reason=None, until=None, by=None):
        """Отпуск на любой срок (команда, кнопка, речь, сайт). days — число дней; until — «15.03.2027», «3 месяца»,
        «бессрочно» (армия и т.п. — 10 лет, снимается «вернулся»); by — кто оформил (другому — только HR). → текст."""
        from core.parse import FOREVER_DAYS, parse_period
        if not self.may_vacation(by, member):
            return "⛔ Оформить отпуск другому может только руководство или кадры."
        if not self.bot.in_family(member):
            return "Только для членов семьи."
        # срок назван, но не понят — переспросить, а не ставить неделю молча
        # «до» и «дней» пришли вместе — берём то, что понято: «с завтра» + 10 → десять дней с завтра
        n = f"{days} дней" if str(days or "").strip().isdigit() else str(days or "")
        asked = [x for x in (until, f"{n} {until}" if n and until else None, days) if x not in (None, "", 0)] or [7]
        end = next((e for x in asked if (e := parse_period(x))), None)
        if end is None:
            return "❌ Не понял срок. Пример: «14», «3 месяца», «до 15.03.2027», «бессрочно»."
        until = end
        reason = str(reason or "без причины")[:200]
        forever = (until - now()).days >= FOREVER_DAYS - 2
        self.bot.db.q("INSERT OR REPLACE INTO vacations(guild_id, user_id, until, reason) VALUES(?,?,?,?)",
                      guild.id, member.id, until.isoformat(), reason)
        r, note = self.bot.role(guild, "vacation"), ""
        if r and not self.bot.auto_role(guild, r):
            note = (f"\n⚠️ Роль «{r.name}» не выдал: она даёт власть над сервером или семьёй. Для отпуска нужна "
                    "обычная роль: сайт → «Роли».")
        elif r:
            try:
                await member.add_roles(r)
            except discord.HTTPException:
                pass
        till = "бессрочно (до возвращения)" if forever else f"до {discord.utils.format_dt(until, 'D')}"
        who = f" (оформил {by.mention})" if by is not None and by.id != member.id else ""
        await self.bot.log(guild, f"🌙 {member.mention} в отпуске {till}{who}: {reason}{note}", "hrlog")
        if by is not None and by.id != member.id:
            await safe_dm(member, f"🌙 Тебе оформили отпуск в семье {config.FAMILY} {till}. Вернёшься раньше — "
                                  "напиши «Швейцар, я вернулся» или `/вернулся`.")
            return f"🌙 {member.display_name} в отпуске {till}.{note}"
        return f"🌙 Отпуск {till}. Отдыхай!{note}"

    async def end_vacation(self, guild, member):
        self.bot.db.q("DELETE FROM vacations WHERE guild_id=? AND user_id=?", guild.id, member.id)
        r = self.bot.role(guild, "vacation")
        if r and r in member.roles:
            await member.remove_roles(r)
        return "👋 С возвращением!"

    @app_commands.default_permissions(manage_messages=True)  # участникам — кнопкой (панель) или речью
    @app_commands.command(name="вернулся", description="Вернуться из отпуска")
    async def back(self, inter: discord.Interaction):
        await answer_after(inter, self.end_vacation(inter.guild, inter.user), ephemeral=True)

    @tasks.loop(hours=1)
    @guarded
    async def vacation_loop(self):
        for row in self.bot.db.all("SELECT * FROM vacations WHERE until<?", now_iso()):
            g = self.bot.get_guild(row["guild_id"])
            m, r = (g.get_member(row["user_id"]), self.bot.role(g, "vacation")) if g else (None, None)
            if m and r and r in m.roles:
                try:
                    await m.remove_roles(r)
                except discord.HTTPException as e:
                    log.warning("«%s»: отпуск кончился, а роль не снялась — %s", g.name, str(e)[:120])
                    continue  # запись оставляем, попробуем через час
                await safe_dm(m, f"🌙 Твой отпуск в семье {config.FAMILY} закончился. Ждём в игре!")
            self.bot.db.q("DELETE FROM vacations WHERE guild_id=? AND user_id=?", row["guild_id"], row["user_id"])

    @vacation_loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    bot.add_dynamic_items(WarnLimitButton)
    await bot.add_cog(Staff(bot))
