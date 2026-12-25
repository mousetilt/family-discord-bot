# -*- coding: utf-8 -*-
"""Сайт: «🚀 Настроить сервер» — всё с сайта, без команд в Discord.

* `/setup/<id>` — бот уже на сервере, семья не подключена: владелец сервера жмёт «Подключить» (заявка владельцу бота,
  одобрение — кнопкой в Discord или на сайте в разделе «Бот»).
* Вкладка «Мастер» (`?tab=setup&step=…`): Анализ (права, опасные роли + разбор бесплатным ИИ семьи) → Профиль → ИИ →
  Роли → Каналы → Модули → Сборка (с живым ходом) → Готово. Шаги — те же формы, что во вкладках; после «Сохранить»
  мастер сам ведёт на следующий шаг (`next`)."""
import hmac
import html
import logging
import time
import urllib.parse

from aiohttp import web

from . import layout, setupwiz
from .webmanage import is_admin
from core.webform import form as read_form

log = logging.getLogger("family-bot.web")

STEPS = [("scan", "🔎", "Анализ"), ("profile", "🪪", "Профиль"), ("ai", "🤖", "ИИ"), ("roles", "🎭", "Роли"),
         ("channels", "💬", "Каналы"), ("modules", "🧩", "Модули"), ("build", "🏗", "Сборка"), ("done", "🎉", "Готово")]
STEP_KEYS = [k for k, _, _ in STEPS]
NOTE = {
    "profile": "Как зовут семью и бота на сервере. Всё можно поменять потом.",
    "ai": "Бесплатный ключ ИИ (Gemini или Groq) — бот начнёт отвечать в чате, юрист и разбор сервера заработают. "
          "Можно пропустить.",
    "roles": "Скажи боту, какая ваша роль чем является. «💡 Расставить подсказки» — заполнит сам (ИИ или по "
             "названиям), ты проверяешь и сохраняешь.",
    "channels": "Какой ваш канал для чего. Лишние каналы бота отметь «не нужен» — сборка их не создаст.",
    "modules": "Что бот делает на сервере. Выключенное не работает и каналов не требует.",
}
CSS = """<style>
.steps{display:flex;gap:6px;overflow-x:auto;padding-bottom:6px;margin-bottom:14px;-webkit-overflow-scrolling:touch}
.steps a{flex:none;display:flex;align-items:center;gap:6px;padding:8px 12px;border-radius:12px;border:1px solid var(--line);
 color:var(--muted);text-decoration:none;font-size:13.5px;font-weight:600;white-space:nowrap}
.steps a.on{background:rgba(88,101,242,.22);color:#fff;border-color:rgba(88,101,242,.6)}
.steps a.done{color:var(--ok)}
.steps a b{display:inline-grid;place-items:center;width:20px;height:20px;border-radius:50%;background:var(--panel2);font-size:11px}
.find{display:flex;gap:10px;padding:10px 0;border-top:1px dashed var(--line)}.find:first-of-type{border-top:0}
.find .t{font-weight:700}.find .x{color:var(--muted);font-size:13.5px;margin-top:2px}
.wnav{display:flex;justify-content:space-between;gap:10px;margin-top:16px;flex-wrap:wrap}
.blog{font-family:ui-monospace,Consolas,monospace;font-size:13px;background:var(--bg);border-radius:12px;padding:12px;
 max-height:340px;overflow:auto;white-space:pre-wrap;margin-top:12px}
.adv li{margin:6px 0}
</style>"""


def esc(x):
    return html.escape(str(x if x is not None else ""), quote=True)


