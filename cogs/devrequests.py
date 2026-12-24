# -*- coding: utf-8 -*-
"""Заказы доработок из Discord → код пишет Claude на GitHub → владелец жмёт «Принять».

Путь заказа (на хостинге бота чужой код НЕ выполняется, только через проверку и кнопку владельца):
1. `/бот заказ` или «Швейцар, научись …» (Глава/зам главного сервера) → задача на GitHub + метка `bot-request`.
2. GitHub Actions (`.github/workflows/claude-request.yml`) — Claude читает CLAUDE.md, пишет код и тесты в ветке
   `claude/req-<номер>`. Прав на запись у него нет: ветку отправляет отдельное задание, если в ней не тронуты
   `.github/` и `launcher.py`.
3. `watch_loop` (раз в 3 мин) видит ветку → сам открывает pull request (тогда «Проверка бота» гоняет тесты) →
   ждёт проверку → владельцу главного сервера в ЛС: что сделано (из коммита), тесты ✅/❌, кнопки
   «✅ Принять» (влить; потом «Обновить бота») / «❌ Отклонить» (закрыть и удалить ветку).
Токен — тот же, что для задач об ошибках (`/разработчик github`), но с правами Issues + Contents + Pull requests."""
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands, tasks

from cogs.errorwatch import clean
from core import config, secret
from core.botcore import owner_ids

log = logging.getLogger("family-bot.devrequests")

SCHEMA = """
CREATE TABLE IF NOT EXISTS dev_requests(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER, user_id INTEGER, text TEXT, issue INTEGER,
    pr INTEGER, sha TEXT, status TEXT DEFAULT 'queued', created INTEGER, updated INTEGER, message TEXT,
    labeled INTEGER DEFAULT 1, tests INTEGER);
"""
LABEL = "bot-request"
WAIT_CODE = 50 * 60     # нет ветки за это время — Claude не справился (или GitHub не настроен)
WAIT_CHECKS = 30 * 60   # проверка так и не запустилась — показываем как есть
RETRY_SEC = 3600  # у владельца закрыта личка — «готов» пробуем не чаще раза в час
STATUS = {"queued": "⏳ Claude пишет код", "coded": "🧪 идут тесты", "ready": "📬 ждёт твоего решения",
          "merged": "✅ принят", "rejected": "❌ отклонён", "failed": "⚠️ не получилось"}
SETUP_HINT = ("Проверь на GitHub: установлено приложение Claude и есть секрет `CLAUDE_CODE_OAUTH_TOKEN` "
              "(Settings → Secrets and variables → Actions).")


def branch(issue):
    return f"claude/req-{issue}"


def checks_verdict(runs):
    """check-runs → None (ещё идут или нет), True (всё зелёное), False (что-то упало)."""
    if not runs:
        return None
    if any(r.get("status") != "completed" for r in runs):
        return None
    return all(r.get("conclusion") in ("success", "neutral", "skipped") for r in runs)


class DevButton(discord.ui.DynamicItem[discord.ui.Button], template=r"devreq:(?P<a>ok|no):(?P<id>\d+)"):
    def __init__(self, a, rid, disabled=False):
        label, emoji, style = (("Принять", "✅", discord.ButtonStyle.success) if a == "ok" else
                               ("Отклонить", "❌", discord.ButtonStyle.danger))
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"devreq:{a}:{rid}",
                                           disabled=disabled))
        self.a, self.rid = a, int(rid)

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], match["id"])

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("DevRequests")
        if cog:
            await cog.decide(inter, self.rid, self.a == "ok")


class OrderModal(discord.ui.Modal, title="Заказ доработки бота"):
    text = discord.ui.TextInput(label="Что уметь? Текст увидят все на GitHub", style=discord.TextStyle.paragraph, max_length=3000,
                                placeholder="Например: «команда /кто-в-армии — список тех, кто выбрал армию в "
                                            "распределении, с их статиками»")

    def __init__(self, cog):
        super().__init__(timeout=1800)
        self.cog = cog

    async def on_submit(self, inter: discord.Interaction):
        await inter.response.defer(ephemeral=True, thinking=True)
        await inter.followup.send(await self.cog.order(inter.guild, inter.user, self.text.value), ephemeral=True)


