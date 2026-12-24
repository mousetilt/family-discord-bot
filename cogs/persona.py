# -*- coding: utf-8 -*-
"""Характер Швейцара: он помнит людей и по-разному к ним относится.
• Досье на каждого: заметки (прозвища, обещания, обиды, приколы) и «отношение» от −100 до 100. Заметки и оценку
  предлагает сам ИИ после каждого разговора; обиды он не прощает — отношение само не восстанавливается.
• Настроение по времени суток — подмешивается в каждый ответ.
• В войсе: иногда встречает входящих личной фразой; если человек долго сидит один — заходит проведать, спрашивает,
  как дела, и предлагает кого-нибудь позвать.
• /помощник досье — что Швейцар о тебе помнит; забудь_меня — стереть; любимчики — кого он любит и кого нет."""
import asyncio
import datetime as dt
import json
import logging
import random
import sys
import time
import types

import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import character, config
from core.botcore import guarded, now
from core.family import in_hours, safe_num

log = logging.getLogger("family-bot.persona")
MAX_NOTES = 15
GREET_EVERY = 4 * 3600      # одного человека встречаем в войсе не чаще
GREET_GAP = 120             # и вообще не чаще, чем раз в 2 минуты
GREET_CHANCE = 0.7
ALONE_MIN = 20 * 60         # столько человек должен просидеть один, чтобы Швейцар зашёл проведать
VISIT_EVERY = 6 * 3600      # к одному человеку — не чаще
VISIT_FAIL = 60 * 60        # не вышло зайти (голос не поднялся, нет прав) — пауза, а не попытка каждые 2 минуты
VISIT_GAP = 45 * 60         # и вообще не чаще
VISIT_HOURS = (8, 2)        # по Москве: с 08:00 до 02:00, ночью людей не дёргаем
VISIT_WAIT = 150            # сек ждём ответа, потом уходим
VISIT_IDLE = 5 * 60         # в гостях молчат 5 минут — уходим
CATCHUP_HOURS = 12          # пересказ «что пропустил» — если человека не было в войсе столько часов

VOICE_SYSTEM = f"""Ты «Швейцар» — наглый, языкастый, злопамятный, но свой в доску старый швейцар RP-семьи
«{config.FAMILY}» в Discord. Сейчас ты говоришь ГОЛОСОМ в голосовом канале. Ответь ОДНОЙ короткой живой репликой
(до 22 слов), на «ты», можно с подколом и матом, без эмодзи, без разметки, без кавычек. Не начинай со слова «Привет»
каждый раз — здоровайся по-разному. Без шуток про национальность, болезни и родных."""
VOICE_CUSTOM = f"""Ты «Швейцар» — помощник RP-семьи «{config.FAMILY}» в Discord. Сейчас ты говоришь ГОЛОСОМ в голосовом
канале. Ответь ОДНОЙ короткой живой репликой (до 22 слов), без эмодзи, без разметки, без кавычек. Не начинай со слова
«Привет» каждый раз — здоровайся по-разному. Твой характер (его задала семья):
"""


def msk():
    return now() + dt.timedelta(hours=config.GATHER_UTC_OFFSET)


def mood_now():
    t = msk()
    h, wd = t.hour, t.weekday()
    if 2 <= h < 7:
        m = "сонный и ворчишь: нормальные люди в это время спят"
    elif 7 <= h < 11:
        m = "не выспался и бурчишь, пока не раскачался"
    elif 11 <= h < 17:
        m = "деловой и слегка скучаешь: народу мало"
    elif 17 <= h < 23:
        m = "бодрый и в ударе: самое время для движухи"
    else:
        m = "уставший, но ещё язвишь: день был длинный"
    if wd == 0 and h >= 7:
        m += "; к тому же понедельник — ты не в духе"
    elif wd in (4, 5) and h >= 17:
        m += "; к тому же вечер выходных — настроение гулять"
    days = ["понедельник", "вторник", "среда", "четверг", "пятница", "суббота", "воскресенье"]
    return f"Сейчас {t:%H:%M} по Москве, {days[wd]}. Настроение: {m}."


