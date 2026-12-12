# -*- coding: utf-8 -*-
"""«Швейцар, нарисуй…» — картинки по описанию (сервисы и лимиты — core/imagine.py).
Рисование — в фоне, под картинкой постоянные кнопки: ещё вариант · изменить · опубликовать в объявлениях."""
import io
import logging
import time

import discord
from discord.ext import commands

from core import config, imagine

log = logging.getLogger("family-bot.pictures")

SCHEMA = """CREATE TABLE IF NOT EXISTS pictures(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL, prompt TEXT, shape TEXT,
    title TEXT, ts INTEGER);"""
PUBLISHERS = config.LEAD + ["events"]  # как объявления
FREE_CAP = 20    # картинок в день семье без своего ключа: запасной сервис один на всех
HOST_CAP = 30    # …и семье на подписке, которая рисует ключом хоста


class EditModal(discord.ui.Modal, title="Что изменить?"):
    text = discord.ui.TextInput(label="Изменения", style=discord.TextStyle.paragraph, max_length=400,
                                placeholder="Сделай ночь, добавь дождь и красные машины")

    def __init__(self, cog, row):
        super().__init__()
        self.cog, self.row = cog, row

    async def on_submit(self, inter: discord.Interaction):
        await self.cog.again(inter, self.row, str(self.text.value))


class PicButton(discord.ui.DynamicItem[discord.ui.Button], template=r"pic:(?P<id>\d+):(?P<act>again|edit|pub)"):
    LABELS = {"again": ("Ещё вариант", "🔄"), "edit": ("Изменить", "✏️"), "pub": ("Опубликовать", "📢")}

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
        err = cog.refuse(inter, row)
        if err:
            return await inter.response.send_message(err, ephemeral=True)
        if self.act == "edit":
            return await inter.response.send_modal(EditModal(cog, row))
        await cog.again(inter, row)


def pic_view(pic_id):
    v = discord.ui.View(timeout=None)
    for act in ("again", "edit", "pub"):
        v.add_item(PicButton(pic_id, act))
    return v


class Pictures(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.busy = set()  # (guild_id, user_id) — рисуем по одной на человека
        if getattr(bot, "db", None) is not None:
            bot.db.c.executescript(SCHEMA)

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

    def refuse(self, inter, row):
        g = self.bot.get_guild(row["guild_id"])
        m = g.get_member(inter.user.id) if g else None
        if m is None or (m.id != row["user_id"] and not self.bot.has(m, config.LEAD)):
            return "⛔ Менять картинку может тот, кто её заказал, или руководство."
        return self.deny(g, m)

    # ---------- рисование ----------
    def start(self, channel, member, text):
        """Из речи: запустить рисование в фоне → строка для ответа."""
        err = self.deny(member.guild, member)
        if err:
            return "❌ " + err
        self.spawn(channel, member, text=text)
        return "🎨 Картинка будет здесь через минуту"

    def spawn(self, channel, member, **kw):
        g = member.guild
        self.busy.add((g.id, member.id))
        imagine.bump(self.bot.db, g.id, member.id)  # место занимаем сразу, не вышло — вернём
        self.bot.spawn(self.paint(channel, member, **kw))

    async def paint(self, channel, member, text=None, base=None):
        bot, g, msg, done = self.bot, member.guild, None, False
        try:
            msg = await channel.send("🎨 Рисую…")
            if text:
                spec = await imagine.compose(bot.ai_for(g), text, base["prompt"] if base else None)
            else:
                spec = {k: base[k] for k in ("prompt", "shape", "title")}
            data, service = await imagine.draw(spec["prompt"], spec["shape"], self.creds(g)[0])
            pid = bot.db.q("INSERT INTO pictures(guild_id, user_id, prompt, shape, title, ts) VALUES(?,?,?,?,?,?)", g.id,
                           member.id, spec["prompt"], spec["shape"], spec["title"], int(time.time())).lastrowid
            e = bot.embed(f"🎨 {spec['title']}", None, config.COLOR, g)
            e.set_image(url="attachment://picture.jpg")
            e.set_footer(text=f"Нарисовал ИИ ({service}) · заказ: {member.display_name}")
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
            self.busy.discard((g.id, member.id))
            if not done:
                imagine.bump(bot.db, g.id, member.id, -1)

    @staticmethod
    async def tell(channel, msg, text):
        try:
            await (msg.edit(content=text) if msg else channel.send(text))
        except discord.HTTPException:
            pass

    async def again(self, inter, row, text=None):
        err = self.refuse(inter, row)  # пока окно было открыто, лимит мог кончиться
        if err:
            return await inter.response.send_message(err, ephemeral=True)
        await inter.response.send_message("🎨 Принял, рисую.", ephemeral=True)
        member = self.bot.get_guild(row["guild_id"]).get_member(inter.user.id)
        self.spawn(inter.channel, member, text=text, base=row)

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
