# -*- coding: utf-8 -*-
"""Сайт: аватар бота на сервере семьи — блок для вкладки «Оформление» (avatar_block) и его кнопки. Рисует и ставит core/botface.
Подмешивается в Web."""
import asyncio
import hmac
import urllib.parse

from aiohttp import web

from core.webform import form as read_form

from . import botface, config, design, livepanel, newsart, uploads

KINDS = {"style": "в стиле панелей", "emblem": "свой герб", "upload": "своя картинка", "reset": "обычный"}


class FacePages:
    def face_theme(self, g):
        home = bool(self.bot.is_home(g))
        return design.load(self.bot.db, g.id, None, home, design.hexed(newsart.family_look(self.bot, g)[1]))

    async def face_emblem(self, g):
        """Герб семьи: своя картинка из оформления, у главного сервера — его герб, иначе иконка сервера. → байты или None."""
        name = self.face_theme(g).get("emblem")  # имя уже проверил design.clean — путь сюда не пройдёт
        for p in ([uploads.folder(g.id) / "design" / name] if name else []) + ([config.ASSETS / "family" / "crest.png"] if self.bot.is_home(g) else []):
            try:
                return await asyncio.to_thread(p.read_bytes)
            except OSError:
                pass
        if g.icon is None:
            return None
        try:
            return await asyncio.wait_for(g.icon.replace(size=512, format="png").read(), livepanel.AVA_SEC)
        except (*livepanel.NET, asyncio.TimeoutError, TypeError):
            return None

    async def face_png(self, g, kind):
        """→ (PNG, None) или (None, чего не хватает)."""
        emblem = await self.face_emblem(g) if kind == "emblem" else None
        if kind == "emblem" and not emblem:
            return None, "герба нет: загрузи его в оформлении панелей или поставь иконку сервера"
        return await asyncio.to_thread(botface.draw, self.face_theme(g), emblem), None

    def avatar_block(self, g, sess):
        """Карточка «Аватар бота на вашем сервере»: как сейчас, два готовых, своя картинка и обычный."""
        from cogs.web import csrf_of, esc
        me = g.me
        own = getattr(me, "guild_avatar", None)
        now = getattr(own or getattr(me, "display_avatar", None), "url", "")
        url, img = f"/g/{g.id}/face", 'width="96" height="96" loading="lazy" style="border-radius:50%;display:block;margin:0 auto 8px"'
        wait = botface.wait_text(self.bot.db, g.id)
        cells = [f'<div style="text-align:center"><img src="{esc(str(now))}" {img} alt="Аватар сейчас"><span class="pill">сейчас: {"свой" if own else "обычный"}</span></div>']
        for kind, label in (("style", "В стиле панелей"), ("emblem", "Свой герб")):
            if kind == "emblem" and not (g.icon or self.bot.is_home(g) or self.face_theme(g).get("emblem")):
                continue
            cells.append(f'<div style="text-align:center"><img src="{url}?kind={kind}" {img} alt="{label}"><button class="btn sm" name="do" value="{kind}" '
                         f'type="submit">{label}</button></div>')
        return (f'<div class="card"><h2>🎩 Аватар бота на вашем сервере</h2><p class="muted small">Меняется только у вас, на других серверах бот '
                f'прежний. Сменили оформление панелей — нажми кнопку ещё раз. Менять можно раз в {botface.GAP // 60} минут.</p>'
                + (f'<p class="muted small">⏳ {esc(wait[:1].upper() + wait[1:])}.</p>' if wait else "")
                + f'<form method="post" action="{url}" enctype="multipart/form-data"><input type="hidden" name="csrf" value="{csrf_of(sess)}">'
                f'<div style="display:flex;flex-wrap:wrap;gap:20px;align-items:flex-end">{"".join(cells)}</div>'
                f'<label class="f small" for="face-file">Своя картинка (PNG, JPG, GIF или WEBP, до 8 МБ; бот обрежет её до квадрата)</label>'
                '<input type="file" name="file" id="face-file" accept="image/*"><div class="btns"><button class="btn" name="do" value="upload" '
                'type="submit">⬆️ Загрузить</button><button class="btn ghost" name="do" value="reset" type="submit">↩️ Обычный</button></div></form></div>')

    async def h_face_pic(self, request):
        """Как будет выглядеть — картинка для карточки."""
        g = self.guild_for(request, self.need(request))
        kind = request.query.get("kind")
        png = (await self.face_png(g, kind))[0] if kind in ("style", "emblem") else None
        if not png:
            raise web.HTTPNotFound()
        return web.Response(body=png, content_type="image/png", headers={"Cache-Control": "no-store"})

    async def h_face(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.guild_for(request, sess)
        data = await read_form(request)

        def end(**q):
            return web.HTTPFound(f"/g/{g.id}?" + urllib.parse.urlencode({"tab": "design", **q}))
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise end(err="Форма устарела — обнови страницу")
        do, png, err = str(data.get("do") or ""), None, botface.wait_text(self.bot.db, g.id)
        if do not in KINDS:
            raise end(err="Не понял, какой аватар поставить")
        if not err and do == "upload":
            f = data.get("file")
            raw = f.file.read(uploads.MAX_BYTES + 1) if getattr(f, "file", None) else b""
            png, err = await asyncio.to_thread(botface.from_upload, raw) if raw else (None, "сначала выбери файл с картинкой")
        elif not err and do != "reset":
            png, err = await self.face_png(g, do)
        err = err or await botface.apply(self.bot, g, png)
        if err:
            raise end(err="Аватар не сменил: " + err)
        self.bot.spawn(self.announce(g, sess, [f"Аватар бота на сервере: {KINDS[do]}"]), name="web-announce")
        raise end(saved=f"Аватар бота: {KINDS[do]}. Discord покажет его в течение минуты")
