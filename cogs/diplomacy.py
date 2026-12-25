# -*- coding: utf-8 -*-
"""Дипломатия: переговорные комнаты с другими семьями, доска отношений, договоры с архивом."""
import asyncio
import datetime as dt
import functools
import io
import logging
import re

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, livepanel, panelart
from core.botcore import answer_after, guarded, now, now_iso, parse_dt, staff_only
from core.family import quote
from core.names import short_names

log = logging.getLogger("family-bot.diplo")
STATUS_CHOICES = [app_commands.Choice(name=f"{e} {n}", value=k) for k, (e, n, _) in config.RELATIONS.items()]


def slug(s):
    s = re.sub(r"[^\w\- ]", "", s.lower()).strip().replace(" ", "-")
    return s[:60] or "семья"


def fam_key(name):
    """«Петровы», «петровы», « Петровы» — одна семья (lower() в SQLite кириллицу не меняет)."""
    return " ".join(str(name or "").casefold().replace("ё", "е").split())


NEGO_GAP = 10 * 60  # один человек — не чаще раза в 10 минут
NEGO_MAX = 5        # открытых переговорных на сервер (дипломатов ограничение не касается)
PANEL = "ch_diplo_archive"  # живая панель дипломатии (cogs/hub.py); об отношениях и новых договорах ей говорит событие семьи


class DiploPanel(discord.ui.View):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="Запросить переговоры", emoji="🕊", style=discord.ButtonStyle.primary,
                       custom_id="diplo:request")
    async def request(self, inter: discord.Interaction, _):
        db = inter.client.db
        mine = None
        for r in db.all("SELECT channel_id, requester_id FROM negotiations WHERE guild_id=? AND status='open'", inter.guild.id):
            if not inter.guild.get_channel(r["channel_id"]):  # канал удалили вручную — запись больше никому не мешает
                db.q("UPDATE negotiations SET status='closed' WHERE channel_id=?", r["channel_id"])
            elif r["requester_id"] == inter.user.id:
                mine = r["channel_id"]
        if mine:
            return await inter.response.send_message(f"У тебя уже открыты переговоры: <#{mine}>", ephemeral=True)
        # защита от спама переговорными: не чаще раза в NEGO_GAP на человека и не больше NEGO_MAX открытых на сервер
        last = db.one("SELECT created_at FROM negotiations WHERE guild_id=? AND requester_id=? ORDER BY rowid DESC LIMIT 1",
                      inter.guild.id, inter.user.id)
        try:
            ago = (now() - parse_dt(last["created_at"])).total_seconds() if last and last["created_at"] else 10 ** 9
        except (TypeError, ValueError):
            ago = 10 ** 9
        if ago < NEGO_GAP and not inter.client.has(inter.user, config.DIPLO):
            return await inter.response.send_message(f"⏳ Новые переговоры можно запросить через "
                                                     f"{int((NEGO_GAP - ago) // 60) + 1} мин.", ephemeral=True)
        opened = db.one("SELECT COUNT(*) n FROM negotiations WHERE guild_id=? AND status='open'", inter.guild.id)["n"]
        if opened >= NEGO_MAX and not inter.client.has(inter.user, config.DIPLO):
            return await inter.response.send_message("⏳ Сейчас открыто много переговоров — дипломаты заняты, "
                                                     "попробуй чуть позже.", ephemeral=True)
        try:
            await inter.response.send_modal(DiploRequestModal())
        except discord.NotFound:
            pass  # кнопку нажали со старого сообщения — взаимодействие уже протухло


class DiploRequestModal(discord.ui.Modal, title="Запрос переговоров"):
    family = discord.ui.TextInput(label="Ваша семья / организация", max_length=60)
    who = discord.ui.TextInput(label="Ваш ник и должность", max_length=80, placeholder="Ivan_Ivanov, глава семьи")
    purpose = discord.ui.TextInput(label="Цель переговоров", style=discord.TextStyle.paragraph, max_length=600)

    async def on_submit(self, inter: discord.Interaction):
        await inter.client.get_cog("Diplomacy").open_room(inter, self.family.value, self.who.value, self.purpose.value)


