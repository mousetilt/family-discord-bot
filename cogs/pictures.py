# -*- coding: utf-8 -*-
"""«Швейцар, нарисуй…» — картинки по описанию, и правка готовых: ответить на фото «Швейцар, сделай кроссовки розовыми»
(сервисы и лимиты — core/imagine.py). Рисование — в фоне, под картинкой постоянные кнопки: ещё вариант · изменить ·
опубликовать в объявлениях · убрать (заказчик, автор исходного фото, руководство).
Исходник не храним: помним сообщение, где он лежит (src_*), и берём его оттуда заново."""
import asyncio
import io
import logging
import time
import urllib.parse

import aiohttp
import discord
from discord.ext import commands

from core import config, imagine, vision

log = logging.getLogger("family-bot.pictures")

SCHEMA = """CREATE TABLE IF NOT EXISTS pictures(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, prompt TEXT, shape TEXT,
    title TEXT, ts INTEGER);"""
COLUMNS = {"src_channel": "INTEGER", "src_msg": "INTEGER", "src_user": "INTEGER"}  # откуда фото для правки
PUBLISHERS = config.LEAD + ["events"]  # как объявления
FREE_CAP = 20    # картинок в день семье без своего ключа: запасной сервис один на всех
HOST_CAP = 30    # …и семье на подписке, которая рисует ключом хоста


class Source:
    """Картинка в сообщении: вложение или эмбед (наши рисунки — эмбед). Читаем только с серверов Discord."""

    def __init__(self, message, att=None, url=None):
        self.channel_id = getattr(getattr(message, "channel", None), "id", None)
        self.msg_id, self.user_id = getattr(message, "id", None), getattr(getattr(message, "author", None), "id", None)
        self.att, self.url = att, url

    async def read(self, bot):
        if self.att is not None:
            if (getattr(self.att, "size", 0) or 0) > imagine.MAX_BYTES:
                raise imagine.ImageError("Картинка больше 8 МБ — пришли поменьше.")
            return await self.att.read()
        return await bot.http.get_from_cdn(self.url)


def picture_in(message):
    """Source первой картинки сообщения или None."""
    for a in getattr(message, "attachments", None) or []:
        if (getattr(a, "content_type", None) or "").split(";")[0].strip().lower() in vision.IMAGE_TYPES:
            return Source(message, att=a)
    for e in getattr(message, "embeds", None) or []:
        for pic in (e.image, e.thumbnail):
            for url in (getattr(pic, "url", None), getattr(pic, "proxy_url", None)):
                if isinstance(url, str) and urllib.parse.urlsplit(url).hostname in imagine.CDN:
                    return Source(message, url=url)
    return None


async def find_picture(ctx):
    """Картинка, о которой говорит человек: в самом сообщении или в том, на которое он ответил."""
    own = picture_in(ctx)
    if own:
        return own
    ref = getattr(ctx, "reference", None)
    mid = getattr(ref, "message_id", None)
    if not mid:
        return None
    msg = getattr(ref, "resolved", None) or getattr(ref, "cached_message", None)
    if not isinstance(msg, discord.Message):
        if isinstance(msg, discord.DeletedReferencedMessage):
            return None
        try:
            msg = await ctx.channel.fetch_message(mid)
        except (discord.HTTPException, AttributeError):
            return None
    return picture_in(msg)


class EditModal(discord.ui.Modal, title="Что изменить?"):
    text = discord.ui.TextInput(label="Изменения", style=discord.TextStyle.paragraph, max_length=400,
                                placeholder="Сделай ночь, добавь дождь и красные машины")

    def __init__(self, cog, row):
        super().__init__()
        self.cog, self.row = cog, row

    async def on_submit(self, inter: discord.Interaction):
        await self.cog.again(inter, self.row, str(self.text.value))


class PicButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pic:(?P<id>\d+):(?P<act>again|edit|pub|del)"):
    LABELS = {"again": ("Ещё вариант", "🔄"), "edit": ("Изменить", "✏️"), "pub": ("Опубликовать", "📢"),
              "del": ("Убрать", "🗑️")}

    def __init__(self, pic_id, act):
        label, emoji = self.LABELS[act]
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=discord.ButtonStyle.secondary,
                                           custom_id=f"pic:{pic_id}:{act}"))
        self.pic_id, self.act = pic_id, act

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(int(match["id"]), match["act"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Pictures")
        row = cog.row(self.pic_id) if cog else None
        if not row:
            return await inter.response.send_message("Эта картинка уже не в базе — попроси нарисовать заново.",
                                                     ephemeral=True)
        if self.act == "pub":
            return await cog.publish(inter, row)
        if self.act == "del":
            return await cog.remove(inter, row)
        err = cog.refuse(inter, row)
        if err:
            return await inter.response.send_message(err, ephemeral=True)
        if self.act == "edit":
            return await inter.response.send_modal(EditModal(cog, row))
        await cog.again(inter, row)


def pic_view(pic_id):
    v = discord.ui.View(timeout=None)
    for act in ("again", "edit", "pub", "del"):
        v.add_item(PicButton(pic_id, act))
    return v


class Pictures(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.busy = set()  # (guild_id, user_id) — рисуем по одной на человека
        if getattr(bot, "db", None) is not None:
            bot.db.c.executescript(SCHEMA)
            have = {r["name"] for r in bot.db.all("PRAGMA table_info(pictures)")}
            for col, typ in COLUMNS.items():
                if col not in have:
                    bot.db.q(f"ALTER TABLE pictures ADD COLUMN {col} {typ}")

    def row(self, pic_id):
        return self.bot.db.one("SELECT * FROM pictures WHERE id=?", pic_id)

    # ---------- права и лимиты ----------
    def creds(self, guild):
        """Ключ Cloudflare: свой у семьи; на подписке — ключ главного сервера. → (ключ или None, свой ли)."""
        own = imagine.creds(self.bot.db, guild.id)
        if own:
            return own, True
        home = self.bot.home_id
        if home and home != guild.id and self.bot.plan(guild) in ("plus", "pro"):
            return imagine.creds(self.bot.db, home), False
        return None, False

    def limit(self, guild):
        n = self.bot.num(guild, "image_daily")
        cf, own = self.creds(guild)
        return n if own else min(n, HOST_CAP if cf else FREE_CAP)

    def deny(self, guild, member):
        """Почему сейчас нельзя (текст) или None."""
        if member is None or not self.bot.has(member, config.FAMILY_PLUS):
            return "⛔ Рисую только для семьи."
        if not self.bot.feature(guild, "assistant:image"):
            return "🎨 Рисование у семьи выключено (сайт → «Модули» → Швейцар в чате)."
        if (guild.id, member.id) in self.busy:
            return "🎨 Я ещё рисую твою прошлую картинку — дождись её."
        boss = self.bot.has(member, config.LEAD + ["senior"])
        mine = self.bot.num(guild, "image_person")
        if not boss and not mine:
            return "⛔ В этой семье картинки заказывает только руководство."
        if not boss and imagine.used(self.bot.db, guild.id, member.id) >= mine:
            return f"🎨 Твой лимит на сегодня исчерпан ({mine} в день). Завтра нарисую ещё."
        if imagine.used(self.bot.db, guild.id) >= self.limit(guild):
            return "🎨 Картинки семьи на сегодня кончились. Завтра снова можно."
        return None

    def take(self, guild, member):
        """Проверить и сразу занять место — одним шагом, без await: быстрые нажатия лимит не обойдут. → отказ или None.
        Занятое возвращает `free` (рисование — само)."""
        err = self.deny(guild, member)
        if not err:
            self.busy.add((guild.id, member.id))
            imagine.bump(self.bot.db, guild.id, member.id)
        return err

    def free(self, guild, member, back=True):
        self.busy.discard((guild.id, member.id))
        if back:
            imagine.bump(self.bot.db, guild.id, member.id, -1)

    def take_cover(self, guild):
        """Место под картинку для обложки новости — из того же дневного лимита семьи. → можно ли рисовать."""
        if imagine.used(self.bot.db, guild.id) >= self.limit(guild):
            return False
        imagine.bump(self.bot.db, guild.id)
        return True

    def refuse(self, inter, row):
        g = self.bot.get_guild(row["guild_id"])
        m = g.get_member(inter.user.id) if g else None
        if m is None or (m.id != row["user_id"] and not self.bot.has(m, config.LEAD)):
            return "⛔ Менять картинку может тот, кто её заказал, или руководство."
        return self.deny(g, m)

    # ---------- рисование ----------
    def start(self, channel, member, text):
        """Из речи: запустить рисование в фоне → строка для ответа."""
        err = self.take(member.guild, member)
        if err:
            return "❌ " + err
        self.bot.spawn(self.paint(channel, member, text=text))
        return "🎨 Картинка будет здесь через минуту"

    async def start_edit(self, ctx, member, text):
        """Из речи: «поменяй ему кроссовки на розовые» ответом на фото → строка для ответа."""
        err, src = self.take(member.guild, member), None
        if err:
            return "❌ " + err
        try:
            src = await find_picture(ctx)
        finally:
            if src is None or not self.creds(member.guild)[0]:
                self.free(member.guild, member)
        if src is None:
            return ("❌ Не вижу, какую картинку править. Ответь на сообщение с фото: «Швейцар, сделай кроссовки розовыми» — "
                    "или приложи фото к просьбе.")
        if not self.creds(member.guild)[0]:
            return "❌ " + imagine.NO_KEY
        self.bot.spawn(self.paint(ctx.channel, member, text=text, src=src))
        return "🎨 Исправленная картинка будет здесь через минуту"

    async def redo(self, member, text, src, prompt=None):
        """Правка фото → (описание, байты, сервис). prompt — повторить готовое задание («Ещё вариант»)."""
        cf = self.creds(member.guild)[0]
        if not cf:
            raise imagine.ImageError(imagine.NO_KEY)
        small, w, h = await asyncio.to_thread(imagine.prepare, await src.read(self.bot))
        spec = prompt or await imagine.compose_edit(self.bot.ai_for(member.guild), text, small)
        try:
            return spec, await imagine.cloudflare_edit(*cf, spec["prompt"], small, w, h), "Cloudflare"
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise imagine.ImageError("Сервис картинок не отвечает. Попробуй через пару минут.") from e

    async def source_of(self, guild, row):
        """Исходное фото прошлой правки — из того же сообщения; удалено или не видно — ошибка для человека."""
        c = guild.get_channel_or_thread(row["src_channel"]) or self.bot.get_channel(row["src_channel"])
        try:
            src = picture_in(await c.fetch_message(row["src_msg"])) if c else None
        except discord.HTTPException:
            src = None
        if src is None:
            raise imagine.ImageError("Исходное фото уже удалили — пришли его заново.")
        return src

    async def paint(self, channel, member, text=None, base=None, src=None):
        bot, g, msg, done = self.bot, member.guild, None, False
        try:
            msg = await channel.send("🎨 Рисую…")
            if src is None and base is not None and not text and base["src_msg"]:
                src = await self.source_of(g, base)  # «Ещё вариант» правки — снова из исходного фото
            if src is not None:
                old = {k: base[k] for k in ("prompt", "shape", "title")} if base is not None and not text else None
                spec, data, service = await self.redo(member, text, src, old)
            elif text:
                spec = await imagine.compose(bot.ai_for(g), text, base["prompt"] if base else None)
            else:
                spec = {k: base[k] for k in ("prompt", "shape", "title")}
            if src is None:
                data, service = await imagine.draw(
                    spec["prompt"], spec["shape"], self.creds(g)[0],
                    lambda n: self.tell(channel, msg, f"🎨 Сервис картинок сбоит, пробую ещё раз ({n} из "
                                                      f"{imagine.POLL_TRIES}). Подожди минуту…"))
            # чьё фото в основе: у правки нашей же картинки — автор самого первого снимка
            whose = (base["src_user"] if base is not None and base["src_user"] else src.user_id) if src else None
            pid = bot.db.q("INSERT INTO pictures(guild_id, user_id, prompt, shape, title, ts, src_channel, src_msg, src_user) "
                           "VALUES(?,?,?,?,?,?,?,?,?)", g.id, member.id, spec["prompt"], spec["shape"], spec["title"],
                           int(time.time()), src.channel_id if src else None, src.msg_id if src else None,
                           whose).lastrowid
            e = bot.embed(f"🎨 {spec['title']}", None, config.COLOR, g)
            e.set_image(url="attachment://picture.jpg")
            e.set_footer(text=f"{'Изменено' if src else 'Нарисовал'} ИИ ({service}) · заказ: {member.display_name}")
            await msg.edit(content=None, embed=e, attachments=[discord.File(io.BytesIO(data), "picture.jpg")],
                           view=pic_view(pid))
            done = True
        except imagine.ImageError as e:
            await self.tell(channel, msg, f"🎨 {e}")
        except discord.HTTPException as e:
            log.warning("Картинка не отправлена: %s", str(e)[:150])
            await self.tell(channel, msg, "🎨 Не смог отправить картинку — проверь, есть ли у меня здесь право "
                                          "«Прикреплять файлы».")
        except Exception:
            log.exception("Картинка не нарисована")
            await self.tell(channel, msg, "🎨 Что-то сломалось, картинки не будет. Попробуй ещё раз.")
        finally:
            self.free(g, member, back=not done)

    @staticmethod
    async def tell(channel, msg, text):
        try:
            await (msg.edit(content=text) if msg else channel.send(text))
        except discord.HTTPException:
            pass

    async def again(self, inter, row, text=None):
        g = self.bot.get_guild(row["guild_id"])
        member = g.get_member(inter.user.id) if g else None
        err = self.refuse(inter, row) or self.take(g, member)  # пока окно было открыто, лимит мог кончиться
        if err:
            return await inter.response.send_message(err, ephemeral=True)
        started = False
        try:
            await inter.response.send_message("🎨 Принял, рисую.", ephemeral=True)
            # «Изменить» — правим саму картинку (есть ключ); без ключа рисуем заново по исправленному описанию
            src = picture_in(inter.message) if text and self.creds(g)[0] else None
            if text and src is None and row["src_msg"]:
                src = await self.source_of_safe(g, row)
            self.bot.spawn(self.paint(inter.channel, member, text=text, base=row, src=src))
            started = True
        finally:
            if not started:
                self.free(g, member)

    async def source_of_safe(self, guild, row):
        try:
            return await self.source_of(guild, row)
        except imagine.ImageError:
            return None

    async def remove(self, inter, row):
        """«Убрать»: заказчик, тот, чьё фото в основе, или руководство."""
        g = self.bot.get_guild(row["guild_id"])
        m = g.get_member(inter.user.id) if g else None
        if m is None or (m.id not in (row["user_id"], row["src_user"]) and not self.bot.has(m, config.LEAD)):
            return await inter.response.send_message("⛔ Убрать может тот, кто заказал, автор исходного фото или "
                                                     "руководство.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        try:
            await inter.message.delete()
        except discord.HTTPException:
            return await inter.followup.send("❌ Не смог удалить сообщение.", ephemeral=True)
        self.bot.db.q("DELETE FROM pictures WHERE id=?", row["id"])
        await inter.followup.send("🗑️ Убрал.", ephemeral=True)

    # ---------- публикация ----------
    async def publish(self, inter, row):
        bot = self.bot
        g = bot.get_guild(row["guild_id"])
        m = g.get_member(inter.user.id) if g else None
        if m is None or not bot.has(m, PUBLISHERS):
            return await inter.response.send_message("⛔ Публиковать в объявлениях могут руководство и организаторы.",
                                                     ephemeral=True)
        c = bot.ch(g, "news")
        if c is None:
            return await inter.response.send_message("❌ У семьи не назначен канал объявлений.", ephemeral=True)
        files = inter.message.attachments if inter.message else []
        url = inter.message.embeds[0].image.url if inter.message and inter.message.embeds else None
        if not files and not url:
            return await inter.response.send_message("❌ Не нашёл саму картинку в сообщении.", ephemeral=True)
        await inter.response.defer(ephemeral=True)
        try:
            if files:
                data = await files[0].read()
            else:
                data = await bot.http.get_from_cdn(url)
            e = bot.embed(f"🎨 {row['title']}", None, config.GOLD, g)
            e.set_image(url="attachment://picture.jpg")
            e.set_author(name=m.display_name, icon_url=m.display_avatar.url)
            await c.send(embed=e, file=discord.File(io.BytesIO(data), "picture.jpg"))
        except discord.HTTPException as ex:
            log.warning("Картинка не опубликована: %s", str(ex)[:150])
            return await inter.followup.send(f"❌ Не смог опубликовать в {c.mention} — проверь мои права в канале.",
                                             ephemeral=True)
        await inter.followup.send(f"📢 Опубликовал в {c.mention}.", ephemeral=True)


async def setup(bot):
    bot.add_dynamic_items(PicButton)
    await bot.add_cog(Pictures(bot))
