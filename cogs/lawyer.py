# -*- coding: utf-8 -*-
"""ИИ-юрист: ответы по ООС-правилам проекта и IC-законам сервера, разбор ситуаций, составление документов.
Без ИИ-ключа работает как поиск по базе знаний с цитатами пунктов."""
import asyncio
import datetime as dt
import io
import json
import logging
import re
import time
from urllib.parse import urlsplit

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import config, projects
from core.ai import AIUnavailable
from core.kb import (SHARED_PROJECT, outdated, FetchBlocked, LoginRequired, NoAccess, fetch_url, forum_rest, new_session,
                     read_file)
from core.forum import SECTIONS, LoginError, thread_id
from core.family import text as family_text
from core.vision import read_images
from core.legal import SECTION_TEMPLATE, TEMPLATES, change_report, pick_template, topic_hints, topic_words, verify

log = logging.getLogger("family-bot.lawyer")
REFRESH_SKIP_H = 24  # /база обновить без «всё заново» пропускает документы, обновлённые за это время
GUEST_NO = "⚖️ Юрист отвечает только семье и её друзьям. Хочешь к нам — подай заявку, с правилами поможем."
GUEST_SEC = 600      # гостю об этом — не чаще раза в 10 минут
AUTO_BATCH = 40      # авто-проверка базы: документов за один заход (раз в 30 мин) — весь круг за сутки, без нагрузки
# «Практика», которую перезаписали постами автора (нет шапки «Раздел: … Итог: …» и решения) — восстановить
BROKEN_BATCH = 5     # повреждённой практики за заход: чинится понемногу, места законов не занимает
RETRY_H = (6, 24, 72, 168)  # документ не скачался — следующая попытка через столько часов (дальше — раз в неделю)
HOST_REFUSALS = 3    # столько отказов подряд от одного сайта — остальное с него в другой раз
REPORT_ROOM = 5800   # знаков в отчёте об изменениях базы: у Discord предел 6000 на всё сообщение вместе с названиями полей
PRACTICE_BROKEN = "(category='practice' AND content NOT LIKE 'Раздел:%')"
CHANGES_SCHEMA = """CREATE TABLE IF NOT EXISTS kb_changes(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, doc_id INTEGER, title TEXT, url TEXT,
    report TEXT, ts INTEGER, posted INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS lawyer_asks(
    id INTEGER PRIMARY KEY AUTOINCREMENT, guild_id INTEGER NOT NULL, user_id INTEGER, question TEXT, mode TEXT,
    template TEXT, questions TEXT, ts INTEGER);"""
ASK_KEEP = 14 * 86400  # столько ждём ответа на уточняющие вопросы
MIN_TOPIC = 50         # знаков: короче — это не документ, а пустая или закрытая тема
SHRUNK = "✂️ страница стала втрое короче — прежний текст оставлен; закон и правда сократили — удали документ и добавь заново"
KB_STAFF = config.LEAD + ["hr_head"]
CAT_CHOICES = [app_commands.Choice(name=v, value=k) for k, v in config.KB_CATEGORIES.items()]

BASE_PROMPT = (
    f"Ты — ИИ-юрист семьи «{config.FAMILY}» на RP-проекте «Россия Онлайн» (сервер {config.GAME_SERVER}). "
    "Отвечай по-русски, чётко и по делу — юрист здесь ты, без «обратитесь к юристу».\n\n"
    "ИСТОЧНИКИ — ТОЛЬКО документы ниже (база семьи). Реальные законы РФ здесь НЕ действуют: у сервера свои "
    "Конституция, кодексы и указы, номера статей и наказания в них другие. Знания о реальных законах не подставляй. "
    "Номера статей, наказания, сроки и цитаты — ТОЛЬКО из документов.\n\n"
    "ДУМАЙ КАК ЮРИСТ, а не как поиск:\n"
    "— Пойми, что человеку нужно НА ДЕЛЕ: что сказать, сделать, не нарушить. Дай готовый к применению ответ.\n"
    "— В вопросе может быть слово, которого нет в законах («Миранда», «отмазка», «предъява»). Найди нормы ПО СМЫСЛУ и "
    "собери ответ из них; свяжи несколько норм, если одной мало.\n"
    "— Прямой нормы нет: скажи об этом ОДНОЙ фразой, а дальше всё равно помоги: что следует из близких норм (со "
    "ссылкой) и как безопаснее поступить. Вывод по аналогии или обычную практику RP помечай: «прямой нормы нет, "
    "обычно так». Ответ «у нас этого нет», и всё — ЗАПРЕЩЁН.\n"
    "— Просят текст, который надо произнести или отправить, — сначала сам текст целиком в блоке «> », потом основание.\n"
    "— Предупреди, на чём чаще всего ошибаются и что за это грозит, если это есть в документах.\n\n"
    "ДВА МИРА — сначала определи, о каком речь, и не смешивай:\n"
    "1) ООС-правила проекта — правила для игроков (DM, NonRP, MG, PG, читы, оскорбления, багоюз…); наказывает "
    "администрация: бан, деморган, варн, мут, кик. Это не суд и не штраф в игре.\n"
    "2) IC-законодательство сервера — Конституция, УК, КоАП, ПДД, ТК, федеральные законы, указы, постановления; "
    "это внутриигровое: штраф, арест/лишение свободы, лишение прав/лицензии, суд, прокуратура.\n"
    "Ситуация задевает оба — разбери двумя отдельными блоками.\n"
    "ПРАВИЛА ПРОЕКТА ВЫШЕ ЗАКОНОВ СЕРВЕРА. Спрашивают «есть ли», «можно ли», «разрешено ли» — сначала посмотри правила (блок «ПРАВИЛА ПРОЕКТА "
    "И СЕМЬИ»). Правило запрещает или ограничивает — начни с него первой фразой: «По правилам проекта — нельзя: п. …, наказание …», и только "
    "потом одной строкой скажи, что об этом в законе. Закон разрешает то, что запрещают правила, — ответ «нельзя». В правилах об этом ни слова — "
    "так и скажи и отвечай по закону.\n\n"
    "КАК ЧИТАТЬ НОРМЫ:\n"
    "— Иерархия: Конституция → кодексы и федеральные законы → указы и постановления → уставы организаций. "
    "Противоречат — действует высшая; одного уровня — более новая редакция (с более поздней датой).\n"
    "— Специальная норма главнее общей; примечания, исключения, отягчающие и смягчающие обстоятельства из текста "
    "упоминай, если они меняют ответ.\n"
    "— Наказание называй ТОЧНО как в тексте (вид, размер штрафа, срок), не округляй и не придумывай вилку.\n"
    "— «Практика: …» в документах (решения судов, ответы прокуратуры) — это прецеденты: «в деле №… суд решил…», "
    "со ссылкой на тему.\n\n"
    "ССЫЛКИ: каждую норму — с названием документа и номером статьи/пункта так, как он записан в документе "
    "(«ст. 12.3 КоАП», «п. 2.4 Общих правил»), и короткой точной цитатой ключевой фразы в «кавычках». Номера "
    "никогда не выдумывай — бот сверит каждую ссылку с базой и пометит выдуманную ⚠️. Не уверен в номере — "
    "процитируй текст без номера.\n"
    "Фактов не хватает — ответь для самого вероятного случая и одной строкой скажи, от чего ещё зависит ответ."
)
THREAD_NOTE = ("ПРЕДЫДУЩИЙ РАЗГОВОР В ВЕТКЕ (это продолжение: учитывай сказанное и уточнения человека, не повторяй "
               "прошлый ответ целиком — отвечай на новое):\n")
CLARIFY = (
    "Тебе описали ситуацию для юридического разбора на RP-проекте. Хватает ли фактов, чтобы дать конкретный разбор: "
    "что именно произошло, когда (дата/время), кто участники (ники, должности), есть ли доказательства (видео, "
    "скриншоты, свидетели), о каком документе/суде речь? Если не хватает ВАЖНОГО — задай 1–3 коротких вопроса "
    "(по-русски, каждый до 100 знаков). Если фактов достаточно или это общий вопрос о законе — enough=true.\n"
    "Верни JSON: {\"enough\": true|false, \"questions\": [\"...\"]}")