class CloseButton(discord.ui.DynamicItem[discord.ui.Button], template=r"diplo:close:(?P<cid>\d+)"):
    def __init__(self, cid):
        super().__init__(discord.ui.Button(label="Завершить переговоры", emoji="🔒", style=discord.ButtonStyle.danger,
                                           custom_id=f"diplo:close:{cid}"))
        self.cid = cid

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(int(match["cid"]))

    async def callback(self, inter: discord.Interaction):
        if not inter.client.has(inter.user, config.DIPLO):
            return await inter.response.send_message("Завершить переговоры может дипломат или руководство.",
                                                     ephemeral=True)
        await inter.response.send_modal(CloseModal(self.cid))


class CloseModal(discord.ui.Modal, title="Итог переговоров"):
    outcome = discord.ui.TextInput(label="Чем закончились переговоры?", style=discord.TextStyle.paragraph,
                                   max_length=800)

    def __init__(self, cid):
        super().__init__()
        self.cid = cid

    async def on_submit(self, inter: discord.Interaction):
        await inter.client.get_cog("Diplomacy").close_room(inter, self.cid, self.outcome.value)


class TreatyModal(discord.ui.Modal, title="Новый договор"):
    terms = discord.ui.TextInput(label="Условия договора", style=discord.TextStyle.paragraph, max_length=3000)

    def __init__(self, family, title_, days):
        super().__init__()
        self.family, self.title_, self.days = family, title_, days

    async def on_submit(self, inter: discord.Interaction):
        await inter.client.get_cog("Diplomacy").create_treaty(inter, self.family, self.title_, self.terms.value,
                                                              self.days)


def relations_data(by, treaties=0):
    """by — {вид: [строки доски]} → (данные для panelart.summary, обрезано ли что-то: тогда полный список нужен и в тексте)."""
    p, n = panelart, {k: len(v) for k, v in by.items()}
    tags = {"ally": ("союз", p.GREEN), "pact": ("пакт", p.BLUE), "tension": ("напряжённость", p.AMBER), "war": ("война", p.RED)}
    good, bad = ([(p.plain(r["family"]) or "—", *tags[k]) for k in keys for r in by[k]] for keys in (("ally", "pact"), ("war", "tension")))
    calm = p.wrap_names([r["family"] for r in by["neutral"]], p.medium(24), p.W - 2 * p.PAD - 48, 2)
    cut = any("…" in s or "и ещё " in s for s in calm) or any(  # 496 — ширина строки списка, 20 — просвет до подписи справа
        p.medium(24).getlength(name) + p.bold(22).getlength(tag) + 20 > 496 for name, tag, _ in good + bad)
    lines = min(5, max(len(good), len(bad), 1))
    data = {"title": "Отношения", "icon": "diplo", "sub": "С кем семья дружит, а с кем осторожно", "key": "relations",
            "hint": f"Действующих договоров: {treaties}" if treaties else "",
            "tiles": [("Союзы и пакты", str(len(good)), p.GREEN if good else None), ("Нейтралитет", str(n["neutral"])),
                      ("Напряжённость", str(n["tension"]), p.AMBER if n["tension"] else None), ("Война", str(n["war"]), p.RED if n["war"] else None)],
            "blocks": [{"title": "С кем дружим", "items": good, "empty": "Пока никого"}, {"title": "С кем осторожно", "items": bad, "empty": "Врагов нет"}],
            "h": 156 + 128 + 42 * lines + 70 + 66}
    if calm:
        data.update(wide={"title": "Нейтралитет", "items": [(s,) for s in calm]}, wide_h=42 * len(calm) + 70)
        data["h"] += data["wide_h"] + 16
    if not any(n.values()):
        data["blocks"] = [{"title": "Пока чисто", "items": [], "empty": "Официальных отношений ни с кем нет. Их записывают дипломаты и руководство"}]
    return data, cut or len(good) > lines or len(bad) > lines


