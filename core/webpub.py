# -*- coding: utf-8 -*-
"""Публичные страницы сайта-панели (как у больших ботов): команды с поиском, частые вопросы, «что нового», статус,
поддержка (обращение → владельцу бота в ЛС, ответ — с сайта, приходит человеку в ЛС), конфиденциальность и условия.
Подмешивается в ког Web (cogs/web.py): методы используют self.bot, self.html, self.session, page()."""
import asyncio
import html
import logging
import time

import discord

from core import privacy
from core.parse import as_id
from core.webform import form as read_form

log = logging.getLogger("family-bot.webpub")
TICKETS = 20  # обращений на странице админки

DM_MAX = 1950  # знаков в личном сообщении: у Discord предел 2000
NOTIFY_PAUSES = (0, 60, 600)  # обращение не дошло до разработчика — ещё две попытки, через минуту и через 10
DM_CLOSED = "у человека закрыта личка или нет общего сервера с ботом"

SUPPORT_GAP = 600  # одно обращение от человека — не чаще раза в 10 минут
SUPPORT_SCHEMA = """CREATE TABLE IF NOT EXISTS web_tickets(
    id INTEGER PRIMARY KEY AUTOINCREMENT, user_id INTEGER NOT NULL, user_name TEXT, guild_id INTEGER, topic TEXT,
    text TEXT NOT NULL, ts INTEGER NOT NULL, answer TEXT, answered_by INTEGER, answered_ts INTEGER);"""
TOPICS = {"bug": "🐞 Ошибка / не работает", "idea": "💡 Идея / пожелание", "setup": "⚙️ Помощь с настройкой",
          "other": "💬 Другое"}

FAQ = [
    ("Бот бесплатный?",
     "Да. ИИ работает на бесплатных ключах Groq и Google Gemini — их семья получает сама за минуту (ссылки — во "
     "вкладке «ИИ» панели). Платное — только по желанию: тариф «Плюс» (ИИ без своих ключей), тариф «Про» (ещё и Claude) "
     "или свой ключ Claude."),
    ("Как добавить бота на сервер?",
     "Нажми «➕ Добавить на сервер» вверху или войди через Discord — на главной будут серверы, где ты владелец или "
     "администратор, с кнопкой «Добавить». Discord спросит, какие права дать боту."),
    ("Бот добавлен, но почти ничего не делает",
     "Так и задумано: на новом сервере бот ничего не меняет сам. Владелец сервера пишет в Discord "
     "<code>/семья подключить</code> (или «🚀 Настроить» на сайте), дальше — <code>/настройка</code> (мастер: роли, каналы, модули, ИИ) "
     "или всё то же самое на этом сайте."),
    ("Кто может управлять ботом на сайте?",
     "Владелец сервера, Глава и заместитель (роли можно привязать свои — вкладка «Роли»). Остальные видят только "
     "общие страницы."),
    ("У нас свои роли и каналы, другая игра",
     "Ничего пересоздавать не нужно. Во вкладке «Роли» укажи, какая ваша роль — Глава, старший состав и т.д. (можно "
     "несколько ролей одного уровня), во вкладке «Каналы» — какие ваши каналы для чего. Привязанное бот не "
     "переименовывает и права не трогает. Название игры — «Профиль семьи» → «Проект»."),
    ("Почему Швейцар не отвечает в чате?",
     "Проверь: 1) обращаешься по имени («Швейцар, …») или ответом на его сообщение; 2) модуль «Швейцар в чате» "
     "включён (вкладка «Модули»); 3) у семьи есть ключ ИИ (вкладка «ИИ»); 4) у бота есть право писать в канал. "
     "Вкладка «Проверка» покажет, что не так."),
    ("Как работает голосовой Швейцар?",
     "Команда <code>/швейцар</code> в Discord — бот заходит в войс и слушает, распознаёт речь через бесплатный "
     "Whisper (нужен ключ Groq). Обращение — «Швейцар, …»."),
    ("Можно поменять тексты, правила, вопросы анкеты?",
     "Да — вкладка «Тексты». Сроки, лимиты и пороги — «Числа». Любую функцию можно выключить — «Модули»."),
    ("Как отмечать контракты компании?",
     "Взяли контракт — нажми его кнопку на панели компании, сдали — нажми ещё раз. Можно и словами: «мы взяли рыбу», «мы сдали рыбу». Швейцар посчитает рейтинг и перерыв, а на "
     "«что по контрактам?» ответит, какие уже можно брать и почём закупать товар. Кончился перерыв — "
     "бот сам позовёт в общем чате роль «📋 Контракты»: она у всей семьи, снять или вернуть её можно кнопкой в канале уведомлений."),
    ("Что бот хранит обо мне?",
     "Активность (войс, сообщения), выговоры, заявки, заметки Швейцара, а если включены журнал, модерация и протоколы "
     "собраний — ещё и тексты оттуда. Что, зачем и сколько дней — на странице «Конфиденциальность». Свои заметки можно стереть: <code>/помощник забудь_меня</code>."),
    ("Как отключить бота от семьи?",
     "<code>/семья отключить</code> — бот перестаёт работать на сервере, данные сохраняются (можно вернуть). Удалить "
     "всё — напиши в поддержку."),
    ("Команды не видны или «Приложение не отвечает»",
     "Перезапусти Discord (Ctrl+R) — список команд обновляется. Если бот не отвечает — смотри «Статус»: при "
     "обновлении он перезапускается и пару минут молчит."),
    ("Нашёл ошибку или есть идея",
     "Страница «Поддержка» — обращение сразу приходит разработчику, ответ придёт тебе в ЛС от бота."),
]