def attitude(score):
    if score <= -30:
        return "терпеть его не можешь: он тебе хамил. Язви жёстко, припоминай обиды, одолжений не делай без ворчания"
    if score <= -8:
        return "недолюбливаешь: были стычки. Подкалывай чаще и злее обычного"
    if score < 8:
        return "ровно: обычный свой человек"
    if score < 30:
        return "он тебе нравится: нормальный мужик, подкалываешь по-доброму"
    return "твой любимчик: с ним теплее всех, заступаешься за него, но подколоть всё равно можешь"


def label(score):
    return ("😡 терпеть не может" if score <= -30 else "😒 недолюбливает" if score <= -8 else "😐 ровно"
            if score < 8 else "🙂 нравишься" if score < 30 else "😎 любимчик")


class Persona(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        # таблица persona — в core/db.py (досье своё на каждом сервере)
        self.greeted = {}       # (guild_id, user_id) -> monotonic
        self.last_greet = {}    # guild_id -> monotonic: паузы у каждой семьи свои
        self.alone = {}         # user_id -> (channel_id, с какого момента один)
        self.visited = {}       # user_id -> monotonic
        self.last_visit = {}    # guild_id -> monotonic
        self.no_go = {}         # guild_id -> когда в последний раз не вышло зайти
        self.why = {}           # user_id -> почему не зашли (пишем в журнал один раз на причину)
        self.lonely.start()

    def cog_unload(self):
        self.lonely.cancel()

    # ---------- досье ----------
    def get(self, gid, uid):
        r = self.bot.db.one("SELECT score, notes FROM persona WHERE guild_id=? AND user_id=?", gid, uid)
        if not r:
            return 0, []
        try:
            notes = [n for n in json.loads(r["notes"] or "[]") if isinstance(n, dict) and n.get("s")]
        except ValueError:
            notes = []
        return int(r["score"] or 0), notes

    def save(self, gid, uid, score, notes):
        self.bot.db.q("INSERT INTO persona(guild_id, user_id, score, notes, updated) VALUES(?,?,?,?,?) "
                      "ON CONFLICT(guild_id, user_id) DO UPDATE "
                      "SET score=excluded.score, notes=excluded.notes, updated=excluded.updated",
                      gid, uid, max(-100, min(100, int(score))), json.dumps(notes[-MAX_NOTES:], ensure_ascii=False),
                      now().isoformat())

    def forget(self, gid, uid):
        self.bot.db.q("DELETE FROM persona WHERE guild_id=? AND user_id=?", gid, uid)

    def apply(self, gid, uid, mood, remember):
        """Что ИИ вынес из разговора: как человек с ним обошёлся и что о нём стоит запомнить."""
        try:
            mood = max(-3, min(3, int(mood or 0)))
        except (TypeError, ValueError):
            mood = 0
        note = " ".join(str(remember or "").split())[:120]
        if not mood and not note:
            return
        if not self.bot.feature(gid, "persona:memory"):
            return  # семья выключила память Швейцара
        score, notes = self.get(gid, uid)
        if note and note.lower() not in {n["s"].lower() for n in notes}:
            notes.append({"d": msk().strftime("%d.%m"), "s": note})
        self.save(gid, uid, score + mood * 2, notes)

    def card(self, member):
        """Кусок подсказки для ИИ: время, настроение и досье на автора."""
        g = member.guild
        lines = [mood_now()]
        if self.bot.feature(g, "persona:memory"):
            score, notes = self.get(g.id, member.id)
            lines.append(f"Досье на автора ({member.display_name}): отношение {score:+d} из 100 — {attitude(score)}.")
            if notes:
                lines.append("Твои заметки о нём (дата — что было): "
                             + "; ".join(f"{n.get('d', '')} — {n['s']}" for n in notes))
            else:
                lines.append("Заметок о нём пока нет.")
        else:
            lines.append("Память о людях выключена руководством семьи: досье не ведёшь, обид не помнишь.")
        if not self.bot.feature(g, "persona:tease"):
            lines.append("ВАЖНО: подколы выключены руководством семьи. Ты вежливый и спокойный швейцар: без мата, "
                         "без язвительности и подколов, по-доброму помогаешь.")
        return "\n".join(lines)

    # ---------- реплики голосом ----------
    async def line(self, task, member, fallback):
        """Одна личная реплика для озвучки. ИИ не ответил — говорим заготовку."""
        ai = self.bot.ai_for(member.guild)
        if not ai.on:
            return fallback
        try:
            own = character.voice(self.bot.db, member.guild.id)  # свой характер семьи (сайт → «Характер»)
            system = VOICE_CUSTOM + own if own else VOICE_SYSTEM
            text = await asyncio.wait_for(ai.ask(self.bot.brand(member.guild, system),
                                                          f"{self.card(member)}\n\n{task}", max_tokens=90),
                                          timeout=8)
        except Exception:
            return fallback
        text = " ".join(str(text or "").replace("*", "").replace('"', "").replace("«", "").replace("»", "").split())
        return text[:220] if 3 < len(text) else fallback

    async def greet(self, guild, member):
        """Человек зашёл в войс, где сидит Швейцар: иногда встречаем личной фразой."""
        t = time.monotonic()
        if member.bot or not self.bot.has(member, config.FAMILY_PLUS) or not self.bot.feature(guild, "persona:greet"):
            return
        every = safe_num(self.bot, guild, "greet_hours") * 3600
        if t - self.last_greet.get(guild.id, -1e9) < GREET_GAP or t - self.greeted.get((guild.id, member.id), -1e9) < every:
            return
        if random.random() > GREET_CHANCE:
            return
        jv, music = self.bot.get_cog("Jarvis"), self.bot.get_cog("Music")
        if not jv or guild.id not in jv.listeners or (music and music.busy(guild) is True):  # играет музыка — не болтаем
            return
        self.last_greet[guild.id], self.greeted[(guild.id, member.id)] = t, t
        text = await self.line(f"В твой голосовой канал только что зашёл {member.display_name}. Встреть его вслух одной "
                               "фразой: по имени, в своём стиле, можно припомнить что-то из заметок или спросить, как дела.",
                               member, f"О, {member.display_name} пожаловал. Ну заходи, раз пришёл.")
        if jv.listeners.get(guild.id) and member.voice and member.voice.channel:
            await jv.say(guild, text)

    # ---------- проведать одинокого ----------
    @tasks.loop(minutes=2)
    @guarded
    async def lonely(self):
        t = time.monotonic()
        h = msk().hour
        seen = set()
        for g in self.bot.home_guilds:
            awake = in_hours(h, safe_num(self.bot, g, "visit_from"), safe_num(self.bot, g, "visit_to"))
            jv, music = self.bot.get_cog("Jarvis"), self.bot.get_cog("Music")
            if not jv or not music or not self.bot.feature(g, "persona:visit"):
                continue
            afk = self.bot.ch(g, "afk")
            for ch in g.voice_channels:
                if afk and ch.id == afk.id:
                    continue
                people = [m for m in ch.members if not m.bot]
                if len(people) != 1:
                    continue
                m = people[0]
                seen.add(m.id)
                if self.alone.get(m.id, (0, 0))[0] != ch.id:
                    self.alone[m.id] = (ch.id, t)
                    continue
                if t - self.alone[m.id][1] < safe_num(self.bot, g, "alone_min") * 60:
                    continue
                li = jv.listeners.get(g.id)
                if li and li.channel_id == ch.id:  # я уже сижу у него — не отмечаю как «занят в другом войсе»
                    continue
                reason = ("не время визитов (/настройки → Числа)" if not awake else
                          "я занят в другом войсе" if g.id in jv.listeners else
                          "играю музыку" if music.vc(g) and music.player(g).current else
                          "у него выключен звук (наушники)" if m.voice.self_deaf or m.voice.deaf else
                          "он не в семье и не друг семьи" if not self.bot.has(m, config.FAMILY_PLUS) else
                          "сам попросил не заходить" if self.novisit(g, m.id) else
                          "к нему уже заходил меньше 6 часов назад" if t - self.visited.get(m.id, -1e9) < VISIT_EVERY else
                          "недавно заходил к другому (пауза 45 минут)" if t - self.last_visit.get(g.id, -1e9) < VISIT_GAP else
                          self.cant_enter(g, ch, jv, music) or
                          ("в прошлый раз зайти не вышло — пауза час" if t - self.no_go.get(g.id, -1e9) < VISIT_FAIL else None))
                if reason:
                    if self.why.get(m.id) != reason:  # в журнал — один раз на причину, чтобы было видно, почему не зашёл
                        self.why[m.id] = reason
                        log.warning("Проведать: %s один в «%s» %d мин, не захожу — %s", m.display_name, ch.name,
                                    (t - self.alone[m.id][1]) // 60, reason)
                    continue
                self.why.pop(m.id, None)
                self.last_visit[g.id], self.visited[m.id] = t, t
                log.warning("Проведать: захожу к %s в «%s»", m.display_name, ch.name)
                self.bot.spawn(self.visit(g, m, ch))
        for uid in [u for u in self.alone if u not in seen]:
            self.alone.pop(uid, None)
            self.why.pop(uid, None)

    @lonely.before_loop
    async def _before(self):
        await self.bot.wait_until_ready()

    @staticmethod
    def cant_enter(g, ch, jv, music):
        """Есть ли чем говорить и слышать — ДО запроса к ИИ: без этого реплика не прозвучит, а лимит потратится."""
        if not getattr(sys.modules.get(type(jv).__module__), "READY", True):
            return "на хостинге нет модулей для приёма звука"
        if not music.dn or not music.dn.is_ready():
            return "голосовой модуль не готов"
        if not jv.whisper_key(g):
            return "нет ключа Groq — человека не услышу (/ии ключ)"
        if g.id in jv.asking:
            return "пошёл спрашивать человека в войсе"
        p = ch.permissions_for(g.me)
        return None if p.connect and p.speak else "нет права зайти или говорить в этом канале"

    async def visit(self, guild, member, channel):
        try:
            await self._visit(guild, member, channel)
        except Exception:
            log.exception("Проведать: сбой")

    async def _visit(self, guild, member, channel):
        jv, asst = self.bot.get_cog("Jarvis"), self.bot.get_cog("Assistant")
        mins = int((time.monotonic() - self.alone.get(member.id, (0, time.monotonic()))[1]) // 60)
        text = await self.line(f"{member.display_name} уже {mins} минут сидит один в голосовом канале «{channel.name}». Ты "
                               "зашёл его проведать. Скажи вслух: поздоровайся по имени, спроси, как дела или чем "
                               "занят, и предложи позвать кого-нибудь, чтобы ему не было скучно.",
                               member, f"{member.display_name}, ты чего один сидишь? Как дела, чем занят? Хочешь, позову "
                                       "кого-нибудь?")
        if not (member.voice and member.voice.channel and member.voice.channel.id == channel.id):
            return
        hint = f"persona:visit_hint:{member.id}"
        first = not self.bot.db.gget(guild, hint)
        if first:  # в первый раз — подсказка, как от этого отказаться
            text = f"{text} Если не хочешь, чтобы я заходил, — так и скажи: «не заходи»."
        res = await jv.start(guild, member, hello=text)
        li = jv.listeners.get(guild.id)
        if str(res).startswith("❌") or not li:
            log.warning("Проведать: к %s зайти не вышло — %s", member.display_name, res)
            self.visited.pop(member.id, None)   # не засчитываем неудачную попытку
            self.last_visit.pop(guild.id, None)
            self.no_go[guild.id] = time.monotonic()
            return
        if first:  # подсказку человек услышал — больше не повторяем
            self.bot.db.gset(guild, hint, 1)
        li.chatty_until = time.monotonic() + VISIT_WAIT   # отвечать можно без «Швейцар»
        li.idle_stop = VISIT_IDLE
        if asst:  # чтобы ИИ помнил, что сам спросил и предложил позвать
            ctx = types.SimpleNamespace(channel=channel, author=member)
            asst.remember(ctx, "(ты сам зашёл к нему в войс проведать: он долго сидел один)", text, ask=True)
        mark = li.last_cmd
        await asyncio.sleep(VISIT_WAIT)
        if jv.listeners.get(guild.id) is li and li.last_cmd == mark:  # не ответил — не навязываемся
            await jv.say(guild, random.choice(["Молчишь? Ладно, не мешаю. Зови, если что.",
                                               "Ну и сиди молча. Я пошёл, свистни, если понадоблюсь.",
                                               "Понял, не до меня. Ушёл."]))
            await jv.stop(guild, "")

    # ---------- пересказ «что пропустил» голосом при входе в войс ----------
    def catchup_on(self, guild, uid):
        return bool(self.bot.db.gget(guild, f"persona:catchup:{uid}"))

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        """Кто включил /помощник пересказ: зашёл в войс после долгого отсутствия — Швейцар коротко рассказывает
        голосом, что было. Метка «был в войсе» — в базе (переживёт перезапуск)."""
        if member.bot or before.channel == after.channel:
            return
        g = member.guild
        if not self.catchup_on(g, member.id):
            return
        key = f"persona:catchup_seen:{member.id}"
        now_ts = int(time.time())
        last = int(self.bot.db.gget(g, key) or 0)
        self.bot.db.gset(g, key, now_ts)
        if before.channel is not None or after.channel is None or not last:
            return
        if now_ts - last < CATCHUP_HOURS * 3600 or not self.bot.feature(g, "persona:catchup"):
            return
        self.bot.spawn(self.catchup(member, min(72, (now_ts - last) // 3600)))

    async def catchup(self, member, hours):
        await asyncio.sleep(6)  # дать человеку зайти и осмотреться
        g = member.guild
        ch = member.voice.channel if member.voice else None
        auto, music, jv = self.bot.get_cog("Automation"), self.bot.get_cog("Music"), self.bot.get_cog("Jarvis")
        if not ch or not auto:
            return
        li = jv.listeners.get(g.id) if jv else None
        here = getattr(li, "channel_id", None) if li else None
        if li and here and here != ch.id:
            return  # Швейцар слушает другой войс — не дёргаем его оттуда
        try:
            text = await auto.missed(member, hours, voice=True)
        except Exception:  # noqa: BLE001
            log.exception("Пересказ для %s", member)
            return
        if not text or not (member.voice and member.voice.channel and member.voice.channel.id == ch.id):
            return
        text = f"{member.display_name}, пока тебя не было: {text}"
        if li and here:
            await jv.say(g, text)
        elif music and not music.sounding(g):  # играет музыка — не перебиваем
            await music.announce(g, [ch.id], text=text)

    def novisit(self, guild, uid):
        return bool(self.bot.db.gget(guild, f"persona:novisit:{uid}"))

    def set_novisit(self, guild, uid, on):
        if on:
            self.bot.db.gset(guild, f"persona:novisit:{uid}", 1)
        else:
            self.bot.db.gdel(guild, f"persona:novisit:{uid}")

    # ---------- команды ----------
    @app_commands.command(name="пересказ", description="Рассказывать голосом, что ты пропустил, когда заходишь в войс")
    @app_commands.rename(mode="режим")
    @app_commands.choices(mode=[app_commands.Choice(name="Рассказывать", value="on"),
                                app_commands.Choice(name="Не надо", value="off")])
    @app_commands.guild_only()
    async def catchup_cmd(self, inter: discord.Interaction, mode: app_commands.Choice[str]):
        on = mode.value == "on"
        if on:
            self.bot.db.gset(inter.guild, f"persona:catchup:{inter.user.id}", 1)
            self.bot.db.gset(inter.guild, f"persona:catchup_seen:{inter.user.id}", int(time.time()))
        else:
            self.bot.db.gdel(inter.guild, f"persona:catchup:{inter.user.id}")
        await inter.response.send_message(
            f"🕰 Договорились: зайдёшь в войс после {CATCHUP_HOURS}+ ч отсутствия — расскажу коротко, что было."
            if on else "🕰 Ладно, молчу. Захочешь узнать — спроси «Швейцар, что я пропустил».", ephemeral=True)

    @app_commands.command(name="визиты", description="Заходить ли Швейцару к тебе в войс, когда ты сидишь один")
    @app_commands.rename(mode="режим")
    @app_commands.choices(mode=[app_commands.Choice(name="Не заходить ко мне", value="off"),
                                app_commands.Choice(name="Можно заходить", value="on")])
    @app_commands.guild_only()
    async def visits_cmd(self, inter: discord.Interaction, mode: app_commands.Choice[str]):
        off = mode.value == "off"
        self.set_novisit(inter.guild, inter.user.id, off)
        await inter.response.send_message(
            "🚪 Понял, сам к тебе больше не зайду. Позовёшь — приду." if off else
            "🚪 Ладно, буду иногда заглядывать, если засидишься один.", ephemeral=True)

    @app_commands.default_permissions(manage_messages=True)  # участникам — кнопкой (панель) или речью
    @app_commands.command(name="досье", description="Что Швейцар о тебе помнит и как к тебе относится")
    async def dossier_cmd(self, inter: discord.Interaction):
        score, notes = self.get(inter.guild.id, inter.user.id)
        e = self.bot.embed("🎩 Досье швейцара", f"**Отношение:** {label(score)} ({score:+d} из 100)", config.COLOR, inter.guild)
        e.add_field(name="Что он о тебе запомнил",
                    value=("\n".join(f"`{n.get('d', '—')}` {n['s']}" for n in notes) or "Пока ничего.")[:1024], inline=False)
        e.set_footer(text="Стереть всё: /помощник забудь_меня · Отношение портится от хамства и растёт от нормального общения")
        await inter.response.send_message(embed=e, ephemeral=True)

    @app_commands.default_permissions(manage_messages=True)  # участникам — кнопкой (панель) или речью
    @app_commands.command(name="забудь_меня", description="Стереть всё, что Швейцар о тебе помнит")
    async def forget_cmd(self, inter: discord.Interaction):
        self.forget(inter.guild.id, inter.user.id)
        await inter.response.send_message("🧹 Стёр. Кто ты вообще такой? Начинаем с чистого листа.", ephemeral=True)

    @app_commands.default_permissions(manage_messages=True)  # участникам — кнопкой (панель) или речью
    @app_commands.command(name="любимчики", description="Кого Швейцар любит, а кого терпеть не может")
    async def favorites_cmd(self, inter: discord.Interaction):
        rows = self.bot.db.all("SELECT user_id, score FROM persona WHERE guild_id=? AND score<>0 ORDER BY score DESC",
                               inter.guild.id)
        rows = [r for r in rows if inter.guild.get_member(r["user_id"])]
        if not rows:
            return await inter.response.send_message("Пока все для меня на одно лицо. Поболтайте со мной.", ephemeral=True)
        top = [r for r in rows if r["score"] > 0][:5]
        low = [r for r in reversed(rows) if r["score"] < 0][:5]
        e = self.bot.embed("🎩 Любимчики и нелюбимчики швейцара", None, config.COLOR, inter.guild)
        if top:
            e.add_field(name="😎 Любит", value="\n".join(f"<@{r['user_id']}> · {r['score']:+d}" for r in top), inline=True)
        if low:
            e.add_field(name="😡 Точит зуб", value="\n".join(f"<@{r['user_id']}> · {r['score']:+d}" for r in low), inline=True)
        await inter.response.send_message(embed=e, allowed_mentions=discord.AllowedMentions.none())


async def setup(bot):
    await bot.add_cog(Persona(bot))