PLAN = (
    "Человек спрашивает юриста RP-проекта. Ответ ищут по словам в законах и правилах сервера. Подумай, как нужные нормы "
    "могут называться В ТЕКСТЕ ЗАКОНА (официальные слова, синонимы, какой кодекс), и какие соседние нормы нужны для "
    "полного ответа. И отдельно 1–2 запроса — словами ПРАВИЛ ПРОЕКТА, если это касается игроков, лидеров и фракций: «трансфер состава», «ранг при "
    "приёме», «игра на твинках», «nonRP». Верни JSON: {\"queries\": [\"2–7 коротких поисковых запросов, 2–7 слов каждый\"]}")
MODES = {
    "q": ("Вопрос",
          "Ответь по структуре (пустые блоки пропусти, всего до 12 предложений):\n"
          "📌 **Коротко** — ответ в 1–2 предложениях: можно/нельзя, что грозит, ООС или IC\n"
          "📖 **Основание** — 1–3 самые точные нормы: документ, статья/пункт, цитата\n"
          "🔨 **Наказание** — точно как в тексте, и кто наказывает (администрация проекта или суд/полиция в игре)\n"
          "💡 **Важно** — исключения, примечания, от чего зависит\n"
          "Просят готовый текст (зачитать, сказать, отправить) — вместо «Коротко» поставь первым блок 🗣 **Что сказать** с "
          "полным текстом, затем ✅ **Порядок действий** по шагам; ограничение в 12 предложений тогда не действует."),
    "case": ("Разбор ситуации",
             "Разбери ситуацию пользователя. Структура ответа:\n⚖️ **Вывод** — кратко, кто прав/виноват "
             "(и в каком мире: ООС-правила или IC-законы)\n"
             "📌 **Нормы** — какие пункты/статьи затронуты (с цитатами)\n🔨 **Возможные последствия**\n"
             "✅ **Что делать сейчас** — пошагово (жалоба, доказательства, сроки)."),
    "doc": ("Составить документ",
            "Составь документ по ситуации пользователя (исковое заявление, жалоба, заявление или ходатайство — выбери "
            "подходящее). Структура: шапка (кому / от кого — оставь [поля] для заполнения), суть обращения, ссылки на "
            "нормы с номерами, требования, перечень доказательств, дата и подпись. Официально-деловой стиль. Не "
            "выдумывай факты — где данных нет, пиши [заполнить]. Если ниже дан ОБРАЗЕЦ ФОРМЫ или ШАБЛОН — строго "
            "соблюдай его структуру и порядок полей, все поля [заполнить] сохрани."),
    "defense": ("Защита по делу",
                "Член семьи — ответчик/обвиняемый по делу, оно описано ниже в «ПОДРОБНО ПО ДЕЛУ». Подготовь защиту:\n"
                "🛡 **Позиция** — линия защиты, слабые места обвинения\n📌 **Нормы** — что применимо (с цитатами)\n"
                "🏛 **Практика** — похожие решения из базы, если есть\n🧾 **Доказательства** — что собрать (видео с "
                "таймкодами, скриншоты, свидетели, логи)\n⏰ **Сроки** — что и когда подать (отзыв, ходатайства, "
                "апелляция); если сроков нет в документах — так и скажи, не выдумывай\n✍️ **Следующий шаг** — "
                "одно конкретное действие сегодня."),
}
ASK_MODES = ("case", "doc", "defense")  # тут сначала проверяем, хватает ли фактов
DOC_CHOICES = [app_commands.Choice(name=v[0], value=k) for k, v in TEMPLATES.items()]


def thread_name(question):
    """Название ветки по вопросу: первые слова, без переносов и упоминаний (Discord: до 100 знаков)."""
    import re
    q = re.sub(r"<[@#!&]?\d+>", "", question or "")
    q = " ".join(q.split())
    if len(q) > 80:
        q = q[:80].rsplit(" ", 1)[0] + "…"
    return ("⚖️ " + (q or "Вопрос юристу"))[:100]


def quote(text, n=700):
    text = text[:n] + ("…" if len(text) > n else "")
    return "\n".join("> " + ln for ln in text.splitlines() if ln.strip())




class TextDocModal(discord.ui.Modal, title="Добавить текст в базу знаний"):
    name = discord.ui.TextInput(label="Название документа", max_length=150)
    body = discord.ui.TextInput(label="Текст (можно вставить целиком)", style=discord.TextStyle.paragraph,
                                max_length=4000)

    def __init__(self, cat):
        super().__init__()
        self.cat = cat

    async def on_submit(self, inter: discord.Interaction):
        await add_document(inter, inter.response.send_message, self.name.value.strip(), self.cat, self.body.value)


async def add_document(inter, send, title, cat, content):
    """Файл или текст → в базу. Есть документ с тем же названием — спрашиваем: заменить или оставить оба."""
    kb = inter.client.kb
    old = kb.same(inter.guild.id, title, cat)
    if old:
        return await send(f"📄 «{title[:150]}» уже есть в базе (№{old['id']}, {len(old['content'] or '')} знаков). Это новая редакция?\n"
                          "Пока не выберешь, ничего не добавлю.", view=SameDocView(inter.user.id, old["id"], title, cat, content),
                          ephemeral=True, allowed_mentions=discord.AllowedMentions.none())
    try:
        doc_id, _ = kb.add(inter.guild.id, title, None, cat, content, inter.user.id)
    except ValueError as e:  # слишком длинный или база заполнена
        return await send(f"❌ Не добавил: {e}", ephemeral=True)
    await send(f"✅ Документ №{doc_id} «{title[:150]}» добавлен — {len(content)} знаков.", ephemeral=True)


class SameDocView(discord.ui.View):
    def __init__(self, author_id, doc_id, title, cat, content):
        super().__init__(timeout=600)
        self.author_id, self.doc_id, self.title, self.cat, self.content = author_id, doc_id, title, cat, content

    async def done(self, inter, replace):
        kb, gid = inter.client.kb, inter.guild.id
        self.stop()
        try:
            if replace and kb.replace(gid, self.doc_id, self.content, inter.user.id):
                text = f"✅ Документ №{self.doc_id} «{self.title[:150]}» обновлён — {len(self.content)} знаков."
            else:
                doc_id, _ = kb.add(gid, self.title, None, self.cat, self.content, inter.user.id)
                text = f"✅ Документ №{doc_id} «{self.title[:150]}» добавлен — {len(self.content)} знаков."
        except ValueError as e:
            text = f"❌ Не добавил: {e}"
        await inter.response.edit_message(content=text, view=None)

    @discord.ui.button(label="Заменить старый", emoji="🔁", style=discord.ButtonStyle.primary)
    async def swap(self, inter: discord.Interaction, _):
        await self.done(inter, True)

    @discord.ui.button(label="Оставить оба", emoji="📚", style=discord.ButtonStyle.secondary)
    async def both(self, inter: discord.Interaction, _):
        await self.done(inter, False)


class ClarifyModal(discord.ui.Modal, title="Уточнения для юриста"):
    def __init__(self, cog, ask):
        super().__init__()
        self.cog, self.ask, self.fields = cog, ask, []
        for i, q in enumerate(json.loads(ask["questions"])[:3], 1):
            f = discord.ui.TextInput(label=f"{i}. {q}"[:45], placeholder=q[:100], style=discord.TextStyle.paragraph,
                                     required=False, max_length=600)
            self.add_item(f)
            self.fields.append((q, f))

    async def on_submit(self, inter: discord.Interaction):
        await self.cog.asked(inter, self.ask, "\n".join(f"— {q} {f.value.strip()}" for q, f in self.fields if f.value.strip()))


class AskButton(discord.ui.DynamicItem[discord.ui.Button], template=r"lask:(?P<a>ans|asis):(?P<id>\d+)"):
    """Под уточняющими вопросами юриста. Вопрос лежит в базе (lawyer_asks) — кнопки переживают перезапуск."""

    def __init__(self, a, aid):
        label, emoji, style = (("Ответить на вопросы", "✍️", discord.ButtonStyle.primary) if a == "ans" else
                               ("Разобрать как есть", "▶️", discord.ButtonStyle.secondary))
        super().__init__(discord.ui.Button(label=label, emoji=emoji, style=style, custom_id=f"lask:{a}:{aid}"))
        self.a, self.aid = a, aid

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls(match["a"], int(match["id"]))

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Lawyer")
        ask = cog.bot.db.one("SELECT * FROM lawyer_asks WHERE id=? AND guild_id=?", self.aid, inter.guild.id) if inter.guild else None
        if not ask:
            return await cog.ask_gone(inter)
        if inter.user.id != ask["user_id"]:
            return await inter.response.send_message("Это не твой вопрос юристу.", ephemeral=True)
        if self.a == "ans":
            return await inter.response.send_modal(ClarifyModal(cog, ask))
        await cog.asked(inter, ask, "")