def clip(text, n, end="…"):
    """Текст не длиннее n знаков; обрезанный — с пометкой."""
    text = str(text or "")
    return text if len(text) <= n else text[:max(0, n - len(end))] + end


def esc(x):
    return html.escape(str(x if x is not None else ""), quote=True)


class PublicPages:
    """Методы публичных страниц для кога Web."""

    def pub(self, title, body, request, status=200):
        from cogs.web import page
        return self.html(page(title, body, self.session(request), self.bot_name(), self.invite()), status)

    # ---------- команды ----------
    def command_list(self):
        out = []
        try:
            cmds = list(self.bot.tree.get_commands())
        except Exception:  # noqa: BLE001
            return out

        def walk(c, prefix=""):
            subs = getattr(c, "commands", None)
            name = f"{prefix}{c.name}"
            if subs:
                for sc in subs:
                    walk(sc, name + " ")
            elif isinstance(c, discord.app_commands.Command):
                admin = bool(getattr(c, "default_permissions", None)) or bool(
                    getattr(getattr(c, "parent", None), "default_permissions", None))
                out.append((name, c.description or "", admin))
        for c in cmds:
            if isinstance(c, (discord.app_commands.Command, discord.app_commands.Group)):
                walk(c)
        return sorted(out)

    async def h_commands(self, request):
        cmds = self.command_list()
        rows = "".join(f'<tr class="cmd"><td><code>/{esc(n)}</code></td><td>{esc(d)}</td><td>'
                       f'{"<span class=pill>руководство</span>" if a else ""}</td></tr>' for n, d, a in cmds)
        body = (f'<h1>📖 Команды</h1><p class="muted">Всего: {len(cmds)}. Большинство действий можно сказать словами: '
                '«Швейцар, …» — бот сам поймёт, какую команду выполнить.</p><div class="card"><input type="text" '
                'id="cmdq" placeholder="🔎 Поиск: выговор, казна, музыка…" oninput="filt(this.value)"><div class="tbl" '
                f'style="margin-top:12px"><table><tr><th>Команда</th><th>Что делает</th><th></th></tr>{rows}</table>'
                '</div></div><script>function filt(q){q=q.toLowerCase();document.querySelectorAll("tr.cmd").forEach('
                'function(r){r.style.display=r.innerText.toLowerCase().indexOf(q)<0?"none":""})}</script>')
        return self.pub("Команды", body, request)

    # ---------- частые вопросы ----------
    async def h_faq(self, request):
        items = "".join(f'<details class="card faq"><summary>{esc(q)}</summary><p class="muted">{a}</p></details>'
                        for q, a in FAQ)
        body = (f'<h1>❓ Частые вопросы</h1>{items}<div class="card"><h2>Не нашёл ответ?</h2><p class="muted">Напиши — '
                'ответ придёт в ЛС от бота.</p><a class="btn" href="/support">✉️ В поддержку</a></div>')
        return self.pub("Частые вопросы", body, request)

    # ---------- что нового ----------
    async def h_changelog(self, request):
        from cogs.maintenance import load_changelog
        parts = []
        for e in load_changelog()[:40]:
            lis = "".join(f"<li>{esc(x)}</li>" for x in (e.get("added") or []))
            fx = "".join(f"<li>{esc(x)}</li>" for x in (e.get("fixed") or []))
            parts.append(f'<div class="card"><div class="mod-h"><h2>{esc(e.get("title", ""))}</h2><span class="pill">'
                         f'{esc(e["v"])}</span></div>' + (f"<ul>{lis}</ul>" if lis else "") +
                         (f'<div class="muted small">Исправлено:</div><ul class="muted">{fx}</ul>' if fx else "") +
                         "</div>")
        return self.pub("Что нового", "<h1>🆕 Что нового</h1>" + "".join(parts), request)

    # ---------- статус ----------
    async def h_status(self, request):
        from cogs.maintenance import START_TS, load_changelog
        up = int(time.time() - START_TS)
        cl = load_changelog()
        ready = self.bot.is_ready()
        try:
            ping = round(self.bot.latency * 1000)
        except Exception:  # noqa: BLE001
            ping = 0
        ai = self.bot.ai_for(self.bot.get_guild(self.bot.home_id)) if self.bot.home_id else None
        rows = [("Бот", "🟢 работает" if ready else "🟡 запускается"), ("Пинг Discord", f"{ping} мс"),
                ("Работает без перезапуска", f"{up // 86400} д {up % 86400 // 3600} ч {up % 3600 // 60} мин"),
                ("Серверов", len(self.bot.guilds)), ("ИИ", "🟢 есть" if ai and ai.on else "⚫ нет"),
                ("Версия", cl[0]["v"] if cl else "?")]
        st = "".join(f'<div class="card"><div class="muted small">{esc(k)}</div><div class="stat">{esc(v)}</div></div>'
                     for k, v in rows)
        return self.pub("Статус", f'<h1>📡 Статус</h1><div class="stats">{st}</div><p class="muted small">При '
                                  'обновлении бот перезапускается и 1–2 минуты не отвечает.</p>', request)

    # ---------- поддержка ----------
    def ensure_tickets(self):
        self.bot.db.c.executescript(SUPPORT_SCHEMA)
        have = self.bot.db._cols("web_tickets")
        # status: ai (ответил ИИ) · human (ждёт разработчика) · closed (помогло); delivered — ответ в ЛС: ok или почему не дошёл
        for col in ("ai_answer", "status", "delivered"):
            if col not in have:
                self.bot.db.c.execute(f"ALTER TABLE web_tickets ADD COLUMN {col} TEXT")

    def support_ai(self):
        g = self.bot.get_guild(self.bot.home_id) if self.bot.home_id else None
        try:
            ai = self.bot.ai_for(g) if g else None
        except Exception:  # noqa: BLE001
            ai = None
        return ai if ai is not None and getattr(ai, "on", False) else None

    async def h_support(self, request):
        from cogs.web import csrf_of
        sess = self.session(request)
        msg = ""
        if request.query.get("sent"):
            msg = '<div class="flash">✅ Отправлено! Ответ придёт тебе в ЛС от бота.</div>'
        elif request.query.get("err"):
            msg = f'<div class="flash err">❌ {esc(request.query.get("err"))}</div>'
        if not sess:
            form = ('<div class="card"><h2>Войди, чтобы написать</h2><p class="muted">Так мы знаем, кому ответить — ответ '
                    'придёт в ЛС от бота.</p><a class="btn discord" href="/login">Войти через Discord</a></div>')
        else:
            mine = [g for g in self.bot.home_guilds if g.get_member(sess["u"])]
            gopts = '<option value="">— не про конкретный сервер —</option>' + "".join(
                f'<option value="{g.id}">{esc(g.name)}</option>' for g in mine)
            topts = "".join(f'<option value="{k}">{esc(v)}</option>' for k, v in TOPICS.items())
            form = (f'<form class="card" method="post" action="/support"><input type="hidden" name="csrf" '
                    f'value="{csrf_of(sess)}"><label class="f">Тема</label><select name="topic">{topts}</select>'
                    f'<label class="f">Сервер</label><select name="guild">{gopts}</select>'
                    '<label class="f">Что случилось / что хочешь</label><textarea name="text" maxlength="3000" required '
                    'placeholder="Опиши как можно подробнее: что делал, что ожидал, что получилось"></textarea>'
                    '<label class="chk" style="margin-top:10px"><input type="checkbox" name="human" value="1"> хочу ответ '
                    'от человека (разработчика), а не от ИИ</label>'
                    '<div style="margin-top:14px"><button class="btn" type="submit">✉️ Отправить</button></div></form>')
        body = (f'<h1>🛟 Поддержка</h1><p class="muted">Сначала загляни в <a href="/faq">частые вопросы</a>. Обращение '
                f'сначала читает ИИ-помощник — отвечает сразу. Не помог — одной кнопкой передашь разработчику.</p>'
                f'{msg}{form}')
        return self.pub("Поддержка", body, request)

    async def h_support_post(self, request):
        from aiohttp import web

        from cogs.web import csrf_of
        import hmac
        sess = self.need(request)
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound("/support?err=" + "Форма%20устарела")
        text = str(data.get("text") or "").strip()[:3000]
        if len(text) < 5:
            raise web.HTTPFound("/support?err=" + "Напиши%20подробнее")
        last = self.ticket_ts.get(sess["u"], 0)
        if time.time() - last < SUPPORT_GAP:
            raise web.HTTPFound("/support?err=" + "Одно%20обращение%20в%2010%20минут")
        topic = str(data.get("topic") or "other")
        topic = topic if topic in TOPICS else "other"
        gid = as_id(data.get("guild"))
        g = self.bot.get_guild(gid) if gid else None
        if not (g and self.bot.is_family(g) and g.get_member(sess["u"])):  # номер чужого сервера можно вписать в форму руками
            gid = g = None
        self.ensure_tickets()
        tid = self.bot.db.q("INSERT INTO web_tickets(user_id, user_name, guild_id, topic, text, ts, status) "
                            "VALUES(?,?,?,?,?,?,?)", sess["u"], sess.get("n") or "", gid, topic, text,
                            int(time.time()), "human").lastrowid
        self.ticket_ts[sess["u"]] = time.time()  # паузу — только после принятого обращения
        ai = None if data.get("human") == "1" else self.support_ai()
        res = None
        if ai is not None:
            from core import helpdesk
            state = helpdesk.family_state(self.bot, g) if g and self.can_manage(g, sess["u"]) else ""  # тариф и проблемы — руководству
            res = await helpdesk.answer(ai, f"[{TOPICS[topic]}] {text}",
                                        helpdesk.knowledge(self.bot, self.command_list(), text), state)
        if res and not res["human"]:
            self.bot.db.q("UPDATE web_tickets SET ai_answer=?, status='ai' WHERE id=?", res["answer"], tid)
            raise web.HTTPFound(f"/support/t/{tid}")
        if res:  # ИИ сам сказал «нужен человек» — его черновик разработчику пригодится
            self.bot.db.q("UPDATE web_tickets SET ai_answer=? WHERE id=?", res["answer"], tid)
        self.bot.spawn(self.notify_ticket(tid), name="web-ticket")
        raise web.HTTPFound("/support?sent=1")

    async def h_ticket(self, request):
        """Обращение глазами автора: ответ ИИ и кнопки «Помогло» / «Позвать разработчика»."""
        from cogs.web import csrf_of
        from core import helpdesk
        sess = self.need(request)
        self.ensure_tickets()
        r = self.bot.db.one("SELECT * FROM web_tickets WHERE id=?", as_id(request.match_info.get("tid")) or 0)
        if not r or r["user_id"] != sess["u"]:
            return self.pub("Обращение", '<h1>Обращение не найдено</h1>', request, 404)
        st = r["status"] or "human"
        ai = (f'<div class="card"><h2>🤖 Ответ помощника</h2><p>{helpdesk.render(r["ai_answer"], r["guild_id"])}</p>'
              f'</div>' if r["ai_answer"] and st != "human" else "")
        if st == "ai":
            act = (f'<form class="card" method="post" action="/support/t/{r["id"]}"><input type="hidden" name="csrf" '
                   f'value="{csrf_of(sess)}"><h2>Помогло?</h2><div class="btns"><button class="btn" name="do" '
                   f'value="ok">✅ Да, спасибо</button><button class="btn ghost" name="do" value="human">🙋 Нет — '
                   f'позвать разработчика</button></div></form>')
        elif st == "closed":
            act = ('<div class="flash">Обращение закрыто. Вопрос остался — напиши новое.</div>' if r["answered_by"] else
                   '<div class="flash">✅ Рады, что помогло!</div>')
        else:
            act = ('<div class="flash">📨 Обращение у разработчика — ответ придёт тебе в ЛС от бота.</div>' +
                   (f'<div class="card"><h2>Ответ</h2><p style="white-space:pre-wrap">{esc(r["answer"])}</p></div>'
                    if r["answer"] else ""))
        body = (f'<h1>🛟 Обращение №{r["id"]}</h1><div class="card"><div class="muted small">'
                f'{esc(TOPICS.get(r["topic"], r["topic"]))}</div><p style="white-space:pre-wrap">{esc(r["text"])}</p>'
                f'</div>{ai}{act}<a class="btn ghost" href="/support">↩️ Поддержка</a>')
        return self.pub("Обращение", body, request)

    async def h_ticket_post(self, request):
        from aiohttp import web

        from cogs.web import csrf_of
        import hmac
        sess = self.need(request)
        data = await read_form(request)
        tid = request.match_info.get("tid", "")
        back = f"/support/t/{tid}"
        if not as_id(tid) or not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back)
        self.ensure_tickets()
        r = self.bot.db.one("SELECT * FROM web_tickets WHERE id=?", as_id(tid))
        if not r or r["user_id"] != sess["u"] or r["status"] != "ai":
            raise web.HTTPFound(back)
        if data.get("do") == "ok":
            self.bot.db.q("UPDATE web_tickets SET status='closed' WHERE id=?", r["id"])
        else:
            self.bot.db.q("UPDATE web_tickets SET status='human' WHERE id=?", r["id"])
            self.bot.spawn(self.notify_ticket(r["id"]), name="web-ticket")
        raise web.HTTPFound(back)

    async def notify_ticket(self, tid):
        r = self.bot.db.one("SELECT * FROM web_tickets WHERE id=?", tid)
        if not r:
            return
        g = self.bot.get_guild(r["guild_id"]) if r["guild_id"] else None
        head = (f"🛟 **Обращение №{tid}** с сайта — {TOPICS.get(r['topic'], r['topic'])}\nОт: <@{r['user_id']}> "
                f"({r['user_name']})" + (f" · сервер «{g.name}»" if g else "") + "\n\n")
        tail = ((f"\n\n🤖 ИИ отвечал (не помогло): {str(r['ai_answer'])[:400]}" if r["ai_answer"] else "")
                + f"\n\nОтветить: {self.base_url()}/admin#t{tid}")
        text = head + clip(r["text"], DM_MAX - len(head) - len(tail), "… (целиком — на сайте)") + tail
        left = list(self.owner_ids())
        for pause in NOTIFY_PAUSES:  # сначала всем по разу, потом повторы только тем, кому не дошло
            if not left:
                break
            await asyncio.sleep(pause)
            for uid in list(left):
                if why := await self.dm(uid, text):
                    log.warning("Обращение №%s: разработчику %s не дошло — %s", tid, uid, why)
                if why in (None, DM_CLOSED):  # дошло или закрыта личка — повторять незачем
                    left.remove(uid)

    async def dm(self, uid, text):
        """Личное сообщение → None или почему не дошло (словами для человека)."""
        try:
            u = self.bot.get_user(uid) or await self.bot.fetch_user(uid)
            await u.send(text, allowed_mentions=discord.AllowedMentions.none())
        except (discord.Forbidden, discord.NotFound):
            return DM_CLOSED
        except Exception as e:  # noqa: BLE001 — сеть, сбой Discord
            log.info("Поддержка: ЛС %s — %s", uid, str(e)[:150])
            return "Discord не принял сообщение"
        return None

    def tickets_block(self, sess, p=1):
        """Ждут ответа — от старых к новым, по TICKETS на страницу; ниже — последние отвеченные."""
        from cogs.web import csrf_of
        self.ensure_tickets()
        db = self.bot.db
        total = db.one("SELECT COUNT(*) n FROM web_tickets WHERE COALESCE(status,'human')='human' AND answer IS NULL")["n"]
        pages = max(1, -(-total // TICKETS))
        p = min(max(1, p), pages)
        rows = [*db.all("SELECT * FROM web_tickets WHERE COALESCE(status,'human')='human' AND answer IS NULL ORDER BY id LIMIT ? "
                        "OFFSET ?", TICKETS, (p - 1) * TICKETS),
                *(db.all("SELECT * FROM web_tickets WHERE COALESCE(status,'human')='human' AND answer IS NOT NULL "
                         "ORDER BY answered_ts DESC LIMIT 5") if p == 1 else [])]
        if not rows:
            return '<div class="card"><h2>🛟 Обращения</h2><p class="muted">Пока нет.</p></div>'
        items = []
        for r in rows:
            g = self.bot.get_guild(r["guild_id"]) if r["guild_id"] else None
            when = time.strftime("%d.%m %H:%M", time.gmtime(r["ts"] + 3 * 3600))
            head = (f'<div class="mod-h"><b>№{r["id"]} · {esc(TOPICS.get(r["topic"], r["topic"]))}</b><span class="pill '
                    f'{"ok" if r["answer"] else "warn"}">{"отвечено" if r["answer"] else "ждёт ответа"}</span></div>'
                    f'<div class="muted small">{esc(r["user_name"])} ({r["user_id"]}) · {when}'
                    f'{(" · " + esc(g.name)) if g else ""}</div><p style="white-space:pre-wrap">{esc(r["text"])}</p>'
                    + (f'<div class="muted small">🤖 ИИ отвечал:</div><p class="muted small" style="white-space:pre-wrap">'
                       f'{esc(r["ai_answer"])}</p>' if r["ai_answer"] else ""))
            if r["answer"]:
                tail = f'<div class="muted small">Ответ:</div><p style="white-space:pre-wrap">{esc(r["answer"])}</p>'
                if r["delivered"] and r["delivered"] != "ok":
                    tail += (f'<form method="post" action="/admin/ticket/{r["id"]}"><input type="hidden" name="csrf" '
                             f'value="{csrf_of(sess)}"><p class="small">⚠️ В ЛС не дошло: {esc(r["delivered"])}. На сайте, на странице '
                             'обращения, ответ виден.</p><button class="btn ghost sm" type="submit" name="do" value="resend">'
                             'Отправить ещё раз</button></form>')
            else:
                tail = (f'<form method="post" action="/admin/ticket/{r["id"]}"><input type="hidden" name="csrf" '
                        f'value="{csrf_of(sess)}"><textarea name="answer" maxlength="1800" style="min-height:90px" '
                        'placeholder="Ответ — придёт человеку в ЛС от бота"></textarea><div class="btns"><button class="btn" '
                        'type="submit">Ответить</button><button class="btn ghost" type="submit" name="do" value="close" '
                        'title="Автору ничего не придёт">Закрыть без ответа</button></div></form>')
            items.append(f'<div class="item" id="t{r["id"]}">{head}{tail}</div>')
        nav = "".join(f'<a class="btn {"sm" if i == p else "ghost sm"}" href="/admin?tp={i}#tickets">{i}</a>'
                      for i in range(max(1, p - 4), min(pages, p + 4) + 1)) if pages > 1 else ""
        return (f'<div class="card" id="tickets"><h2>🛟 Обращения: ждут ответа {total}</h2>{"".join(items)}'
                f'{f"<div class=btns>{nav}</div>" if nav else ""}</div>')

    async def h_ticket_answer(self, request):
        from aiohttp import web

        from cogs.web import csrf_of
        import hmac
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound("/admin")
        tid = as_id(request.match_info.get("tid"))
        if not tid:
            raise web.HTTPFound("/admin")
        ans = str(data.get("answer") or "").strip()[:1800]
        self.ensure_tickets()
        r = self.bot.db.one("SELECT * FROM web_tickets WHERE id=?", tid)
        if r and data.get("do") == "close":
            self.bot.db.q("UPDATE web_tickets SET status='closed', answered_by=?, answered_ts=? WHERE id=?", sess["u"],
                          int(time.time()), tid)
            raise web.HTTPFound("/admin#tickets")
        if r and r["answer"] and data.get("do") == "resend":
            ans = r["answer"]
            mine = self.bot.db.q("UPDATE web_tickets SET delivered=NULL WHERE id=? AND delivered<>'ok'", tid).rowcount
        elif not r or not ans:
            raise web.HTTPFound("/admin#tickets")
        else:  # отвечаем один раз: второе нажатие не перепишет ответ и не пришлёт его снова
            mine = self.bot.db.q("UPDATE web_tickets SET answer=?, answered_by=?, answered_ts=? WHERE id=? AND answer IS NULL", ans,
                                 sess["u"], int(time.time()), tid).rowcount
        if mine:
            self.bot.spawn(self.send_answer(r["user_id"], tid, r["text"], ans), name="web-ticket-answer")
        raise web.HTTPFound(f"/admin#t{tid}")

    async def send_answer(self, uid, tid, question, answer):
        """Ответ человеку в ЛС; дошёл ли — в web_tickets.delivered (видно в /admin)."""
        head = f"🛟 **Ответ поддержки на обращение №{tid}**\n> "
        room = min(300, DM_MAX - len(head) - len(answer) - 2)
        why = await self.dm(uid, f"{head}{clip(' '.join(question.split()), room)}\n\n{answer}")
        self.bot.db.q("UPDATE web_tickets SET delivered=? WHERE id=?", why or "ok", tid)

    # ---------- правовое ----------
    async def h_privacy(self, request):
        return self.pub("Конфиденциальность", privacy.PRIVACY, request)

    async def h_terms(self, request):
        return self.pub("Условия", privacy.TERMS, request)

    # ---------- стереть данные человека (просьба из поддержки) ----------
    def erase_block(self, sess):
        from cogs.web import csrf_of
        return ('<details class="card faq"><summary>🧹 Стереть данные человека</summary><p class="muted small">По его просьбе: '
                'активность, войс, фразы из протоколов, сохранённые сообщения, заметки Швейцара — на всех серверах сразу. Кадровое и '
                'казна (заявки, выговоры, взносы) остаются: это записи семьи. Вернуть стёртое нельзя.</p><form method="post" '
                f'action="/admin/erase" class="btns" onsubmit="return confirm(\'Стереть данные этого человека? Вернуть нельзя.\')">'
                f'<input type="hidden" name="csrf" value="{csrf_of(sess)}"><input type="text" name="uid" inputmode="numeric" '
                'placeholder="ID человека в Discord" required style="max-width:260px"><button class="btn ghost" type="submit">Стереть'
                '</button></form></details>')

    async def h_erase(self, request):
        import hmac

        from aiohttp import web

        from cogs.web import csrf_of
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        data = await read_form(request)
        uid = as_id(data.get("uid"))
        if not uid or not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound("/admin")
        n = privacy.erase(self.bot.db, uid)
        log.warning("Данные человека %s стёрты по просьбе (%s), строк: %s", uid, sess["u"], n)
        return self.pub("Данные стёрты", f'<div class="card"><h2>🧹 Стёрто записей: {n}</h2><p class="muted">Человек {uid}. В копиях базы '
                        'на хостинге данные пропадут, когда копии сменятся, — через неделю.</p><a class="btn" href="/admin">Назад</a></div>',
                        request)