class SetupPages:
    # ---------- подключение ----------
    def owner_of(self, g, uid):
        return g is not None and uid == getattr(g, "owner_id", None)

    async def h_setup(self, request):
        sess = self.need(request)
        try:
            g = self.bot.get_guild(int(request.match_info["gid"]))
        except (KeyError, ValueError):
            g = None
        if g is None:
            raise web.HTTPFound("/")
        if self.bot.is_family(g) and g in self.bot.home_guilds:
            raise web.HTTPFound(f"/g/{g.id}?tab=setup")
        if not self.owner_of(g, sess["u"]):
            body = ('<div class="card"><h2>Подключить семью может только владелец сервера</h2><p class="muted">Попроси '
                    'его зайти на этот сайт и нажать «Настроить».</p></div>')
            return self.html(self.page_of("Настройка", body, sess))
        from cogs.web import csrf_of
        st = request.query.get("st", "")
        # заявка нужна не всегда, а старая — уже не заявка: кнопку прячем, только пока владелец бота и правда думает
        db, req = self.bot.db, str(self.bot.db.gget(g.id, "family:requested") or "")
        req = (req.isdecimal() and time.time() - int(req) < 86400 and not db.gget(g.id, "family:approved")
               and (db.get("fam:manual") == "1" or bool(db.gget(g.id, "family:denied"))))
        msg = {"sent": "📨 Заявка ушла владельцу бота. Как только он разрешит — эта страница сама откроет мастер "
                       "(обнови её) и я напишу тебе в ЛС.",
               "pending": "⏳ Заявка уже у владельца бота — ждём ответа.",
               "fail": "⏳ Заявка сохранена, но в Discord владельцу бота не доставилась. Он увидит её на сайте."}.get(st)
        if req and not msg:
            msg = "⏳ Заявка у владельца бота — ждём ответа. Обнови страницу позже."
        info = f'<div class="flash">{esc(msg)}</div>' if msg else ""
        btn = ("" if req else
               f'<form method="post" action="/setup/{g.id}/connect"><input type="hidden" name="csrf" '
               f'value="{csrf_of(sess)}"><button class="btn" type="submit">🏠 Подключить семью</button></form>')
        body = (f'{info}<div class="card"><h1>🚀 Настроим «{esc(g.name)}»</h1><p class="muted">Бот уже на сервере. '
                'Дальше всё — здесь, на сайте, без команд: подключаем семью → бот смотрит, что у вас уже есть (роли, '
                'каналы, права), и с помощью бесплатного ИИ предлагает, что чем сделать → ты по шагам подтверждаешь → '
                '«Собрать» создаёт только то, чего не хватает.</p><ol class="muted"><li>Анализ сервера и безопасность'
                '</li><li>Профиль семьи и ключ ИИ</li><li>Ваши роли и иерархия</li><li>Ваши каналы</li><li>Модули</li>'
                f'<li>Сборка</li></ol>{btn}</div>')
        return self.html(self.page_of("Настройка сервера", body, sess))

    def page_of(self, title, body, sess):
        from cogs.web import page
        return page(title, CSS + body, sess, self.bot_name(), self.invite())

    async def h_setup_connect(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        try:
            g = self.bot.get_guild(int(request.match_info["gid"]))
        except (KeyError, ValueError):
            g = None
        data = await read_form(request)
        if g is None or not self.owner_of(g, sess["u"]) or \
                not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound("/")
        fam = self.bot.get_cog("Families")
        member = g.get_member(sess["u"])
        if fam is None or member is None:
            raise web.HTTPFound(f"/setup/{g.id}")
        st = await fam.site_connect(g, member)
        if st == "ok":
            raise web.HTTPFound(f"/g/{g.id}?tab=setup")
        raise web.HTTPFound(f"/setup/{g.id}?st={st}")

    # ---------- одобрение в разделе «Бот» ----------
    def pending_block(self, sess):
        from cogs.web import csrf_of, guild_icon
        fam = self.bot.get_cog("Families")
        gs = fam.pending() if fam else []
        if not gs:
            return ""
        rows = "".join(
            f'<div class="card srvc"><div class="srv">{guild_icon(g)}<div><b>{esc(g.name)}</b><div class="muted small">'
            f'{g.member_count or 0} участников · владелец {esc(getattr(g.owner, "display_name", g.owner_id))}</div></div>'
            f'</div><form method="post" action="/admin/fam/{g.id}" class="btns"><input type="hidden" name="csrf" '
            f'value="{csrf_of(sess)}"><button class="btn sm" name="a" value="ok">✅ Разрешить</button><button '
            f'class="btn ghost sm" name="a" value="no">✖️ Отказать</button></form></div>' for g in gs)
        return f'<h2 class="section">🏠 Заявки на подключение</h2><div class="grid">{rows}</div>'

    async def h_admin_fam(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        data = await read_form(request)
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound("/admin")
        try:
            g = self.bot.get_guild(int(request.match_info["gid"]))
        except (KeyError, ValueError):
            g = None
        fam = self.bot.get_cog("Families")
        a = data.get("a")
        if g and fam and a == "off" and self.bot.is_family(g):
            await fam.revoke(g, f"сайт ({sess.get('n')})")
        elif g and fam and a in ("ok", "no") and not self.bot.is_family(g):
            await fam.resolve(g, a == "ok", f"сайт ({sess.get('n')})")
        raise web.HTTPFound("/admin")

    async def h_admin_famauto(self, request):
        """Подключение новых семей: сразу (по умолчанию) или по заявке."""
        from cogs.web import csrf_of
        sess = self.need(request)
        if sess["u"] not in self.owner_ids():
            raise web.HTTPFound("/")
        data = await read_form(request)
        if hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            self.bot.db.set("fam:manual", "1" if data.get("manual") == "1" else "0")
        raise web.HTTPFound("/admin")

    def famauto_block(self, sess):
        from cogs.web import csrf_of
        manual = self.bot.db.get("fam:manual") == "1"
        now = ("Сейчас — <b>по заявке</b>: каждую новую семью одобряешь ты." if manual else
               "Сейчас — <b>автоматически</b>: владелец сервера подключает семью сам, без твоего одобрения и без "
               "сообщений тебе. Ненужную семью — кнопка «🚫 Отключить» в её карточке выше; обратно она подключится "
               "только по заявке.")
        return (f'<form class="card" method="post" action="/admin/famauto" style="margin-top:16px"><input type="hidden" '
                f'name="csrf" value="{csrf_of(sess)}"><h2>🏠 Подключение новых семей</h2><p class="muted small">{now}'
                f'</p><button class="btn ghost sm" name="manual" value="{"0" if manual else "1"}">'
                f'{"⚡ Подключать автоматически" if manual else "✋ Только по заявке"}</button></form>')

    # ---------- мастер ----------
    def stepper(self, g, step):
        cur = STEP_KEYS.index(step)
        return '<div class="steps">' + "".join(
            f'<a class="{"on" if k == step else "done" if i < cur else ""}" href="/g/{g.id}?tab=setup&step={k}">'
            f'<b>{i + 1}</b>{i_} {esc(n)}</a>' for i, (k, i_, n) in enumerate(STEPS)) + "</div>"

    def wnav(self, g, step, next_label="Далее →"):
        i = STEP_KEYS.index(step)
        prev = (f'<a class="btn ghost" href="/g/{g.id}?tab=setup&step={STEP_KEYS[i - 1]}">← Назад</a>' if i else "<span></span>")
        nxt = (f'<a class="btn" href="/g/{g.id}?tab=setup&step={STEP_KEYS[i + 1]}">{esc(next_label)}</a>'
               if i + 1 < len(STEPS) else "")
        return f'<div class="wnav">{prev}{nxt}</div>'

    def t_setup(self, g, sess):
        step = str(self.q.get("step") or "scan")
        step = step if step in STEP_KEYS else "scan"
        head = self.stepper(g, step)
        if step == "scan":
            body = self.step_scan(g, sess)
        elif step == "build":
            body = self.step_build(g, sess)
        elif step == "done":
            body = self.step_done(g, sess)
        else:
            i = STEP_KEYS.index(step)
            self.wiz_next = f"/g/{g.id}?tab=setup&step={STEP_KEYS[i + 1]}"
            try:
                inner = getattr(self, f"t_{step}")(g, sess)
            finally:
                self.wiz_next = None
            body = (f'<div class="card"><h2>{esc(dict((k, n) for k, _, n in STEPS)[step])}</h2><p class="muted">'
                    f'{esc(NOTE.get(step, ""))} «Сохранить» — и мастер перейдёт дальше.</p></div>{inner}')
        return CSS + head + body + self.wnav(g, step, "Пропустить →" if step not in ("scan", "done") else "Далее →")

    def step_scan(self, g, sess):
        from cogs.web import csrf_of
        finds = setupwiz.analyze(self.bot, g)
        rows = "".join(f'<div class="find"><div>{setupwiz.ICON[lv]}</div><div><div class="t">{esc(t)}</div>'
                       f'<div class="x">{esc(x)}</div></div></div>' for lv, t, x in finds)
        ai = self.bot.ai_for(g)
        res = setupwiz.saved(self.bot, g)
        if res:
            adv = "".join(f"<li>{esc(a)}</li>" for a in res.get("advice") or [])
            when = time.strftime("%d.%m %H:%M", time.gmtime(int(res.get("ts") or 0) + 3 * 3600))
            ai_body = (f'<p class="muted">Разбор от {when}: ролей — <b>{len(res.get("roles") or {})}</b>, каналов — '
                       f'<b>{len(res.get("channels") or {})}</b>. Это подсказки на шагах «Роли» и «Каналы» — '
                       f'кнопка «💡 Расставить подсказки».</p>' + (f'<ul class="adv">{adv}</ul>' if adv else ""))
        else:
            ai_body = ('<p class="muted">ИИ посмотрит роли и каналы и предложит, что чем сделать, плюс советы: что '
                       'убрать, что опасно. Ничего не меняет сам.</p>')
        if getattr(ai, "on", False):
            act = (f'<form method="post" action="/g/{g.id}/aiscan"><input type="hidden" name="csrf" '
                   f'value="{csrf_of(sess)}"><button class="btn" type="submit">🤖 {"Разобрать заново" if res else "Разобрать сервер ИИ"}'
                   f'</button> <span class="muted small">10–40 секунд</span></form>')
        else:
            act = (f'<p class="muted small">У семьи пока нет ключа ИИ — он бесплатный: шаг <a href="/g/{g.id}?tab=setup'
                   f'&step=ai">«ИИ»</a>. Без ИИ работают подсказки по названиям ролей и каналов.</p>')
        return (f'<div class="card"><h2>🔎 Что я вижу на сервере</h2><p class="muted small">Ролей: {len(g.roles) - 1}'
                f' · каналов: {len(getattr(g, "channels", []) or [])} · участников: {g.member_count or 0}</p>{rows}</div>'
                f'<div class="card"><h2>🤖 Разбор ИИ</h2>{ai_body}{act}</div>')

    async def h_aiscan(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.guild_for(request, sess)
        data = await read_form(request)
        back = f"/g/{g.id}?tab=setup&step=scan"
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back)
        res = await setupwiz.ai_analyze(self.bot, g)
        if not res:
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("ИИ не ответил (нет ключа или лимит) — подсказки "
                                                                    "по названиям всё равно работают"))
        raise web.HTTPFound(back + "&saved=" + urllib.parse.quote(
            f"ИИ разобрал: ролей {len(res['roles'])}, каналов {len(res['channels'])}"))

    # ---------- сборка ----------
    def build_plan(self, g):
        db = self.bot.db
        from core import config
        from cogs.server_setup import OPTIONAL_CHANNELS
        roles = [n for k, n, *_ in config.ROLES
                 if not (db.gget(g.id, f"role:{k}") and g.get_role(int(db.gget(g.id, f"role:{k}"))))
                 and not layout.role_off(db, g, k) and not layout.bind_only(db, g) and not layout.role_idle(self.bot, g, k)]
        chans, off = [], 0
        for key, _, name, _ in layout.purposes():
            raw = db.gget(g.id, f"ch:{key}")
            if raw and str(raw).isdecimal() and g.get_channel(int(raw)):
                continue
            if key in OPTIONAL_CHANNELS and not self.bot.feature(g, OPTIONAL_CHANNELS[key]):
                continue
            if layout.chan_off(db, g, key):
                off += 1
            else:
                chans.append(name)
        return roles, chans, off

    def step_build(self, g, sess):
        from cogs.web import csrf_of
        roles, chans, off = self.build_plan(g)
        st = getattr(self, "builds", {}).get(g.id)
        lst = (lambda xs: ", ".join(esc(x) for x in xs[:40]) + (f" и ещё {len(xs) - 40}" if len(xs) > 40 else ""))
        plan = (f'<p><b>Создам ролей: {len(roles)}</b>{": " + lst(roles) if roles else " — свои роли уже есть"}</p>'
                f'<p><b>Создам каналов: {len(chans)}</b>{": " + lst(chans) if chans else ""}</p>'
                + (f'<p class="flash err">Это много. Если половина вам не нужна — на шаге <a href="/g/{g.id}?tab=setup'
                   f'&step=channels">«Каналы»</a> сними галочки, и я их не создам.</p>' if len(chans) > 25 else "")
                + f'<p class="muted small">Не нужны (не создаю): {off}. Ваши каналы и роли не переименовываю и права в '
                f'них не трогаю. Сверху — панели бота (правила, заявки, панель участника).</p>')
        running = bool(st and st.get("state") == "run")
        btn = ("" if running else
               '<p class="flash err">Собрать сервер может только владелец или администратор сервера — попроси его '
               'открыть эту страницу.</p>' if not is_admin(g, g.get_member(sess["u"])) else
               f'<form method="post" action="/g/{g.id}/build"><input type="hidden" name="csrf" value="{csrf_of(sess)}">'
               f'<button class="btn" type="submit">🏗 {"Собрать ещё раз" if st else "Собрать сервер"}</button></form>')
        logbox = (f'<div class="blog" id="blog">{esc(chr(10).join((st or {}).get("lines", [])))}</div>'
                  f'<p class="muted small" id="bstate">{esc(self.build_state_text(st))}</p>') if st else ""
        js = ("" if not running else
              f"<script>(function(){{var t=setInterval(function(){{fetch('/g/{g.id}/build.json').then(function(r)"
              f"{{return r.json()}}).then(function(d){{var b=document.getElementById('blog');b.textContent=d.lines.join('\\n');"
              f"b.scrollTop=b.scrollHeight;document.getElementById('bstate').textContent=d.text;if(d.state!=='run')"
              f"{{clearInterval(t);setTimeout(function(){{location.reload()}},800)}}}}).catch(function(){{}})}},1500)}})()"
              f"</script>")
        return f'<div class="card"><h2>🏗 Сборка</h2>{plan}{btn}{logbox}</div>{js}'

    def build_state_text(self, st):
        if not st:
            return ""
        return {"run": "⏳ Собираю… можно не закрывать страницу — сборка идёт на сервере бота.",
                "done": "🎉 Готово!", "err": "❌ " + (st.get("err") or "Ошибка")}.get(st.get("state"), "")

    async def h_build(self, request):
        from cogs.web import csrf_of
        sess = self.need(request)
        g = self.guild_for(request, sess)
        data = await read_form(request)
        back = f"/g/{g.id}?tab=setup&step=build"
        if not hmac.compare_digest(str(data.get("csrf", "")).encode(), csrf_of(sess).encode()):
            raise web.HTTPFound(back)
        if not is_admin(g, g.get_member(sess["u"])):  # сборка создаёт роли с правами — как в /настройка
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Собрать сервер может только владелец или "
                                                                    "администратор сервера"))
        builds = self.__dict__.setdefault("builds", {})
        if builds.get(g.id, {}).get("state") == "run":
            raise web.HTTPFound(back)
        cog = self.bot.get_cog("ServerSetup")
        if cog is not None and g.id in cog.building:  # собирают из Discord
            raise web.HTTPFound(back + "&err=" + urllib.parse.quote("Сборка уже идёт в Discord — дождись конца"))
        builds[g.id] = {"state": "run", "lines": [], "ts": time.time()}
        self.bot.spawn(self.run_site_build(g, sess), name="web-build")
        raise web.HTTPFound(back)

    async def run_site_build(self, g, sess):
        st = self.builds[g.id]

        async def progress(t):
            st["lines"].append(str(t))

        cog = self.bot.get_cog("ServerSetup")
        try:
            if cog is None:
                raise RuntimeError("модуль сборки не загружен")
            await cog.run_build(g, progress)
            st["state"] = "done"
            await self.announce(g, sess, ["сервер собран с сайта"])
        except Exception as e:  # noqa: BLE001 — ход и причину видно на странице
            import discord

            from cogs.server_setup import BuildBusy
            st["state"] = "err"
            st["err"] = (str(e) if isinstance(e, BuildBusy) else
                         "Боту не хватает прав: дай роли бота «Администратор» и перетащи её наверх."
                         if isinstance(e, discord.Forbidden) else f"{type(e).__name__}: {e}"[:200])
            log.exception("Сборка с сайта «%s»", g.name)

    async def h_build_json(self, request):
        sess = self.need(request)
        g = self.guild_for(request, sess)
        st = getattr(self, "builds", {}).get(g.id) or {}
        return web.json_response({"state": st.get("state", ""), "lines": st.get("lines", [])[-200:],
                                  "text": self.build_state_text(st)})

    def step_done(self, g, sess):
        return (f'<div class="card"><h1>🎉 Готово</h1><p class="muted">Бот работает на вашем сервере. Что дальше:</p>'
                f'<ul><li>Проверь, всё ли в порядке: <a href="/g/{g.id}?tab=check">🩺 Проверка</a></li>'
                f'<li>Правила и «О семье»: <a href="/g/{g.id}?tab=texts">📜 Тексты</a></li>'
                f'<li>Тонкая настройка чисел (сроки, лимиты): <a href="/g/{g.id}?tab=numbers">🔢 Числа</a></li>'
                f'<li>Семья видит свою статистику и настройки на этом же сайте — «Мой профиль».</li>'
                f'<li>В Discord: напиши «Швейцар, привет» — он ответит.</li></ul></div>')