class DevRequests(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        bot.db.c.executescript(SCHEMA)
        if "labeled" not in bot.db._cols("dev_requests"):  # 0 — метку ещё не поставили: без неё Claude не начнёт
            bot.db.c.execute("ALTER TABLE dev_requests ADD COLUMN labeled INTEGER DEFAULT 1")
        if "tests" not in bot.db._cols("dev_requests"):  # чем кончилась проверка: 0 — упали, принимать нельзя
            bot.db.c.execute("ALTER TABLE dev_requests ADD COLUMN tests INTEGER")
        self.watch_loop.start()

    def cog_unload(self):
        self.watch_loop.cancel()

    # ---------- доступ ----------
    def home(self):
        return next((g for g in self.bot.guilds if self.bot.is_home(g)), None)

    def can_order(self, guild, user):
        """Код один на все семьи — заказывает только руководство главного сервера."""
        return bool(guild) and self.bot.is_home(guild) and isinstance(user, discord.Member) and (
            user.id == guild.owner_id or self.bot.has(user, ["leader", "deputy"]))

    def owner_ids(self):
        return owner_ids(self.bot, self.home())

    def gh_conf(self):
        ew = self.bot.get_cog("ErrorWatch")
        token = secret.read(self.bot.db, "dev:gh_token")
        from cogs.errorwatch import DEFAULT_REPO
        return ew, token, self.bot.db.get("dev:gh_repo") or DEFAULT_REPO

    # ---------- заказ ----------
    async def order(self, guild, user, text):
        text = clean((text or "").strip())  # уйдёт в публичный репозиторий: ключи и ID вырезаем
        if not self.can_order(guild, user):
            return "⛔ Заказывать доработки бота может только Глава или заместитель главного сервера."
        if len(text) < 10:
            return "❌ Опиши подробнее, что бот должен уметь (хотя бы одно предложение)."
        ew, token, repo = self.gh_conf()
        if not ew or not token:
            return ("❌ GitHub не подключён. Владелец: `/разработчик github` — токен с правами **Issues, Contents и "
                    "Pull requests: Read & write**.")
        title = "🛠 " + " ".join(text.split())[:90]
        body = (f"{text}\n\n---\n_Заказ из Discord (руководство семьи). Код пишет Claude в ветке "
                f"`claude/req-<номер>`, бот открывает PR, влить — только кнопкой владельца._")
        try:
            st, data = await ew.gh("POST", f"/repos/{repo}/issues", token, {"title": title, "body": body})
            if st != 201:
                return f"❌ GitHub не принял заказ (ответ {st}). Проверь токен: `/разработчик github`."
            num = data["number"]
        except Exception as e:  # noqa: BLE001
            log.warning("Заказ: GitHub — %s", type(e).__name__)
            return "❌ GitHub недоступен — попробуй позже."
        now = int(time.time())  # задача уже есть — записываем сразу: оборвётся на метке, поставим её из watch_loop
        rid = self.bot.db.q("INSERT INTO dev_requests(guild_id, user_id, text, issue, created, updated, labeled) "
                            "VALUES(?,?,?,?,?,?,0)", guild.id, user.id, text[:3000], num, now, now).lastrowid
        st = await self.put_label(ew, token, repo, rid, num)
        warn = "" if st in (200, 201) else (f"\n⚠️ Метку `{LABEL}` поставить пока не вышло (ответ {st}), без неё Claude не "
                                            "начнёт. Пробую сам каждые 3 минуты.")
        return (f"📨 Заказ **#{num}** отправлен. Claude напишет код и тесты — через 10–30 минут пришлю в ЛС, что "
                "получилось, с кнопками «Принять» / «Отклонить». Пока не нажмёшь «Принять», в боте ничего не "
                f"меняется.\n⚠️ Репозиторий публичный — текст заказа виден на GitHub.{warn}")

    async def put_label(self, ew, token, repo, rid, num):
        """Метка — отдельным запросом: именно событие «метку поставили» запускает Claude. → код ответа или «нет связи»."""
        try:
            st, _ = await ew.gh("POST", f"/repos/{repo}/issues/{num}/labels", token, {"labels": [LABEL]})
        except Exception as e:  # noqa: BLE001 — сеть: повторит watch_loop
            log.warning("Заказ #%s: метка — %s", num, type(e).__name__)
            return "нет связи"
        if st in (200, 201):
            self.set(rid, labeled=1, created=int(time.time()))  # отсчёт «Claude молчит» — с этого момента
        return st

    # ---------- слежение ----------
    @tasks.loop(minutes=3)
    async def watch_loop(self):
        rows = self.bot.db.all("SELECT * FROM dev_requests WHERE status IN ('queued','coded')")
        if not rows:
            return
        ew, token, repo = self.gh_conf()
        if not ew or not token:
            return
        for r in rows:
            try:
                await (self.step_queued if r["status"] == "queued" else self.step_coded)(ew, token, repo, r)
            except Exception:  # noqa: BLE001
                log.exception("Заказ #%s: сбой слежения", r["issue"])

    @watch_loop.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    def set(self, rid, **kw):
        kw["updated"] = int(time.time())
        self.bot.db.q(f"UPDATE dev_requests SET {', '.join(f'{k}=?' for k in kw)} WHERE id=?", *kw.values(), rid)

    async def step_queued(self, ew, token, repo, r):
        st, iss = await ew.gh("GET", f"/repos/{repo}/issues/{r['issue']}", token)
        if st == 200 and isinstance(iss, dict) and iss.get("state") == "closed":
            self.set(r["id"], status="merged")  # заказ закрыли на GitHub сами (влили руками) — PR уже не нужен
            return
        if not r["labeled"] and time.time() - r["created"] < WAIT_CODE:
            await self.put_label(ew, token, repo, r["id"], r["issue"])
            return
        st, ref = await ew.gh("GET", f"/repos/{repo}/git/ref/heads/{branch(r['issue'])}", token)
        if st != 200 or not isinstance(ref, dict) or "object" not in ref:
            if time.time() - r["created"] > WAIT_CODE:
                self.set(r["id"], status="failed")
                await self.notify(r, f"⚠️ Заказ **#{r['issue']}**: Claude за {WAIT_CODE // 60} минут ничего не "
                                     f"прислал.\n«{r['text'][:300]}»\n{SETUP_HINT}\n"
                                     "Или его ветку отклонила проверка: `.github/` и `launcher.py` через заказ менять "
                                     "нельзя.\n"
                                     f"Ход работы: https://github.com/{repo}/actions")
            return
        sha = ref["object"]["sha"]
        st, commit = await ew.gh("GET", f"/repos/{repo}/commits/{sha}", token)
        message = (commit.get("commit") or {}).get("message", "") if st == 200 else ""
        title = (message.split("\n", 1)[0] or f"Заказ #{r['issue']}")[:200]
        st, pr = await ew.gh("POST", f"/repos/{repo}/pulls", token,
                             {"title": title, "head": branch(r["issue"]), "base": "main",
                              "body": f"{message}\n\nCloses #{r['issue']}\n\n_Открыто ботом по заказу из Discord._"})
        if st == 422:  # уже открыт
            owner = repo.split("/")[0]
            st, lst = await ew.gh("GET", f"/repos/{repo}/pulls?head={owner}:{branch(r['issue'])}&state=open", token)
            pr = lst[0] if st == 200 and lst else None
        elif st != 201:
            log.warning("Заказ #%s: PR не открылся — %s", r["issue"], st)
            flag = f"devreq:prwarn:{r['issue']}"
            if st in (401, 403, 404) and not self.bot.db.gget(r["guild_id"], flag):
                self.bot.db.gset(r["guild_id"], flag, 1)  # говорим один раз, дальше молча пробуем каждые 3 мин
                await self.notify(r, f"⚠️ Заказ **#{r['issue']}**: Claude код написал (ветка "
                                     f"`{branch(r['issue'])}`), но открыть pull request не вышло — ответ GitHub {st}.\n"
                                     "Токену бота не хватает прав: нужен **Pull requests: Read & write** (и **Contents: "
                                     "Read & write**). Поправь права токена на GitHub или введи новый — "
                                     "`/разработчик github`. Дальше я продолжу сам.")
            return
        if not pr:
            return
        self.set(r["id"], status="coded", pr=pr["number"], sha=pr.get("head", {}).get("sha") or sha, message=message)

    async def step_coded(self, ew, token, repo, r):
        st, pr = await ew.gh("GET", f"/repos/{repo}/pulls/{r['pr']}", token)
        if st != 200:
            return
        if pr.get("merged"):
            self.set(r["id"], status="merged")
            return
        if pr.get("state") == "closed":
            self.set(r["id"], status="rejected")
            return
        sha = pr["head"]["sha"]
        st, data = await ew.gh("GET", f"/repos/{repo}/commits/{sha}/check-runs", token)
        runs = data.get("check_runs", []) if st == 200 else []
        ok = checks_verdict(runs)
        if ok is None and time.time() - r["updated"] < WAIT_CHECKS:
            return
        db, key = self.bot.db, f"devreq:told:{r['id']}"
        told, _, at = str(db.gget(r["guild_id"], key) or "").partition(":")  # какой код уже объявлен и когда пробовали
        if told == sha and time.time() - float(at or 0) < RETRY_SEC:
            return
        db.gset(r["guild_id"], key, f"{sha}:{int(time.time())}")
        # «готов» — когда владелец и правда получил кнопки. Повтор — только ему: заказчик письмо уже получил
        if await self.notify(r, None, pr=pr, ok=ok, repo=repo, only_owners=told == sha):
            self.set(r["id"], status="ready", sha=sha, tests=None if ok is None else int(ok))
            db.gdel(r["guild_id"], key)
        else:
            log.warning("Заказ #%s готов, но ЛС владельцу не дошло — повторю через час", r["issue"])

    async def notify(self, r, text, pr=None, ok=None, repo="", only_owners=False):
        """В ЛС владельцу главного сервера (и тому, кто заказал). → дошло ли хоть одному владельцу бота."""
        got = False
        users = self.owner_ids() | (set() if only_owners else {r["user_id"]})
        kw = {"content": text}
        if pr is not None:
            msg = (r["message"] or "").strip()
            head, _, rest = msg.partition("\n")
            tests = {True: "✅ тесты прошли", False: "❌ тесты упали — принимать нельзя",
                     None: "⚪ тесты не запустились"}[ok]
            e = discord.Embed(title=f"🛠 Заказ #{r['issue']} готов: {head or pr.get('title', '')}"[:256],
                              description=(rest.strip() or "Claude не оставил описания.")[:3000], color=config.GOLD)
            e.add_field(name="Заказ", value=r["text"][:1000], inline=False)
            e.add_field(name="Проверка", value=f"{tests} · файлов: {pr.get('changed_files', '?')} · "
                                               f"+{pr.get('additions', 0)} / −{pr.get('deletions', 0)} строк",
                        inline=False)
            e.add_field(name="Код", value=f"[Посмотреть изменения]({pr.get('html_url', '')}/files)", inline=False)
            e.set_footer(text="«Принять» — влить в бота (потом «Обновить бота»). «Отклонить» — выкинуть.")
            v = discord.ui.View(timeout=None)
            v.add_item(DevButton("ok", r["id"], disabled=ok is False))
            v.add_item(DevButton("no", r["id"]))
            kw = {"embed": e, "view": v}
        for uid in users:
            u = self.bot.get_user(uid)
            if u is None:
                try:
                    u = await self.bot.fetch_user(uid)
                except discord.HTTPException:
                    continue
            if r["user_id"] == uid and uid not in self.owner_ids() and "view" in kw:
                kw2 = dict(kw)
                kw2.pop("view")  # заказчику — для сведения, решает владелец
                kw2["content"] = "Решение принимает владелец бота."
                target = kw2
            else:
                target = kw
            try:
                await u.send(**target)
                got |= uid in self.owner_ids()
            except discord.HTTPException as e:
                log.info("Заказ #%s: ЛС %s не дошло — %s", r["issue"], uid, str(e)[:100])
        return got

    # ---------- решение владельца ----------
    async def decide(self, inter, rid, ok):
        if inter.user.id not in self.owner_ids():
            return await inter.response.send_message("⛔ Принимает доработки только владелец бота.", ephemeral=True)
        r = self.bot.db.one("SELECT * FROM dev_requests WHERE id=?", rid)
        if not r or r["status"] != "ready":
            return await inter.response.send_message(
                f"Этот заказ уже решён: {STATUS.get(r['status'], r['status']) if r else 'не найден'}.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        ew, token, repo = self.gh_conf()
        if not ew or not token:
            return await inter.followup.send("❌ GitHub не подключён: `/разработчик github`.", ephemeral=True)
        try:
            if ok:
                st, data = await ew.gh("PUT", f"/repos/{repo}/pulls/{r['pr']}/merge", token,
                                       {"merge_method": "squash", "sha": r["sha"]})
                if st == 409:  # Claude допушил после проверки: снова ждём тестов и присылаем новое сообщение с кнопками
                    self.set(rid, status="coded")
                    return await inter.followup.send("🔄 После проверки в ветке появились новые изменения. Жду тестов и пришлю "
                                                     "новое сообщение с кнопками.", ephemeral=True)
                if st == 405:
                    return await inter.followup.send(await self.unstick(ew, token, repo, r), ephemeral=True)
                if st != 200:
                    why = {403: "токену не хватает прав **Contents** и **Pull requests: Read & write** — обнови его: "
                                "`/разработчик github`",
                           404: "токену не хватает прав **Contents** и **Pull requests: Read & write** — обнови его: "
                                "`/разработчик github`"}
                    return await inter.followup.send(f"❌ Не влилось: {why.get(st, f'ответ GitHub {st}')}.",
                                                     ephemeral=True)
                self.set(rid, status="merged")
                await ew.gh("DELETE", f"/repos/{repo}/git/refs/heads/{branch(r['issue'])}", token)
                from cogs.maintenance import UpdateButton
                v = discord.ui.View(timeout=None)
                v.add_item(UpdateButton("go"))
                await inter.followup.send(f"✅ Заказ #{r['issue']} влит в код. Нажми «Обновить бота», чтобы он "
                                          "заработал.", view=v, ephemeral=True)
            else:
                st, _ = await ew.gh("PATCH", f"/repos/{repo}/pulls/{r['pr']}", token, {"state": "closed"})
                if st not in (200, 404):  # не закрыли — не говорим «отклонён»: PR остался бы открытым
                    return await inter.followup.send(f"❌ Не вышло закрыть заказ на GitHub (ответ {st}). Проверь права токена: "
                                                     "`/разработчик github` — и нажми ещё раз.", ephemeral=True)
                left = []
                for what, call in (("задача", ("PATCH", f"issues/{r['issue']}", {"state": "closed", "state_reason": "not_planned"})),
                                   ("ветка", ("DELETE", f"git/refs/heads/{branch(r['issue'])}", None))):
                    st, _ = await ew.gh(call[0], f"/repos/{repo}/{call[1]}", token, *([call[2]] if call[2] else []))
                    if st not in (200, 204, 404, 422):
                        left.append(f"{what} (ответ {st})")
                self.set(rid, status="rejected")
                await inter.followup.send(f"❌ Заказ #{r['issue']} отклонён — в боте ничего не поменялось. Можно "
                                          "заказать заново, описав подробнее."
                                          + (f"\n⚠️ На GitHub остались: {', '.join(left)} — закрой руками." if left else ""),
                                          ephemeral=True)
        except Exception as e:  # noqa: BLE001
            log.warning("Заказ #%s: решение — %s", r["issue"], type(e).__name__)
            return await inter.followup.send("❌ GitHub недоступен — попробуй через минуту.", ephemeral=True)
        try:
            await inter.message.edit(view=None)
        except (discord.HTTPException, AttributeError):
            pass

    async def unstick(self, ew, token, repo, r):
        """GitHub не даёт влить (405): основной код ушёл вперёд — подтягиваем его в ветку, и заказ снова идёт через тесты.
        Настоящий конфликт сам не решится — говорим прямо."""
        st, pr = await ew.gh("GET", f"/repos/{repo}/pulls/{r['pr']}", token)
        if st == 200 and pr.get("mergeable") is not False:
            st, _ = await ew.gh("PUT", f"/repos/{repo}/pulls/{r['pr']}/update-branch", token, {})
            if st == 202:
                self.set(r["id"], status="coded")
                return ("🔄 Пока заказ ждал, в боте поменялся другой код. Подтянул его в заказ, жду тестов и пришлю новое сообщение с "
                        "кнопками.")
        if st == 200 or st == 422:
            return (f"❌ Заказ #{r['issue']} пересекается с тем, что уже изменилось в боте, и сам не вливается. Отклони его и закажи "
                    "заново — Claude напишет поверх нового кода. Или реши конфликт на GitHub.")
        return f"❌ Не влилось: GitHub ответил {st}. Попробуй через минуту."

    def ready_view(self):
        """Кнопки последнего готового заказа — если сообщение с ними в ЛС потерялось."""
        r = self.bot.db.one("SELECT * FROM dev_requests WHERE status='ready' ORDER BY id DESC LIMIT 1")
        if not r:
            return None, ""
        v = discord.ui.View(timeout=None)
        v.add_item(DevButton("ok", r["id"], disabled=r["tests"] == 0))
        v.add_item(DevButton("no", r["id"]))
        return v, f"\n\nКнопки ниже — заказ **#{r['issue']}**."

    def status_text(self):
        rows = self.bot.db.all("SELECT * FROM dev_requests ORDER BY id DESC LIMIT 10")
        if not rows:
            return "Заказов пока не было. Новый — `/бот заказ` или «Швейцар, научись …»."
        return "\n".join(f"**#{r['issue']}** · {STATUS.get(r['status'], r['status'])} · <t:{r['created']}:R> — "
                         f"{' '.join(r['text'].split())[:80]}" for r in rows)

    # ---------- команды (уходят в группу /бот) ----------
    @app_commands.command(name="заказ", description="Заказать доработку бота — код напишет Claude, примешь кнопкой")
    @app_commands.default_permissions(administrator=True)
    async def order_cmd(self, inter: discord.Interaction):
        if not self.can_order(inter.guild, inter.user):
            return await inter.response.send_message(
                "⛔ Заказывать доработки может только Глава или заместитель главного сервера.", ephemeral=True)
        await inter.response.send_modal(OrderModal(self))

    @app_commands.command(name="заказы", description="Заказы доработок и их статус")
    @app_commands.default_permissions(administrator=True)
    async def orders_cmd(self, inter: discord.Interaction):
        if not self.can_order(inter.guild, inter.user):
            return await inter.response.send_message("⛔ Только Глава или заместитель главного сервера.",
                                                     ephemeral=True)
        v, tail = self.ready_view() if inter.user.id in self.owner_ids() else (None, "")
        await inter.response.send_message(self.status_text()[:1900 - len(tail)] + tail, ephemeral=True, **({"view": v} if v else {}))


async def setup(bot):
    bot.add_dynamic_items(DevButton)
    await bot.add_cog(DevRequests(bot))