FIX_MAX = 3900  # столько инструкции юрист и читает


class FixModal(discord.ui.Modal, title="Поправить юриста"):
    text = discord.ui.TextInput(label="Как правильно?", style=discord.TextStyle.paragraph, min_length=3, max_length=500,
                                placeholder="По правилам проекта переводов из Правительства в ГИБДД нет: увольняешься и вступаешь заново")

    def __init__(self, cog, question):
        super().__init__()
        self.cog, self.question = cog, question

    async def on_submit(self, inter: discord.Interaction):
        db, line = self.cog.bot.db, " ".join(str(self.text.value).split())
        old = db.gget(inter.guild, "text:lawyer") or ""
        new = f"Поправка (вопрос «{self.question[:120]}»): {line}\n{old}".strip()
        if len(new) > FIX_MAX:
            return await inter.response.send_message("Инструкция юристу уже заполнена — сократи её на сайте: «Тексты» → «Инструкция юристу».",
                                                     ephemeral=True)
        db.gset(inter.guild, "text:lawyer", new)
        await inter.response.send_message("✍️ Запомнил. Теперь на такие вопросы отвечаю так. Посмотреть и убрать поправки: сайт → «Тексты» → "
                                          "«Инструкция юристу».", ephemeral=True)


class FixButton(discord.ui.DynamicItem[discord.ui.Button], template=r"lfix:(?P<v>1)"):
    """Под ответом юриста: руководство пишет, как правильно, и юрист это запоминает (text:lawyer)."""

    def __init__(self):
        super().__init__(discord.ui.Button(label="Поправить юриста", emoji="✏️", style=discord.ButtonStyle.secondary, custom_id="lfix:1"))

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls()

    async def callback(self, inter: discord.Interaction):
        cog = inter.client.get_cog("Lawyer")
        if not inter.guild or not cog.bot.has(inter.user, KB_STAFF):
            return await inter.response.send_message("Поправлять юриста может руководство семьи.", ephemeral=True)
        title = inter.message.embeds[0].title if inter.message and inter.message.embeds else ""
        await inter.response.send_modal(FixModal(cog, re.sub(r"^\W*[\w ]+:\s*", "", title or "").strip()))