class Diplomacy(commands.Cog):
    rel = app_commands.Group(name="отношения", description="Отношения с другими семьями", default_permissions=discord.Permissions(move_members=True))
    treaty = app_commands.Group(name="договор", description="Договоры с другими семьями", default_permissions=discord.Permissions(move_members=True))
    nego = app_commands.Group(name="переговоры", description="Переговорные комнаты", default_permissions=discord.Permissions(move_members=True))

    def __init__(self, bot):
        self.bot = bot
        self.merge_twins()
        livepanel.register("relations_board", self.update_board)
        livepanel.register("diplo", self.update_desk)
        self.expire.start()

    def cog_unload(self):
        self.expire.cancel()

    async def post_panels(self, guild, repost):
        bot = self.bot
        await bot.panel_once(guild, "diplo", "diplo_request", repost, functools.partial(self.desk, guild), version=1)
        await self.update_desk(guild)
        await bot.panel_once(guild, "relations_board", "relations", repost, functools.partial(self.board, guild), version=1)
        await self.update_board(guild)

    # ---------- «Запросить переговоры» ----------
    async def desk(self, guild, edit=False):
        """Панель для чужих семей: как всё пройдёт и кто встретит. О наших отношениях здесь ни слова."""
        bot, hosts = self.bot, []
        for key, label in (("diplomat", "Дипломат"), ("leader", "Глава"), ("deputy", "Зам")):
            ids, known = bot.role_ids(guild, [key]), {m.id for m, _ in hosts}
            hosts += [(m, label) for m in guild.members if not m.bot and m.id not in known and any(r.id in ids for r in m.roles)]
        faces = await livepanel.avatars([m for m, _ in hosts[:3]]) if livepanel.on(bot, guild) else {}
        names = short_names([m for m, _ in hosts], bot.family(guild)["name"], unique=False)
        steps = ("1. Нажмите кнопку под картинкой", "2. Напишите, кто вы и о чём разговор", "3. Бот откроет закрытый канал",
                 "4. Договорились — закрепим договором")
        data = {"title": "Переговоры", "icon": "diplo", "sub": "Союз, перемирие, сделка или спорная ситуация", "key": "diplo", "h": 466,
                "hint": "Всё, что обсуждается, остаётся между сторонами", "blocks": [{"title": "Как это проходит", "items": [(s,) for s in steps], "k": 1.3}]}
        if hosts:
            data["blocks"].append({"kind": "people", "title": "Кто вас встретит", "r": 55,
                                   "items": [(panelart.under_face(names[m.id]), faces.get(m.id), label) for m, label in hosts[:3]]})

        def embed(pic):
            if pic:
                return bot.embed(None, "Представляете другую семью или организацию? Нажмите **«🕊 Запросить переговоры»** — бот создаст закрытый "
                                 "канал для вас и наших дипломатов.", 0x00ACC1, guild)
            return bot.embed("🕊 Переговоры с семьёй " + config.FAMILY,
                             "Представляете другую семью или организацию и хотите договориться — о союзе, перемирии, "
                             "сделке или спорной ситуации?\n\nНажмите кнопку ниже: бот создаст закрытый канал, где вас "
                             "встретят наши дипломаты. Всё, что обсуждается там, остаётся между сторонами.", 0x00ACC1, guild)
        return await livepanel.build(bot, guild, "diplo", "diplo_request", panelart.summary, data, embed, DiploPanel(), edit)

    async def update_desk(self, guild):
        await livepanel.update(self.bot, guild, "diplo", "diplo_request", functools.partial(self.desk, guild))

    # ---------- доска отношений ----------
    async def board(self, guild, edit=False):
        """Картинка — кто друг, а кто враг; под ней — чего на ней нет: заметки и сроки договоров."""
        bot = self.bot
        rows = bot.db.all("SELECT * FROM relations WHERE guild_id=? ORDER BY family", guild.id)
        by = {k: [r for r in rows if r["status"] == k] for k in config.RELATIONS}
        treaties = bot.db.all("SELECT * FROM treaties WHERE guild_id=? AND active=1 ORDER BY id DESC", guild.id)
        data, cut = relations_data(by, len(treaties))

        def embed(pic):
            e = bot.embed(None if pic else f"🌐 Отношения семьи {config.FAMILY_GEN}", None, 0x00ACC1, guild)
            for key, (emoji, name, _) in config.RELATIONS.items():
                lines = [f"**{quote(r['family'])}**{' — ' + quote(r['note']) if r['note'] else ''}" for r in by[key] if r["note"] or cut or not pic]
                if lines:
                    e.add_field(name=f"{emoji} {name}" + ("" if pic else f" ({len(by[key])})"), value=livepanel.clip(lines, 850), inline=False)
            if treaties:
                e.add_field(name="📜 Действующие договоры", inline=False, value=livepanel.clip(
                    [f"`№{t['id']}` {quote(t['title'])} — **{quote(t['family'])}**"
                     f"{' до ' + discord.utils.format_dt(parse_dt(t['until']), 'd') if t['until'] else ''}" for t in treaties], 850))
            if pic or not e.fields:
                e.description = ("" if pic else "Пока ни с кем нет официальных отношений.\n") + \
                    "Дипломатам и руководству: записать отношения — `/отношения установить`, договор — `/договор заключить`."
            return e
        return await livepanel.build(bot, guild, "relations_board", "relations", panelart.summary, data, embed, None, edit)

    async def update_board(self, guild):
        await livepanel.update(self.bot, guild, "relations_board", "relations", functools.partial(self.board, guild))

    def find(self, gid, family):
        """Записи доски об этой семье, свежая — первой: регистр и пробелы в названии не важны."""
        return [r for r in self.bot.db.all("SELECT * FROM relations WHERE guild_id=? ORDER BY updated_at DESC", gid)
                if fam_key(r["family"]) == fam_key(family)]

    def merge_twins(self):
        """Раньше «Петровы» и «петровы» становились двумя записями: на старте оставляем свежую."""
        db = self.bot.db
        for r in db.all("SELECT DISTINCT guild_id, family FROM relations"):
            for old in self.find(r["guild_id"], r["family"])[1:]:
                db.q("DELETE FROM relations WHERE guild_id=? AND family=?", old["guild_id"], old["family"])

    async def family_auto(self, inter: discord.Interaction, current: str):
        """Подсказки названий семей с доски отношений — меньше опечаток и дублей."""
        names = [r["family"] for r in self.bot.db.all("SELECT family FROM relations WHERE guild_id=? ORDER BY family",
                                                       inter.guild.id)]
        cur = (current or "").lower()
        return [app_commands.Choice(name=n[:100], value=n[:100]) for n in names if cur in n.lower()][:25]

    @rel.command(name="установить", description="Задать отношения с семьёй (союз, пакт, нейтралитет, война…)")
    @app_commands.autocomplete(family=family_auto)
    @app_commands.rename(family="семья", status="статус", note="заметка")
    @app_commands.choices(status=STATUS_CHOICES)
    @staff_only(config.DIPLO)
    async def rel_set(self, inter: discord.Interaction, family: str, status: app_commands.Choice[str], note: str = None):
        await answer_after(inter, self.set_relation(inter.guild, family, status.value, note, inter.user),
                                          ephemeral=True)

    async def set_relation(self, guild, family, status, note, by):
        """Отношения с семьёй (команда и речь «у нас война с Петровыми»). → текст ответа."""
        family = " ".join(str(family or "").split())[:60]
        if not family or status not in config.RELATIONS:
            return "❌ С какой семьёй и какие отношения: союз, пакт, нейтралитет, напряжённость, война?"
        db, gid = self.bot.db, guild.id
        found = self.find(gid, family)
        old = found[0] if found else None
        if old and family.islower():
            family = old["family"]  # сказали голосом или написали с маленькой — название на доске не портим
        for r in found:
            db.q("DELETE FROM relations WHERE guild_id=? AND family=?", gid, r["family"])
        db.q("INSERT INTO relations(guild_id, family, status, note, updated_by, updated_at) VALUES(?,?,?,?,?,?)",
             gid, family, status, note, by.id, now_iso())
        await self.update_board(guild)
        emoji, name, color = config.RELATIONS[status]
        await self.bot.log(guild, f"{emoji} Отношения с **{family}**: {name} ({by.mention})"
                                  f"{' — ' + note if note else ''}", "diplo_archive", color)
        self.bot.emit(guild, "relation", family=family, status=status, previous=old["status"] if old else None, by=by)
        return f"✅ {emoji} {family}: {name}"

    @rel.command(name="удалить", description="Убрать семью с доски отношений")
    @app_commands.autocomplete(family=family_auto)
    @app_commands.rename(family="семья")
    @staff_only(config.DIPLO)
    async def rel_del(self, inter: discord.Interaction, family: str):
        gid = inter.guild.id
        found = self.find(gid, family)
        if not found:
            return await inter.response.send_message(f"Семьи «{family[:60]}» на доске нет — выбери название из подсказок.", ephemeral=True)
        for r in found:
            self.bot.db.q("DELETE FROM relations WHERE guild_id=? AND family=?", gid, r["family"])
        livepanel.touch(self.bot, inter.guild, PANEL)
        await inter.response.send_message(f"🗑 Убрал: {found[0]['family']}.", ephemeral=True)
        await self.update_board(inter.guild)

    # ---------- переговорные ----------
    async def open_room(self, inter, family, who, purpose):
        bot, g = self.bot, inter.guild
        await inter.response.defer(ephemeral=True)
        cat = bot.ch(g, "diplo_cat")
        PO = discord.PermissionOverwrite
        ow = {g.default_role: PO(view_channel=False),
              inter.user: PO(view_channel=True, send_messages=True, attach_files=True, read_message_history=True),
              g.me: PO(view_channel=True, send_messages=True, manage_channels=True, manage_permissions=True)}
        for k in config.DIPLO:
            r = bot.role(g, k)
            if r:
                ow[r] = PO(view_channel=True, send_messages=True, read_message_history=True)
        ch = await g.create_text_channel(f"🤝・{slug(family)}", category=cat, overwrites=ow,
                                         topic=f"Переговоры с {family} · {who}")
        bot.db.q("INSERT INTO negotiations(channel_id, guild_id, family, requester_id, purpose, created_at) "
                 "VALUES(?,?,?,?,?,?)", ch.id, g.id, family, inter.user.id, purpose, now_iso())
        livepanel.touch(bot, g, PANEL)
        v = discord.ui.View(timeout=None)
        v.add_item(CloseButton(ch.id))
        dip = bot.role(g, "diplomat")
        e = bot.embed(f"🤝 Переговоры: {quote(family)}",
                      f"**Представитель:** {inter.user.mention} ({quote(who)})\n\n**Цель:**\n{quote(purpose)}",
                      0x00ACC1, g)
        await ch.send(content=f"{dip.mention if dip else ''} {inter.user.mention}", embed=e, view=v,
                      allowed_mentions=discord.AllowedMentions(roles=True, users=True))
        await inter.followup.send(f"✅ Канал переговоров создан: {ch.mention}", ephemeral=True)

    async def close_room(self, inter, cid, outcome):
        bot, g = self.bot, inter.guild
        ch = g.get_channel(cid)
        row = bot.db.one("SELECT * FROM negotiations WHERE channel_id=?", cid)
        if not ch or not row:
            return await inter.response.send_message("Канал уже закрыт.", ephemeral=True)
        await inter.response.send_message("🔒 Сохраняю протокол и закрываю переговоры…")
        lines = []
        async for m in ch.history(limit=None, oldest_first=True):
            if m.content or m.attachments:
                att = " ".join(a.url for a in m.attachments)
                lines.append(f"[{m.created_at:%d.%m.%Y %H:%M}] {m.author.display_name}: {m.content} {att}".strip())
        transcript = "\n".join(lines)
        summary = None
        ai = bot.ai_for(g)
        if ai.on and len(transcript) > 200:
            try:
                summary = await ai.ask("Сделай краткое резюме переговоров между семьями: о чём договорились, кто что "
                                           "обещал, открытые вопросы. 4-8 пунктов, по-русски.", transcript[-15000:],
                                           max_tokens=600)
            except Exception as e:
                log.warning("Резюме переговоров: %s", e)
        bot.db.q("UPDATE negotiations SET status='closed' WHERE channel_id=?", cid)
        livepanel.touch(bot, g, PANEL)
        e = bot.embed(f"🗄 Переговоры: {quote(row['family'])}",
                      f"**Представитель:** <@{row['requester_id']}>\n**Цель:** {quote((row['purpose'] or '')[:500])}\n\n"
                      f"**Итог** ({inter.user.mention}):\n{quote(outcome)}", 0x00ACC1, g)
        if summary:
            e.add_field(name="🤖 Резюме ИИ", value=summary[:1024], inline=False)
        saved = await self.save_protocol(g, inter.user, e, transcript, f"переговоры-{slug(row['family'])}.txt")
        if not saved:  # протокола нет нигде — канал и есть единственная запись: не удаляем
            return await self.lock_room(ch)
        if saved != "архив":
            await self.tell(ch, f"🗄 Архива переговоров нет или он мне закрыт — протокол отправил {saved}.")
        await asyncio.sleep(5)
        try:
            await ch.delete(reason="Переговоры завершены")
        except discord.HTTPException:
            pass

    async def save_protocol(self, g, by, e, transcript, name):
        """Протокол — в архив; нет его или закрыт — в ЛС закрывшему, потом в чат совета. → куда ушло или None."""
        for where, to in (("архив", self.bot.ch(g, "diplo_archive")), (f"в ЛС {by.mention}", by),
                          ("в чат совета", self.bot.ch(g, "council_chat"))):
            if to is None:
                continue
            try:
                await to.send(embed=e, file=discord.File(io.BytesIO(transcript.encode("utf-8")), filename=name))
                return where
            except livepanel.NET as ex:
                log.warning("Протокол переговоров не ушёл (%s): %s", where, str(ex)[:150])
        return None

    async def tell(self, ch, text):
        try:
            await ch.send(text, allowed_mentions=discord.AllowedMentions.none())
        except livepanel.NET as ex:
            log.info("Переговоры: %s", str(ex)[:150])

    async def lock_room(self, ch):
        """Сохранить протокол не вышло: канал остаётся только для чтения."""
        await self.tell(ch, "⚠️ Протокол сохранить некуда: архива нет, личка закрыта. Канал **не удаляю**, только закрываю для записи. "
                            "Верните канал архива (или откройте личку) и нажмите «Завершить переговоры» ещё раз.")
        try:
            for who, ow in list(ch.overwrites.items()):
                if who != ch.guild.me and ow.send_messages is not False:
                    ow.send_messages = False
                    await ch.set_permissions(who, overwrite=ow, reason="Переговоры завершены")
        except livepanel.NET as ex:
            log.info("Переговоры: канал не закрылся для записи — %s", str(ex)[:150])

    @nego.command(name="пригласить", description="Добавить участника в текущий канал переговоров")
    @app_commands.rename(member="участник")
    @staff_only(config.DIPLO)
    async def nego_invite(self, inter: discord.Interaction, member: discord.Member):
        if not self.bot.db.one("SELECT 1 FROM negotiations WHERE channel_id=? AND status='open'", inter.channel.id):
            return await inter.response.send_message("Это не канал переговоров.", ephemeral=True)
        await inter.channel.set_permissions(member, view_channel=True, send_messages=True, read_message_history=True)
        await inter.response.send_message(f"➕ {member.mention} добавлен в переговоры.")

    # ---------- договоры ----------
    @treaty.command(name="заключить", description="Заключить договор с семьёй")
    @app_commands.autocomplete(family=family_auto)
    @app_commands.rename(family="семья", title="название", days="срок_дней")
    @app_commands.describe(days="0 — бессрочно")
    @staff_only(config.DIPLO)
    async def treaty_new(self, inter: discord.Interaction, family: app_commands.Range[str, 1, 100], title: app_commands.Range[str, 1, 200],
                         days: app_commands.Range[int, 0, 365] = 0):
        await inter.response.send_modal(TreatyModal(family, title, days))

    async def create_treaty(self, inter, family, title, terms, days):
        bot = self.bot
        await inter.response.defer(ephemeral=True, thinking=True)  # пост + доска — дольше 3 с
        until = (now() + dt.timedelta(days=days)).isoformat() if days else None
        cur = bot.db.q("INSERT INTO treaties(guild_id, family, title, terms, until, created_by, created_at) "
                       "VALUES(?,?,?,?,?,?,?)", inter.guild.id, family, title, terms, until, inter.user.id, now_iso())
        tid, note = cur.lastrowid, ""
        e = bot.embed(f"📜 Договор №{tid}: {quote(title)}"[:256],
                      f"**Стороны:** семья {config.FAMILY} и **{quote(family)}**\n**Срок:** "
                      f"{discord.utils.format_dt(parse_dt(until), 'D') if until else 'бессрочно'}\n\n**Условия:**\n{quote(terms)}"[:4096],
                      config.GOLD, inter.guild)
        e.set_footer(text=f"Заключил: {inter.user.display_name} · {bot.brand(inter.guild, config.FOOTER)}")
        c = bot.ch(inter.guild, "treaties")
        if c:
            try:
                m = await c.send(embed=e)
                bot.db.q("UPDATE treaties SET message_id=? WHERE id=?", m.id, tid)
            except livepanel.NET as ex:
                log.warning("Договор №%s: пост не вышел — %s", tid, ex)
                note = f" ⚠️ Но в {c.mention} написать не смог — проверь права бота."
        bot.emit(inter.guild, "treaty", family=family, title=title, by=inter.user)
        await self.update_board(inter.guild)
        await inter.followup.send(f"✅ Договор №{tid} заключён.{note}", ephemeral=True)

    @treaty.command(name="расторгнуть", description="Расторгнуть договор")
    @app_commands.rename(tid="номер", reason="причина")
    @staff_only(config.DIPLO)
    async def treaty_end(self, inter: discord.Interaction, tid: int, reason: str):
        t = self.bot.db.one("SELECT * FROM treaties WHERE guild_id=? AND id=?", inter.guild.id, tid)
        if not t or not t["active"]:
            return await inter.response.send_message("Нет такого действующего договора.", ephemeral=True)
        await inter.response.defer(ephemeral=True)  # пост и доска с картинкой — дольше 3 с
        self.bot.db.q("UPDATE treaties SET active=0 WHERE id=?", tid)
        livepanel.touch(self.bot, inter.guild, PANEL)
        c = self.bot.ch(inter.guild, "treaties")
        if c:
            await c.send(embed=self.bot.embed(f"✂️ Договор №{tid} расторгнут", f"«{quote(t['title'])}» с **{quote(t['family'])}**\n"
                                              f"Причина: {quote(reason)}", config.RED, inter.guild))
        await self.update_board(inter.guild)
        await inter.followup.send("✅ Расторгнут.", ephemeral=True)

    @treaty.command(name="список", description="Действующие договоры")
    async def treaty_list(self, inter: discord.Interaction):
        rows = self.bot.db.all("SELECT * FROM treaties WHERE guild_id=? AND active=1 ORDER BY id DESC", inter.guild.id)
        text = "\n".join(f"`№{t['id']}` **{quote(t['title'])}** — {quote(t['family'])}"
                         f"{' (до ' + discord.utils.format_dt(parse_dt(t['until']), 'd') + ')' if t['until'] else ''}"
                         for t in rows)
        await inter.response.send_message(embed=self.bot.embed("📜 Действующие договоры", text[:4000] or "Нет",
                                                               config.GOLD, inter.guild), ephemeral=True)

    # ---------- скоро истекает: напоминание и продление ----------
    async def remind_treaties(self):
        """За 3 дня и за сутки до конца договора — дипломатам в канал договоров, с кнопками продления."""
        db = self.bot.db
        soon = (now() + dt.timedelta(days=3)).isoformat()
        for t in db.all("SELECT * FROM treaties WHERE active=1 AND until IS NOT NULL AND until<?", soon):
            g = self.bot.get_guild(t["guild_id"])
            if not g or not self.bot.is_family(g):
                continue
            try:
                left = parse_dt(t["until"]) - now()
            except (TypeError, ValueError):
                continue
            stage = 2 if left <= dt.timedelta(days=1) else 1
            if int(db.gget(g, f"treaty:rem:{t['id']}") or 0) >= stage:
                continue
            db.gset(g, f"treaty:rem:{t['id']}", stage)
            c = self.bot.ch(g, "treaties")
            if not c:
                continue
            roles = [r for r in (self.bot.role(g, k) for k in ("diplomat",)) if r]
            v = discord.ui.View(timeout=None)
            for d in (7, 30):
                v.add_item(TreatyExtend(t["id"], d))
            try:
                await c.send(content=" ".join(r.mention for r in roles) or None,
                             embed=self.bot.embed(f"⌛ Договор №{t['id']} скоро истекает",
                                                  f"«{quote(t['title'])}» с **{quote(t['family'])}** — до "
                                                  f"{discord.utils.format_dt(parse_dt(t['until']), 'f')} "
                                                  f"({discord.utils.format_dt(parse_dt(t['until']), 'R')}).\n"
                                                  "Продлить — кнопкой. Ничего не делать — договор истечёт сам.",
                                                  0xFB8C00, g),
                             view=v, allowed_mentions=discord.AllowedMentions(roles=True))
            except discord.HTTPException:
                pass

    async def extend(self, inter, tid, days):
        if not self.bot.has(inter.user, config.DIPLO):
            return await inter.response.send_message("⛔ Продлевают дипломаты и руководство.", ephemeral=True)
        t = self.bot.db.one("SELECT * FROM treaties WHERE id=? AND guild_id=? AND active=1", tid, inter.guild.id)
        if not t:
            return await inter.response.send_message("Договор уже не действует.", ephemeral=True)
        try:
            base = max(parse_dt(t["until"]), now()) if t["until"] else now()
        except (TypeError, ValueError):
            base = now()
        until = base + dt.timedelta(days=days)
        self.bot.db.q("UPDATE treaties SET until=? WHERE id=?", until.isoformat(), tid)
        livepanel.touch(self.bot, inter.guild, PANEL)
        self.bot.db.gdel(inter.guild, f"treaty:rem:{tid}")
        await inter.response.edit_message(view=None)
        await inter.followup.send(f"✅ Договор №{tid} продлён до {discord.utils.format_dt(until, 'D')} "
                                  f"({inter.user.mention}).")
        await self.update_board(inter.guild)

    @tasks.loop(hours=6)
    @guarded
    async def expire(self):
        try:
            await self.remind_treaties()
        except Exception:
            log.exception("Напоминания о договорах")
        for t in self.bot.db.all("SELECT * FROM treaties WHERE active=1 AND until IS NOT NULL AND until<?", now_iso()):
            self.bot.db.q("UPDATE treaties SET active=0 WHERE id=?", t["id"])
            for g in filter(None, [self.bot.get_guild(t["guild_id"])]):
                c = self.bot.ch(g, "treaties")
                if c:
                    try:
                        await c.send(embed=self.bot.embed(f"⌛ Истёк договор №{t['id']}",
                                                          f"«{quote(t['title'])}» с **{quote(t['family'])}**", 0x757575, g))
                    except discord.HTTPException:
                        pass
                await self.update_board(g)

    @expire.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()


class TreatyExtend(discord.ui.DynamicItem[discord.ui.Button], template=r"tr:ext:(?P<id>\d+):(?P<d>\d+)"):
    def __init__(self, tid, days):
        super().__init__(discord.ui.Button(label=f"Продлить на {days} дн.", emoji="🔁",
                                           style=discord.ButtonStyle.success, custom_id=f"tr:ext:{tid}:{days}"))
        self.tid, self.days = int(tid), int(days)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["id"], match["d"])

    async def callback(self, inter: discord.Interaction):
        await inter.client.get_cog("Diplomacy").extend(inter, self.tid, self.days)


async def setup(bot):
    bot.add_view(DiploPanel())
    bot.add_dynamic_items(CloseButton, TreatyExtend)
    await bot.add_cog(Diplomacy(bot))
