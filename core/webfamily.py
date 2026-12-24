# -*- coding: utf-8 -*-
"""Публичная страница семьи для набора (/f/<id>): включается галочкой во вкладке «Профиль семьи» (site:public).
Название, проект и сервер, текст «О семье», картинка, живые цифры (состав, войс за неделю), кнопка «Вступить» —
приглашение в Discord (бот создаёт сам один раз в канал «о семье» / «подать заявку», хранится в site:invite).
Ничего личного: ни ников, ни статистики людей — только общие цифры. Подмешивается в ког Web."""
import html
import time

import discord
from aiohttp import web
from discord.ext import commands

from . import stats, uploads
from .parse import as_id


def esc(x):
    return html.escape(str(x if x is not None else ""), quote=True)


def is_public(db, gid):
    return db.gget(gid, "site:public") == "1"


class FamilyPages:
    def public_families(self):
        return [g for g in self.bot.home_guilds if is_public(self.bot.db, g.id)]

    def public_family(self, request):
        """Семья страницы /f/<id> и её картинки: подключена и сама открыла страницу. Иначе — 404."""
        g = self.bot.get_guild(as_id(request.match_info.get("gid")) or 0)
        if not g or g not in self.bot.home_guilds or not is_public(self.bot.db, g.id):
            raise web.HTTPNotFound()
        return g

    def invite_reset(self, g):
        """Приглашение отозвали или канал удалили, страницу выключили: старый код забыть, на новый — новая попытка."""
        self.bot.db.gdel(g.id, "site:invite")
        self.inv_try.pop(g.id, None)

    @commands.Cog.listener("on_invite_delete")
    async def family_invite_gone(self, invite):
        g = invite.guild
        if g is not None and self.bot.db.gget(g.id, "site:invite") == invite.code:
            self.invite_reset(g)

    @commands.Cog.listener("on_guild_channel_delete")
    async def family_channel_gone(self, channel):
        """Вместе с каналом Discord удаляет и его приглашения — проверим своё при следующем открытии страницы."""
        self.inv_try.pop(channel.guild.id, None)

    async def invite_for(self, g):
        """Постоянное приглашение семьи (создаём один раз). Нет прав — None. Страницу открывает кто угодно и сколько угодно,
        поэтому в Discord ходим редко: живо ли приглашение — раз в сутки, не вышло создать — повтор через час."""
        code = self.bot.db.gget(g.id, "site:invite")
        now = time.monotonic()
        if now < self.inv_try.get(g.id, float("-inf")):
            return f"https://discord.gg/{code}" if code else None
        self.inv_try[g.id] = now + (86400 if code else 3600)
        if code:
            try:
                await self.bot.fetch_invite(code, with_counts=False)
                return f"https://discord.gg/{code}"
            except discord.NotFound:
                self.bot.db.gdel(g.id, "site:invite")  # отозвали, пока бот не видел, — сделаем новое
            except (discord.HTTPException, OSError, TypeError):
                return f"https://discord.gg/{code}"
        ch = self.bot.ch(g, "welcome") or self.bot.ch(g, "apply") or getattr(g, "system_channel", None)
        if not ch or not ch.permissions_for(g.me).create_instant_invite:
            return None
        try:
            inv = await ch.create_invite(max_age=0, max_uses=0, unique=False, reason="Публичная страница семьи на сайте")
        except (discord.HTTPException, AttributeError):
            return None
        self.bot.db.gset(g.id, "site:invite", inv.code)
        self.inv_try[g.id] = now + 86400
        return inv.url

    def family_numbers(self, g):
        now = time.time()
        frm = now - 7 * 86400
        tot = stats.totals(self.bot.db, g.id, frm, now, extra=stats.live_sessions(self.bot, g, frm, now))
        fam = {m.id for m in self.bot.family_members(g)}
        voice = sum(d["voice"] for u, d in tot.items() if u in fam)
        active = sum(1 for u, d in tot.items() if u in fam and (d["voice"] or d["msgs"]))
        online = sum(1 for vc in getattr(g, "voice_channels", []) or [] for m in getattr(vc, "members", []) or []
                     if m.id in fam)
        return {"members": len(fam), "voice": voice, "active": active, "online": online}

    async def h_family(self, request):
        from cogs.web import page
        g = self.public_family(request)
        p = self.bot.family(g)
        welcome = self.bot.welcome_text(g)
        n = self.recall(("family", g.id), 60, lambda: self.family_numbers(g))
        inv = await self.invite_for(g)
        pic = uploads.resolve(self.bot.db, g.id, "welcome")
        img = f'<img class="fam-img" src="/f/{g.id}/img" alt="">' if pic else ""
        icon = f'<img class="fam-ic" src="{esc(g.icon.url)}" alt="">' if getattr(g, "icon", None) else \
            '<div class="fam-ic">🏛</div>'
        try:
            from core import projects
            proj = projects.info(self.bot.db, g.id)["name"]
        except Exception:  # noqa: BLE001
            proj = ""
        nums = "".join(f'<div><b>{v}</b><span>{esc(k)}</span></div>' for k, v in (
            ("в семье", n["members"]), ("активных за неделю", n["active"]),
            ("часов в войсе за неделю", n["voice"] // 3600), ("в войсе сейчас", n["online"])))
        btn = (f'<a class="btn discord" href="{esc(inv)}" target="_blank" rel="noopener">🚪 Вступить в семью</a>' if inv
               else '<span class="muted">Приглашение пока не готово — у бота нет права создавать приглашения.</span>')
        body = (f'<div class="hero fam"><div class="glow"></div>{icon}<h1>{esc(p["title"] or p["name"])}</h1>'
                f'<p class="lead">Семья {esc(p["gen"])} · {esc(proj)} · сервер {esc(p["server"])}</p>'
                f'<div class="nums">{nums}</div><div class="cta">{btn}</div></div>'
                f'<div class="card fam-text">{img}<div style="white-space:pre-wrap">{esc(welcome)}</div></div>'
                '<p class="muted small center">Страница сделана ботом-помощником семьи. Цифры — живые, обновляются сами.</p>')
        return self.html(page(p["name"], body, self.session(request), self.bot_name(), self.invite()))

    async def h_family_img(self, request):
        g = self.public_family(request)
        pic = uploads.resolve(self.bot.db, g.id, "welcome")
        if not pic:
            raise web.HTTPNotFound()
        return web.FileResponse(pic[0], headers={"Cache-Control": "public, max-age=600"})

    def families_block(self):
        fams = self.public_families()
        if not fams:
            return ""
        cards = "".join(
            f'<a class="card srv" href="/f/{g.id}">' +
            (f'<img src="{esc(g.icon.url)}" alt="">' if getattr(g, "icon", None) else '<div class="gi">🏛</div>') +
            f'<div><b>{esc(self.bot.family(g)["name"])}</b><div class="muted small">{g.member_count or 0} участников · '
            f'{esc(self.bot.family(g)["server"])}</div></div><span class="btn ghost go">Смотреть</span></a>'
            for g in fams)
        return f'<h2 class="section center">Семьи с нашим ботом</h2><div class="grid">{cards}</div>'


CSS = """
.fam .fam-ic{width:96px;height:96px;border-radius:28px;margin:0 auto 18px;display:grid;place-items:center;font-size:44px;
 object-fit:cover;background:var(--panel2);box-shadow:0 20px 60px rgba(217,178,95,.3);animation:float 4s ease-in-out infinite}
.fam-text{font-size:16px;line-height:1.7}.fam-img{display:block;max-width:100%;max-height:420px;margin:0 auto 18px;
 border-radius:14px}
"""