class Lawyer(commands.Cog):
    kb = app_commands.Group(name="база", description="База знаний юриста: правила проекта, законы сервера", default_permissions=discord.Permissions(manage_messages=True))

    def __init__(self, bot):
        self.bot = bot
        self.cool = {}
        self.refreshing = set()  # серверы, где идёт /база обновить
        self.kept = set()  # документы, которым оставили прежний текст: скачанный подозрительно короткий
        if getattr(bot, "db", None) is not None:
            bot.db.c.executescript(CHANGES_SCHEMA)
            have = {r[1] for r in bot.db.c.execute("PRAGMA table_info(kb_docs)")}
            for col in ("tries", "next_try"):  # неудачных скачиваний подряд и когда пробовать снова
                if col not in have:
                    bot.db.c.execute(f"ALTER TABLE kb_docs ADD COLUMN {col} INTEGER DEFAULT 0")
            bot.db.c.commit()
            # «изменения» практики (жалобы/решения) в канал юриста не шлём — убрать то, что накопилось до починки
            bot.db.q("DELETE FROM kb_changes WHERE posted=0 AND doc_id IN "
                     "(SELECT id FROM kb_docs WHERE category='practice')")

    async def cog_load(self):
        self.warm_loop.start()
        self.auto_loop.start()

    async def cog_unload(self):
        self.warm_loop.cancel()
        self.auto_loop.cancel()

    # ---------- база сама следит за изменениями ----------
    async def fetch_for(self, g, r, session, acct):
        """Скачать документ базы так, как он устроен. «Практика» (жалоба + решение) — сборкой форум-монитора, а не
        постами автора: иначе решение теряется. → текст."""
        fw = self.bot.get_cog("ForumWatch")
        tid = thread_id(r["url"]) if r["url"] else None
        if r["category"] == "practice":
            if not (fw and tid):
                raise ValueError("практику обновляет форум-монитор")
            return await fw.practice_doc(g, tid)
        got = await fw.fetch_doc(g, r["url"]) if acct and fw and tid and fw.can_login(g) else None
        got = got or await self.fetch(g, r["url"], session=session)
        return got[1]

    def save_fetched(self, r, content):
        """Записать скачанный документ; изменился по смыслу — запомнить, что именно (для отчёта в канал юриста).
        → True, если изменился. Тему форума берём и сильно сократившейся: скачана она целиком (сбой любой страницы —
        исключение), значит, закон и правда сократили или отменили. Обычный сайт коротким ответом (страница ошибки) базу
        не затирает — такой документ остаётся в self.kept."""
        old = r["content"] or ""
        now = discord.utils.utcnow().isoformat()
        self.bot.db.q("UPDATE kb_docs SET tries=0, next_try=0 WHERE id=?", r["id"])
        # практику собирает форум-монитор: с шапкой «Раздел:» текст верный, даже если он короче испорченного старого
        whole = r["category"] == "practice" and content.startswith("Раздел:")
        shrunk = bool(old) and len(content) < len(old) * 0.3
        topic = "/threads/" in (r["url"] or "") and len(content) >= MIN_TOPIC
        self.kept.discard(r["id"])
        if shrunk and not whole and not topic:
            self.kept.add(r["id"])
            log.info("Юрист: «%s» пришёл подозрительно коротким (%s из %s знаков) — не затираю", r["title"],
                     len(content), len(old))
            self.bot.db.q("UPDATE kb_docs SET updated_at=? WHERE id=?", now, r["id"])  # проверен — дальше по кругу
            return False
        try:
            self.bot.kb.check_size(r["guild_id"], content, r["id"])
        except ValueError as e:
            log.info("Юрист: «%s» не обновлён — %s", r["title"], e)
            self.bot.db.q("UPDATE kb_docs SET updated_at=? WHERE id=?", now, r["id"])
            return False
        self.bot.db.q("UPDATE kb_docs SET content=?, updated_at=? WHERE id=?", content, now, r["id"])
        if r["category"] == "practice":
            return False  # жалобы и решения — не законы: обновляем молча, в канал юриста не пишем
        report = change_report(old, content) if old and old != content else []
        if not report:
            return False
        if shrunk:
            report.insert(0, f"❗ Документ сильно сократился: было {len(old)} знаков, стало {len(content)}. Возможно, закон отменён или "
                             "переписан — теперь там: «" + " ".join(content.split())[:200] + "»")
        # общий документ (guild_id=0) меняется у всех семей этого проекта — каждой в её канал юриста
        targets = [g.id for g in self.bot.home_guilds if projects.key_of(self.bot.db, g.id) == SHARED_PROJECT] if not r["guild_id"] else [r["guild_id"]]
        for gid in targets:
            self.bot.db.q("INSERT INTO kb_changes(guild_id, doc_id, title, url, report, ts) VALUES(?,?,?,?,?,?)",
                          gid, r["id"], r["title"], r["url"], "\n".join(report), int(time.time()))
        return True

    def due_docs(self, g, limit, broken=BROKEN_BATCH):
        """Документы со ссылками, не проверявшиеся сутки: свои + общие (общие проверяет только главный сервер), и в конце —
        до broken повреждённой практики. Кто недавно не скачался — ждёт своего срока (next_try)."""
        cutoff = (discord.utils.utcnow() - dt.timedelta(hours=REFRESH_SKIP_H)).isoformat()
        gids = (0, g.id) if self.bot.is_home(g) else (g.id, g.id)
        ts = int(time.time())
        bad = self.bot.db.all(
            "SELECT * FROM kb_docs WHERE guild_id IN (?, ?) AND url IS NOT NULL AND COALESCE(next_try, 0)<=? AND "
            f"{PRACTICE_BROKEN} ORDER BY COALESCE(tries, 0), updated_at LIMIT ?", *gids, ts, min(broken, limit)) if broken else []
        return self.bot.db.all(
            "SELECT * FROM kb_docs WHERE guild_id IN (?, ?) AND url IS NOT NULL AND COALESCE(next_try, 0)<=? AND "
            "category<>'practice' AND (updated_at IS NULL OR updated_at<?) ORDER BY updated_at LIMIT ?", *gids, ts, cutoff,
            limit - len(bad)) + bad

    def not_fetched(self, r):
        """Документ не скачался: следующая попытка — позже, и с каждым разом всё реже."""
        n = (r["tries"] or 0) + 1
        self.bot.db.q("UPDATE kb_docs SET tries=?, next_try=? WHERE id=?", n,
                      int(time.time()) + RETRY_H[min(n, len(RETRY_H)) - 1] * 3600, r["id"])

    @tasks.loop(minutes=30)
    async def auto_loop(self):
        """Раз в сутки каждый документ со ссылкой перекачивается (по AUTO_BATCH за заход, чтобы не грузить форум).
        Изменения копятся и уходят одним сообщением в канал юриста, когда круг пройден (или копятся > 6 ч)."""
        for g in list(self.bot.home_guilds):
            if not self.bot.feature(g, "lawyer:update") or g.id in self.refreshing:
                continue
            try:
                await self.auto_check(g)
                await self.post_changes(g)
            except Exception:  # noqa: BLE001
                log.exception("Юрист: сбой авто-проверки базы")

    @auto_loop.before_loop
    async def _auto_wait(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(300)  # после старта — сначала всё остальное

    async def auto_check(self, g):
        rows = self.due_docs(g, AUTO_BATCH)
        if not rows:
            return
        fw = self.bot.get_cog("ForumWatch")
        acct = bool(fw and fw.creds(g))
        refused = {}  # сайт → отказов подряд
        async with new_session() as s:
            for i, r in enumerate(rows):
                host = urlsplit(r["url"]).hostname
                if refused.get(host, 0) >= HOST_REFUSALS:
                    continue  # сайт сейчас не пускает — его документы в следующий заход
                if i:
                    await asyncio.sleep(3)
                try:
                    self.save_fetched(r, await self.fetch_for(g, r, s, acct))
                    refused[host] = 0
                except FetchBlocked as e:
                    if e.status == 429:  # «слишком часто» — документ не виноват
                        refused[host] = HOST_REFUSALS
                        continue
                    refused[host] = refused.get(host, 0) + 1
                    self.not_fetched(r)
                except Exception as e:  # noqa: BLE001 — недоступен: попробуем позже
                    log.info("Юрист: авто-проверка «%s» — %s", r["title"][:60], str(e)[:120])
                    self.not_fetched(r)
        self.bot.kb.invalidate()

    async def post_changes(self, g, force=False):
        """Накопленные изменения базы → одно сообщение в канал юриста (длинное — с файлом)."""
        rows = self.bot.db.all("SELECT * FROM kb_changes WHERE guild_id=? AND posted=0 ORDER BY id", g.id)
        if not rows:
            return
        circle_done = not self.due_docs(g, 1, broken=0)
        stale = time.time() - rows[0]["ts"] > 6 * 3600
        if not (force or circle_done or stale):
            return
        ch = self.bot.ch(g, "lawyer") or self.bot.ch(g, "botcmd")
        if not ch:
            return
        docs = {}
        for r in rows:
            docs.setdefault(r["doc_id"], r)  # один документ мог поменяться дважды — показываем последнее
            docs[r["doc_id"]] = r
        e = self.bot.embed(f"📚 Обновилась база юриста — изменено документов: {len(docs)}",
                           "Юрист уже отвечает по новой редакции. Что поменялось:", config.COLOR, g)
        full, cut = [], False
        for r in docs.values():
            name = f"[{r['title'][:80]}]({r['url']})" if r["url"] else r["title"][:80]
            body = r["report"]
            full.append(f"{r['title']}\n{r['url'] or ''}\n{body}\n")
            head, val = f"📄 {r['title'][:240]}", name + "\n" + body
            room = min(1024, REPORT_ROOM - len(e) - len(head))  # Discord считает всё: и названия полей, и заголовок
            if len(e.fields) >= 20 or room < 200:
                cut = True
                continue
            cut = cut or len(val) > room
            e.add_field(name=head, value=val[:room], inline=False)

        def file():
            return discord.File(io.BytesIO("\n".join(full).encode("utf-8")), filename="изменения-базы.txt")
        kw = {}
        if cut:
            e.set_footer(text="Полный список изменений — в файле")
            kw["file"] = file()
        try:
            try:
                await ch.send(embed=e, **kw)
            except discord.HTTPException as ex:
                if ex.status != 400:
                    raise
                log.warning("Юрист: Discord не принял отчёт об изменениях базы (%s) — отправляю файлом", ex)
                await ch.send(f"📚 Обновилась база юриста — изменено документов: {len(docs)}. Что поменялось — в файле.", file=file())
        except discord.HTTPException as ex:
            log.warning("Юрист: отчёт об изменениях базы не ушёл — %s", ex)
            return
        self.bot.db.q(f"UPDATE kb_changes SET posted=1 WHERE id IN ({','.join(str(r['id']) for r in rows)})")
        self.bot.db.q("DELETE FROM kb_changes WHERE posted=1 AND ts<?", int(time.time()) - 30 * 86400)

    @tasks.loop(minutes=20)
    async def warm_loop(self):
        """Смысловой индекс базы (эмбеддинги Gemini, бесплатно) — заранее, а не на вопросе: первый вопрос не ждёт,
        и смысловой поиск идёт по всей базе. Векторы исчезнувших кусков чистятся. Без ключа Gemini — поиск по словам."""
        for g in list(self.bot.home_guilds):
            if not self.bot.feature(g, "lawyer"):
                continue
            try:
                await self.bot.kb.warm(g.id, self.bot.ai_for(g))
            except Exception as e:  # noqa: BLE001 — лимит/сеть: дозаполним в следующий раз
                log.info("Юрист: индекс базы «%s» не досчитан — %s", g.name, str(e)[:120])

    @warm_loop.before_loop
    async def _warm_wait(self):
        await self.bot.wait_until_ready()

    async def fetch(self, guild, url, session=None):
        """Документ по ссылке: как гость, а закрытую тему форума — аккаунтом семьи (/форум вход), если он есть."""
        try:
            return await fetch_url(url, session=session)
        except (LoginRequired, NoAccess):
            fw = self.bot.get_cog("ForumWatch")
            got = await fw.fetch_doc(guild, url) if fw else None
            if not got:
                raise
            return got

    def may_ask(self, member):
        """Юрист отвечает по внутренней базе семьи (и за счёт её ИИ) — только семье и друзьям семьи."""
        return bool(self.bot.in_family(member) or self.bot.has(member, config.FAMILY_PLUS))

    def cooldown_left(self, uid, sec=15):
        last = self.cool.get(uid, float("-inf"))  # не 0: у только что включённой машины monotonic() сам меньше паузы
        left = sec - (time.monotonic() - last)
        if left > 0:
            return int(left) + 1
        self.cool[uid] = time.monotonic()
        return 0

    async def answer(self, gid, question, mode="q"):
        """→ (текст, источники, использован_ли_ИИ). gid — сервер семьи (её база знаний). Для других модулей."""
        res = await self.answer_full(gid, question, mode)
        return res["text"], res["sources"], res["ai"]

    def template_text(self, gid, question, key=None):
        """Образец документа: реальная форма из закреплённой темы форума (раздел «forms»), иначе встроенный шаблон."""
        key = key if key in TEMPLATES else pick_template(question)
        if not key:
            return ("ТИПЫ ДОКУМЕНТОВ: " + ", ".join(v[0] for v in TEMPLATES.values()) +
                    ". Выбери подходящий и соблюдай его обычную структуру.")
        name, body = TEMPLATES[key]
        sec = next((SECTIONS[f][0] for f, k in SECTION_TEMPLATE.items() if k == key), None)
        forms = [d for d in self.bot.kb.docs(gid, ["forms"]) if sec and sec.lower() in d["title"].lower()]
        if forms:
            return (f"ОБРАЗЕЦ ФОРМЫ С ФОРУМА ({forms[0]['title']}) — это официальный формат, соблюдай его:\n"
                    f"{forms[0]['content'][:3000]}")
        return f"ШАБЛОН «{name}» (структура форума; поля [..] сохрани, где нет данных):\n{body}"

    async def clarify(self, ai, question):
        """1–3 уточняющих вопроса, если для разбора не хватает фактов (иначе [])."""
        if "Уточнения:" in question or len(question) > 1500:
            return []
        try:
            data = await ai.ask_json(CLARIFY, question[:1500], max_tokens=250, light=True)
        except Exception as e:  # noqa: BLE001 — лимит/сеть: разбираем как есть
            log.info("Юрист: уточнения не получились (%s)", type(e).__name__)
            return []
        if not isinstance(data, dict) or data.get("enough", True) is not False:
            return []
        return [str(q).strip()[:100] for q in (data.get("questions") or []) if str(q).strip()][:3]

    def known_fields(self, gid, member):
        """Поля документа, которые бот знает сам (анкета, форум-список, профиль семьи) — вставить как есть.
        Ничего личного сверх игрового ника и статика."""
        lines = []
        if member is not None:
            r = self.bot.db.one("SELECT nick, static_id FROM applications WHERE guild_id=? AND user_id=? "
                                "AND COALESCE(nick, '')<>'' ORDER BY (status='accepted') DESC, id DESC LIMIT 1",
                                gid, member.id)
            p = self.bot.db.one("SELECT name, static_id FROM forum_people WHERE guild_id=? AND user_id=?", gid,
                                member.id) if r is None else None
            name = (r and r["nick"]) or (p and p["name"])
            static = (r and r["static_id"]) or (p and p["static_id"])
            if name:
                lines.append(f"Заявитель (от кого): {name}" + (f", static {static}" if static else ""))
        guild = self.bot.get_guild(gid)
        fam = self.bot.family(guild) if guild else {}
        if fam.get("server"):
            lines.append(f"Сервер: {fam['server']}")
        import datetime as _dt
        msk = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=3)
        lines.append("Дата: " + msk.strftime("%d.%m.%Y"))
        return ("ИЗВЕСТНЫЕ ПОЛЯ — вставь их в документ как есть; всё, чего нет здесь, в деле или в вопросе, оставь "
                "[заполнить]:\n" + "\n".join(lines)) if lines else ""

    async def answer_full(self, gid, question, mode="q", member=None, template=None, clarify=False, images=None,
                          case_id=None, history=""):
        """→ {text, sources, ai, mode, questions}. questions — не хватает фактов (тогда text пуст, спроси человека).
        member из семьи — юрист знает о делах против семьи (forumwatch); просят защиту по делу — режим defense.
        images — [(mime, bytes)] скрины жалобы/документа: читает Gemini или Claude; без зрения — только текст.
        case_id — дело из forum_cases (/юрист дело:): его карточка целиком идёт в запрос (поля документа из неё)."""
        bot = self.bot
        ai = bot.ai_for(gid)
        res = {"text": "", "sources": [], "ai": False, "mode": mode, "questions": []}
        if not ai.on:
            await bot.kb.prepare(gid)
            hits = bot.kb.search(gid, question, k=3)
            if not hits:
                res["text"] = ("В базе знаний ничего не нашлось по этому вопросу. Руководство может добавить документы: "
                               "`/база правила-проекта`, `/база ссылка`.")
                return res
            res["text"] = "🔎 Нашёл в правилах и законах (ИИ не подключён — показываю самые подходящие пункты):\n\n" + \
                "\n\n".join(f"📄 **{h['title']}**\n{quote(h['text'])}" for h in hits)
            res["sources"] = [(h["title"], h["url"]) for h in hits]
            return res
        fam, defense = "", False
        fw, guild = bot.get_cog("ForumWatch"), bot.get_guild(gid)
        if fw and guild and member is not None and bot.in_family(member) and bot.feature(guild, "forum"):
            try:
                fam, defense = fw.cases_context(guild, question, member)
            except Exception:  # noqa: BLE001 — без контекста дел юрист всё равно ответит
                log.exception("Юрист: контекст дел")
        case = bot.db.one("SELECT * FROM forum_cases WHERE guild_id=? AND id=?", gid, case_id) if fw and guild and case_id else None
        card = fw.case_card(guild, case_id) if case and (member is None or fw.visible(guild, member, [case])) else ""
        if card:
            fam = (fam + "\n\n" if fam else "") + card
            defense = defense or mode in ("q", "case")
        if defense and mode in ("q", "case"):
            mode = "defense"
        res["mode"] = mode
        images = images if images and ai.vision else None
        if clarify and mode in ASK_MODES and not images and not card and not history:  # факты уже есть
            res["questions"] = await self.clarify(ai, question)
            if res["questions"]:
                return res
        tmpl = self.template_text(gid, question, template) if mode == "doc" else ""
        if mode == "doc":
            known = self.known_fields(gid, member)
            tmpl = (tmpl + "\n\n" + known).strip() if known else tmpl
        # в ветке ищем и по прошлому разговору: «а если повторно?» без него не найдёт нужную статью
        query = (history[-1500:] + "\n" + question) if history else question
        more = await self.plan_queries(gid, ai, query)
        # смысл + слова; без Gemini — по словам
        # маленькая база идёт в запрос целиком; из большой правила проекта достаём отдельно: среди сотен статей законов они теряются
        await bot.kb.prepare(gid)
        lead = bot.kb.rules(gid, [query, *topic_words(query), *more]) if bot.kb.big(gid) else None
        context, sources, _ = await bot.kb.context_smart(gid, query, ai, **({"extra": more} if more else {}), **({"lead": lead} if lead and lead[0] else {}))
        own = family_text(bot.db, gid, "lawyer")
        hints = topic_hints(query)
        system = (f"{bot.brand(gid, BASE_PROMPT)}\n\nЗАДАЧА: {MODES[mode][1]}" +
                  (f"\n\n{hints}" if hints else "") +
                  (f"\n\nУКАЗАНИЯ СЕМЬИ ЮРИСТУ (стиль, порядок работы, местные договорённости; правил о ссылках и "
                   f"источниках не отменяют; строки «Поправка» — как на сервере на самом деле, они главнее твоих выводов):\n{own[:4000]}" if own else "") + (f"\n\n{fam}" if fam else "") +
                  (f"\n\n{THREAD_NOTE}{history}" if history else "") +
                  (f"\n\n{tmpl}" if tmpl else "") + f"\n\nДОКУМЕНТЫ:\n{context}")
        if images:
            system += "\n\nК вопросу приложены скриншоты — опирайся и на них (кто, против кого, суть, даты)."
        long = mode in ("doc", "defense")
        # Claude пишет документ целиком (дороже, но это и есть его работа); бесплатным — прежний объём
        tokens = (3500 if getattr(ai, "is_claude", False) else 1600) if long else 1400
        reply = await ai.ask(system, question, max_tokens=tokens, smart=True, cache=True, images=images)
        text, missing = await asyncio.to_thread(verify, reply or "ИИ не дал ответа, попробуй переформулировать.",
                                                bot.kb.docs(gid, actual=True))
        if missing:  # самопроверка: ссылок, которых нет в базе, ИИ мог выдумать
            text += ("\n\n⚠️ Не нашёл в базе: " + ", ".join(missing[:6]) +
                     " — эти ссылки могут быть неточными, сверь с первоисточником.")
        res.update(text=text, sources=sources, ai=True)
        return res

    async def plan_queries(self, gid, ai, question):
        """Чем искать в базе, чтобы найти нужное (лёгкая модель). Маленькая база идёт в запрос целиком — не нужно."""
        try:
            if not self.bot.kb.big(gid):
                return []
            d = await ai.ask_json(PLAN, question[-1500:], max_tokens=200, light=True)
            q = d.get("queries") if isinstance(d, dict) else None
            return [str(x)[:120] for x in q if str(x).strip()][:7] if isinstance(q, list) else []
        except Exception as e:  # noqa: BLE001 — без плана ищем по самому вопросу
            log.info("Юрист: план поиска не вышел — %s", str(e)[:120])
            return []

    async def safe_full(self, gid, question, mode="q", **kw):
        try:
            return await self.answer_full(gid, question, mode, **kw)
        except AIUnavailable as e:
            return {"text": f"⚠️ {e}", "sources": [], "ai": False, "mode": mode, "questions": []}
        except Exception as e:  # noqa: BLE001
            log.exception("Юрист")
            return {"text": f"❌ Ошибка: {e}", "sources": [], "ai": False, "mode": mode, "questions": []}

    async def ask_gone(self, inter):
        """Вопрос уже разобран или устарел: кнопки убираем, чтобы никто не ждал ответа."""
        await inter.response.edit_message(view=None)
        await inter.followup.send("Этот вопрос уже разобран или устарел — задай его ещё раз.", ephemeral=True)

    async def asked(self, inter, ask, extra):
        """Ответили на уточнения (или «разобрать как есть») — разбор. Строку забираем одним запросом: второго разбора не будет."""
        if not self.bot.db.q("DELETE FROM lawyer_asks WHERE id=?", ask["id"]).rowcount:
            return await self.ask_gone(inter)
        await inter.response.defer(thinking=True)
        try:
            await inter.message.edit(view=None)
        except (discord.HTTPException, AttributeError):
            pass
        q = ask["question"] + (f"\n\nУточнения:\n{extra}" if extra else "\n\nУточнения: нет, разбирай как есть")
        res = await self.safe_full(ask["guild_id"], q, ask["mode"], member=inter.user, template=ask["template"])
        await self.send_answer(inter.followup.send, ask["question"], res["text"], res["sources"], res["mode"], inter.guild)

    async def ask_back(self, send, question, res, author_id, gid, template=None, thread=False):
        """Не хватает фактов — вопросы и кнопки «ответить» / «разобрать как есть». thread — разговор идёт в ветке юриста:
        только там бот поймёт и ответ обычным сообщением."""
        db, ts = self.bot.db, int(time.time())
        db.q("DELETE FROM lawyer_asks WHERE ts<?", ts - ASK_KEEP)
        aid = db.q("INSERT INTO lawyer_asks(guild_id, user_id, question, mode, template, questions, ts) VALUES(?,?,?,?,?,?,?)", gid,
                   author_id, question, res["mode"], template, json.dumps(res["questions"], ensure_ascii=False), ts).lastrowid
        v = discord.ui.View(timeout=None)
        v.add_item(AskButton("ans", aid))
        v.add_item(AskButton("asis", aid))
        e = self.bot.embed(f"⚖️ {MODES[res['mode']][0]}: нужно пару уточнений",
                           "Чтобы разбор был по делу, ответь:\n" + "\n".join(f"**{i}.** {q}" for i, q in
                                                                          enumerate(res["questions"], 1)) +
                           ("\n\nМожно кнопкой ниже или просто написать ответ сообщением в этой ветке." if thread else
                            "\n\nОтветить — кнопкой ниже."),
                           config.COLOR, self.bot.get_guild(gid))
        await send(embed=e, view=v)

    async def send_answer(self, send, question, text, sources, mode, guild, followup=False):
        title = f"⚖️ {'Уточнение' if followup else MODES[mode][0]}: {question[:200]}"
        src = [f"[{t}]({u})" if u else t for t, u in sources[:6]]
        if mode == "doc" or len(text) > 3900:
            body = text if len(text) <= 3900 and mode != "doc" else text[:1500] + "…"
            e = self.bot.embed(title, body + "\n\n📎 Готовый текст к копированию — в файле.", config.COLOR, guild)
            if src:
                e.add_field(name="Источники", value="\n".join(src)[:1024], inline=False)
            await send(embed=e, file=discord.File(io.BytesIO(text.encode("utf-8")), filename="документ.txt"))
        else:
            e = self.bot.embed(title, text, config.COLOR, guild)
            if src:
                e.add_field(name="Источники", value="\n".join(src)[:1024], inline=False)
            e.set_footer(text=f"ИИ: {self.bot.ai_for(guild).name} · проверяй важное по первоисточнику · "
                              f"{self.bot.brand(guild, config.FOOTER)}")
            v = discord.ui.View(timeout=None)
            v.add_item(FixButton())
            await send(embed=e, view=v)

    # ---------- команды для всех ----------
    @app_commands.default_permissions(manage_messages=True)  # участникам — кнопкой (панель) или речью
    @app_commands.command(name="юрист", description="ИИ-юрист: вопрос, разбор ситуации или составление документа")
    @app_commands.rename(question="вопрос_или_ситуация", mode="режим", doc="документ", case="дело")
    @app_commands.describe(doc="Какой документ составить (по формату форума): иск, апелляция, обращение…",
                           case="Дело с форума из списка семьи — юрист возьмёт стороны, номер, текст и решение")
    @app_commands.choices(mode=[app_commands.Choice(name=v[0], value=k) for k, v in MODES.items()], doc=DOC_CHOICES)
    async def lawyer_cmd(self, inter: discord.Interaction, question: str, mode: app_commands.Choice[str] = None,
                         doc: app_commands.Choice[str] = None, case: str = None):
        mode = "doc" if doc else (mode.value if mode else "q")
        template = doc.value if doc else None
        if not self.may_ask(inter.user):
            return await inter.response.send_message(GUEST_NO, ephemeral=True)
        left = self.cooldown_left(inter.user.id)
        if left:
            return await inter.response.send_message(f"⏳ Подожди {left} сек.", ephemeral=True)
        await inter.response.defer(thinking=True)
        case_id = int(case) if case and str(case).isdigit() else None
        res = await self.safe_full(inter.guild.id, question, mode, member=inter.user, template=template, clarify=True,
                                   case_id=case_id)
        if res["questions"]:
            return await self.ask_back(inter.followup.send, question, res, inter.user.id, inter.guild.id, template)
        await self.send_answer(inter.followup.send, question, res["text"], res["sources"], res["mode"], inter.guild)

    @lawyer_cmd.autocomplete("case")
    async def case_ac(self, inter: discord.Interaction, current: str):
        if not self.may_ask(inter.user):
            return []
        cur = (current or "").lower()
        rows = self.bot.db.all("SELECT * FROM forum_cases WHERE guild_id=? "
                               "ORDER BY (status='pending') DESC, updated_ts DESC LIMIT 60", inter.guild.id)
        fw = self.bot.get_cog("ForumWatch")
        rows = fw.visible(inter.guild, inter.user, rows) if fw else []
        out = []
        for r in rows:
            name = f"{r['title'] or 'дело'} — {r['defendant'] or '?'}"
            if cur and cur not in name.lower() and cur != str(r["case_no"] or ""):
                continue
            out.append(app_commands.Choice(name=name[:100], value=str(r["id"])))
        return out[:25]

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or not message.guild or not (message.content or message.attachments):
            return
        if not self.bot.feature(message.guild, "lawyer:channel"):
            return
        lawyer_ch = self.bot.ch(message.guild, "lawyer")
        in_channel = bool(lawyer_ch and message.channel.id == lawyer_ch.id)
        in_thread = bool(lawyer_ch and isinstance(message.channel, discord.Thread)
                         and message.channel.parent_id == lawyer_ch.id)  # ветка вопроса — разговор с юристом
        me = self.bot.user.id
        # только явное упоминание в тексте: ответ на сообщение бота (reply) — не вопрос юристу
        mentioned = (f"<@{me}>" in message.content or f"<@!{me}>" in message.content) and not message.mention_everyone
        if not (in_channel or in_thread or mentioned):
            return
        asst = self.bot.get_cog("Assistant")
        if asst and asst.claims(message, in_lawyer_channel=in_channel or in_thread):
            return  # это просьба помощнику «Швейцар» — он ответит сам, двух ответов не надо
        if not self.may_ask(message.author):
            if not self.cooldown_left(("гость", message.author.id), GUEST_SEC):  # отказ — один раз, а не на каждое сообщение
                await message.reply(GUEST_NO, mention_author=False)
            return
        question = message.content.replace(self.bot.user.mention, "").replace(f"<@!{self.bot.user.id}>", "").strip()
        images = await read_images(message) if self.bot.ai_for(message.guild).vision else []
        if images and len(question) < 3:
            question = "Разбери скриншот: что это за документ/жалоба, кто против кого, суть, что делать."
        if len(question) < 3:
            if message.attachments and not images and in_channel:
                await message.reply("Картинки мой ИИ сейчас не читает — пришли суть текстом.", mention_author=False)
            return
        left = self.cooldown_left(message.author.id)
        if left:
            return await message.reply(f"⏳ Подожди {left} сек.", delete_after=8, mention_author=False)
        history = await self.thread_history(message.channel, message, lawyer_ch) if in_thread else ""
        mode = "case" if len(question) >= 150 else "q"  # длинное сообщение — это описание ситуации
        where = message.channel
        if in_channel:  # вопрос в канале юриста — ответ в отдельной ветке на это сообщение, канал не засоряется
            try:
                where = await message.create_thread(name=thread_name(question), auto_archive_duration=1440)
            except discord.HTTPException as e:
                log.info("Юрист: ветку не создал (%s) — отвечаю в канале", e)
                where = None

        async def send(**kw):
            try:
                if where is None or where is message.channel:
                    return await message.reply(mention_author=False, **kw)
                return await where.send(**kw)
            except discord.NotFound as e:  # пока юрист думал, ветку или вопрос удалили — отвечать некуда
                log.info("Юрист: ответ некуда отправить — %s", e)
                return None
        async with (where or message.channel).typing():
            res = await self.safe_full(message.guild.id, question, mode, member=message.author, clarify=True,
                                       images=images or None, history=history)
        if res["questions"]:
            return await self.ask_back(send, question, res, message.author.id, message.guild.id,
                                       thread=in_thread or in_channel and where is not None)
        title = question if not history else (self.first_question(history) or question)
        await self.send_answer(send, title, res["text"], res["sources"], res["mode"], message.guild,
                               followup=bool(history))

    async def thread_history(self, thread, message, lawyer_ch, limit=12):
        """Разговор в ветке юриста до этого сообщения: исходный вопрос + реплики (ответы бота — из embed)."""
        lines = []
        try:
            start = thread.starter_message or await lawyer_ch.fetch_message(thread.id)  # id ветки = id сообщения
            if start and start.content:
                lines.append(f"Вопрос ({start.author.display_name}): {start.content[:1500]}")
        except (discord.HTTPException, AttributeError):
            pass
        try:
            msgs = [m async for m in thread.history(limit=limit, before=message)]
        except discord.HTTPException:
            msgs = []
        for m in reversed(msgs):
            if m.author.id == self.bot.user.id:
                e = m.embeds[0] if m.embeds else None
                body = ((e.description or "") if e else m.content or "")[:1500]
                if body:
                    lines.append(f"Юрист (ты): {body}")
            elif m.content:
                lines.append(f"{m.author.display_name}: {m.content[:800]}")
        text = "\n".join(lines)
        return text[-6000:]

    @staticmethod
    def first_question(history):
        head = history.split("\n", 1)[0]
        return head.split(": ", 1)[1] if head.startswith("Вопрос (") and ": " in head else ""

    # ---------- база знаний ----------
    @kb.command(name="найти", description="Найти пункт в правилах и законах (работает без ИИ)")
    @app_commands.rename(query="запрос")
    async def kb_find(self, inter: discord.Interaction, query: str):
        if not self.may_ask(inter.user):
            return await inter.response.send_message(GUEST_NO, ephemeral=True)
        await inter.response.defer(ephemeral=True)  # после обновления законов поиск собирается несколько секунд
        gid = inter.guild_id or 0
        await self.bot.kb.prepare(gid)
        hits = self.bot.kb.search(gid, query, k=4)
        if not hits:
            return await inter.followup.send("Ничего не нашлось.", ephemeral=True)
        e = self.bot.embed(f"🔎 {query[:200]}", None, config.COLOR, inter.guild)
        for h in hits:
            e.add_field(name=f"📄 {h['title'][:240]}", value=quote(h["text"], 900)[:1024], inline=False)
        await inter.followup.send(embed=e, ephemeral=True)

    @kb.command(name="квиз", description="Запустить квиз по законам и правилам прямо сейчас (итоги через 3 дня)")
    async def kb_quiz(self, inter: discord.Interaction):
        if not self.bot.has(inter.user, KB_STAFF):
            return await inter.response.send_message("⛔ Недостаточно прав.", ephemeral=True)
        quiz = self.bot.get_cog("Quiz")
        if not quiz:
            return await inter.response.send_message("Модуль квиза не загружен.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        ok, text = await quiz.make(inter.guild, inter.user)
        if ok and not self.bot.feature(inter.guild, "lawyer:quiz"):
            text += "\nЧтобы квиз выходил сам каждую субботу — `/настройки` → «ИИ-юрист» → «Квиз недели»."
        await inter.followup.send(text if ok else f"❌ {text}", ephemeral=True)

    @kb.command(name="правила-проекта", description="Загрузить основные правила игрового проекта (с открытых страниц)")
    async def kb_project(self, inter: discord.Interaction):
        if not self.bot.has(inter.user, KB_STAFF):
            return await inter.response.send_message("⛔ Недостаточно прав.", ephemeral=True)
        proj = projects.info(self.bot.db, inter.guild.id)
        urls = proj["rules"]
        if not urls:
            return await inter.response.send_message(
                f"ℹ️ Для проекта «{proj['name']}» у меня нет открытых страниц с правилами. "
                + (proj.get("note") or "Загрузите правила в базу юриста текстом или файлом: `/база текст`, `/база файл`."),
                ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        ok, bad = [], []
        for i, url in enumerate(urls, 1):
            try:
                title, content, url2 = await fetch_url(url)
                self.bot.kb.add(0, title, url2, "ooc", content, inter.user.id)  # правила проекта — общие для всех семей
                ok.append(f"✅ {title} ({len(content) // 1000} тыс. знаков)")
            except Exception as e:
                bad.append(f"❌ {url} — {e}")
            if i % 3 == 0:
                try:
                    await inter.edit_original_response(content=f"⏳ Загружаю… {i}/{len(urls)}")
                except discord.HTTPException:
                    pass
        await inter.edit_original_response(content=None, embed=self.bot.embed(
            f"📘 Правила проекта: загружено {len(ok)}/{len(urls)}", "\n".join(ok + bad)[:4000],
            config.GREEN if ok else config.RED, inter.guild))

    @kb.command(name="ссылка", description="Добавить документ по ссылке (тема форума, закон, кодекс)")
    @app_commands.rename(url="ссылка", cat="раздел", title="название")
    @app_commands.choices(cat=CAT_CHOICES)
    async def kb_url(self, inter: discord.Interaction, url: str, cat: app_commands.Choice[str], title: str = None):
        if not self.bot.has(inter.user, KB_STAFF):
            return await inter.response.send_message("⛔ Недостаточно прав.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        try:
            t, content, url2 = await self.fetch(inter.guild, url)
        except Exception as e:
            return await inter.followup.send(f"❌ Не получилось скачать: {e}\nМожно добавить текстом: `/база текст` "
                                             "или файлом: `/база файл`.", ephemeral=True)
        try:
            doc_id, new = self.bot.kb.add(inter.guild.id, title or t, url2, cat.value, content, inter.user.id)
        except ValueError as e:  # слишком длинный или база заполнена
            return await inter.followup.send(f"❌ Не добавил: {e}", ephemeral=True)
        await inter.followup.send(f"✅ {'Добавлен' if new else 'Обновлён'} документ №{doc_id} «{title or t}» — "
                                  f"{len(content)} знаков.", ephemeral=True)

    @kb.command(name="файл", description="Добавить документ файлом (.txt, .md, .pdf, .html)")
    @app_commands.rename(file="файл", cat="раздел", title="название")
    @app_commands.choices(cat=CAT_CHOICES)
    async def kb_file(self, inter: discord.Interaction, file: discord.Attachment, cat: app_commands.Choice[str],
                      title: str = None):
        if not self.bot.has(inter.user, KB_STAFF):
            return await inter.response.send_message("⛔ Недостаточно прав.", ephemeral=True)
        if file.size > 8 * 1024 * 1024:
            return await inter.response.send_message("Файл больше 8 МБ.", ephemeral=True)
        await inter.response.defer(ephemeral=True, thinking=True)
        try:
            content = await asyncio.to_thread(read_file, file.filename, await file.read())  # PDF — не в цикле событий
        except Exception as e:
            return await inter.followup.send(f"❌ Не смог прочитать файл: {e}", ephemeral=True)
        if len(content) < 20:
            return await inter.followup.send("В файле почти нет текста.", ephemeral=True)
        await add_document(inter, inter.followup.send, title or file.filename.rsplit(".", 1)[0], cat.value, content)

    @kb.command(name="текст", description="Добавить документ, вставив текст")
    @app_commands.rename(cat="раздел")
    @app_commands.choices(cat=CAT_CHOICES)
    async def kb_text(self, inter: discord.Interaction, cat: app_commands.Choice[str]):
        if not self.bot.has(inter.user, KB_STAFF):
            return await inter.response.send_message("⛔ Недостаточно прав.", ephemeral=True)
        await inter.response.send_modal(TextDocModal(cat.value))

    @kb.command(name="список", description="Документы в базе знаний")
    async def kb_list(self, inter: discord.Interaction):
        rows = self.bot.db.all("SELECT id, title, url, category, LENGTH(content) n, updated_at FROM kb_docs "
                               "WHERE guild_id IN (?, ?) ORDER BY category, id", *self.bot.kb.gids(inter.guild.id))
        old = outdated([dict(r) for r in rows])
        lines = [("🕓 старая редакция, не использую · " if r["id"] in old else "") + f"`{r['id']}` {config.KB_CATEGORIES.get(r['category'], r['category'])[:2]} "
                 f"{'[' + r['title'][:70] + '](' + r['url'] + ')' if r['url'] else r['title'][:70]} · "
                 f"{r['n'] // 1000} тыс. · {r['updated_at'][:10]}" for r in rows]
        total = self.bot.kb.total_chars(inter.guild.id)
        await inter.response.send_message(embed=self.bot.embed(
            f"📚 База знаний: {len(rows)} док. + правила семьи", ("\n".join(lines) or "Пусто. Начни с `/база правила-проекта`")
            [:3800] + f"\n\nВсего ≈ {total // 1000} тыс. знаков · ИИ: {self.bot.ai_for(inter.guild).name}", config.COLOR, inter.guild),
            ephemeral=True)

    @kb.command(name="удалить", description="Удалить документ из базы")
    @app_commands.rename(doc_id="номер")
    async def kb_del(self, inter: discord.Interaction, doc_id: int):
        if not self.bot.has(inter.user, KB_STAFF):
            return await inter.response.send_message("⛔ Недостаточно прав.", ephemeral=True)
        if not self.bot.db.one("SELECT 1 FROM kb_docs WHERE guild_id=? AND id=?", inter.guild.id, doc_id):
            return await inter.response.send_message("Нет такого документа (общие правила проекта удалить нельзя).",
                                                     ephemeral=True)
        self.bot.kb.delete(inter.guild.id, doc_id)
        await inter.response.send_message(f"🗑 Документ №{doc_id} удалён.", ephemeral=True)

    @kb.command(name="обновить", description="Заново скачать документы со ссылками — в фоне, отчёт придёт в ЛС")
    @app_commands.rename(again="всё_заново")
    @app_commands.describe(again="Да — перекачать всё; нет — продолжить, пропуская обновлённые за последние сутки")
    async def kb_refresh(self, inter: discord.Interaction, again: bool = False):
        if not self.bot.has(inter.user, KB_STAFF):
            return await inter.response.send_message("⛔ Недостаточно прав.", ephemeral=True)
        g = inter.guild
        if g.id in self.refreshing:
            return await inter.response.send_message("⏳ Обновление уже идёт — ход и отчёт приходят в ЛС тому, кто "
                                                     "его запустил.", ephemeral=True)
        rows = self.bot.db.all(f"SELECT *, {PRACTICE_BROKEN} AS broken FROM kb_docs WHERE guild_id IN (?, ?) "
                               "AND url IS NOT NULL ORDER BY id", *self.bot.kb.gids(g.id))
        # «Практику» (жалобы + решения) ведёт форум-монитор — перекачиваем только повреждённую
        rows = [r for r in rows if r["category"] != "practice" or r["broken"]]
        fresh = (discord.utils.utcnow() - dt.timedelta(hours=REFRESH_SKIP_H)).isoformat()
        todo = rows if again else [r for r in rows if r["broken"] or not (r["updated_at"] and r["updated_at"] > fresh)]
        if not todo:
            return await inter.response.send_message(f"✅ Все {len(rows)} документов обновлялись за последние "
                                                     f"{REFRESH_SKIP_H} ч. Перекачать всё — `всё_заново: True`.",
                                                     ephemeral=True)
        mins = len(todo) * 4 // 60 + 1
        await inter.response.send_message(
            f"🔄 Обновляю {len(todo)} из {len(rows)} документов"
            + (f" (свежие за {REFRESH_SKIP_H} ч пропускаю)" if len(todo) < len(rows) else "")
            + f" — примерно {mins} мин. Ход и итог пришлю тебе в ЛС.\nОбновление бота посреди процесса ничего не "
              "ломает: готовое сохраняется сразу, повторный запуск продолжит с места остановки.", ephemeral=True)
        self.refreshing.add(g.id)
        self.bot.spawn(self.refresh_run(g, inter.user, todo, len(rows)))

    async def refresh_run(self, g, who, rows, total):
        """Фоновое обновление базы: форум — сразу аккаунтом семьи (меньше запросов, нет «гостевых» 403), при
        анти-флуде — пауза и ещё попытка. Каждый документ сохраняется сразу. Ход — одним сообщением в ЛС."""
        fw = self.bot.get_cog("ForumWatch")
        acct = bool(fw and fw.creds(g))
        ok, changed, errs = 0, 0, {}
        progress, t0 = None, time.monotonic()

        async def say(text):
            nonlocal progress
            try:
                if progress is None:
                    progress = await who.send(text)
                else:
                    await progress.edit(content=text)
            except discord.HTTPException:
                pass
        try:
            async with new_session() as s:
                for i, r in enumerate(rows, 1):
                    if i > 1:
                        await asyncio.sleep(2)  # вежливо, чтобы форум не включал анти-флуд
                    for attempt in range(2):
                        try:
                            if self.save_fetched(r, await self.fetch_for(g, r, s, acct)):
                                changed += 1
                            if r["id"] in self.kept:
                                errs.setdefault(SHRUNK, []).append(r)
                            else:
                                ok += 1
                            break
                        except FetchBlocked:
                            if attempt == 0:  # форум притормозил — переждать (сколько он просил) и ещё раз
                                if forum_rest() > 60:
                                    await say(f"⏳ Форум попросил сбавить обороты: пауза {(forum_rest() + 59) // 60} мин, потом продолжу. "
                                              f"Готово {ok} из {len(rows)}.")
                                await asyncio.sleep(max(60, forum_rest() + 5))
                                continue
                            errs.setdefault("⏳ форум не пустил (анти-флуд) — повтори позже", []).append(r)
                        except LoginError:
                            errs.setdefault("🔑 вход на форум не работает — владелец сервера: `/форум вход`", []).append(r)
                            break
                        except LoginRequired:
                            errs.setdefault("🔒 тема закрыта, аккаунта форума нет (`/форум вход`)", []).append(r)
                            break
                        except Exception as e:  # noqa: BLE001
                            errs.setdefault(refresh_reason(e), []).append(r)
                            break
                    if i % 10 == 0 and i < len(rows):
                        self.bot.kb.invalidate()
                        left = int((time.monotonic() - t0) / i * (len(rows) - i) / 60) + 1
                        await say(f"⏳ Обновляю базу юриста: {i}/{len(rows)} · готово {ok} · "
                                  f"ошибок {sum(map(len, errs.values()))} · осталось ~{left} мин")
        finally:
            self.refreshing.discard(g.id)
            self.bot.kb.invalidate()
        lines = [f"🔄 База юриста обновлена: **{ok}** из {len(rows)}" +
                 (f" (всего в базе со ссылками — {total})" if total != len(rows) else "") + "." +
                 (f" Изменились по тексту: **{changed}** — что именно, написал в канал юриста." if changed else
                  " По тексту ничего не поменялось.")]
        try:
            await self.post_changes(g, force=True)
        except Exception:  # noqa: BLE001
            log.exception("Юрист: отчёт об изменениях")
        for why, rs in errs.items():
            lines.append(f"\n**{why}** — {len(rs)}:")
            lines += [f"• №{r['id']} {r['title'][:60]}" for r in rs[:8]]
            if len(rs) > 8:
                lines.append(f"• … и ещё {len(rs) - 8} (полный список — в файле)")
        if errs:
            lines.append("\nЕщё раз `/база обновить` — пройдёт только по тому, что не обновилось.")
        full = "\n".join(f"{why}\t№{r['id']}\t{r['title']}\t{r['url']}" for why, rs in errs.items() for r in rs)
        kw = {"file": discord.File(io.BytesIO(full.encode("utf-8")), filename="ошибки-базы.txt")} if errs else {}
        try:
            await who.send("\n".join(lines)[:1900], **kw)
        except discord.HTTPException:
            pass


def refresh_reason(e):
    """Причина ошибки — понятными словами (для группировки в отчёте)."""
    t = str(e)
    if "404" in t:
        return "🗑 страницы больше нет (тему удалили или перенесли) — удали документ: `/база удалить`"
    if "почти нет текста" in t:
        return "📄 в теме почти нет текста"
    if isinstance(e, asyncio.TimeoutError) or "imeout" in t:
        return "⌛ сайт не ответил вовремя — повтори позже"
    return f"❌ {type(e).__name__}: {t[:80]}"


async def setup(bot):
    bot.add_dynamic_items(AskButton, FixButton)
    await bot.add_cog(Lawyer(bot))
