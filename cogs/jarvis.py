# -*- coding: utf-8 -*-
"""Голосовой Швейцар (/швейцар): бот заходит в войс и слушает голосовые команды.
Слышит всю семью и друзей, но по очереди: первым — тот, кто позвал, потом руководство, потом остальные
(у остальных — только последняя фраза и не больше общего остатка минуты − OWNER_RESERVE распознаваний в минуту).
Говоришь «Швейцар, перенеси всех в балкон» → речь распознаёт бесплатный Whisper (Groq) → помощник выполняет →
бот отвечает голосом и пишет в чат войса.

Как это устроено технически (Discord официально не даёт ботам слушать):
• читаем UDP-пакеты голосового соединения disnake;
• снимаем транспортное шифрование (aead_xchacha20_poly1305_rtpsize, ключ из SESSION_DESCRIPTION);
• снимаем сквозное шифрование DAVE ключами из MLS-сессии disnake (dave.Decryptor на каждого собеседника);
• декодируем Opus → PCM, режем на фразы по паузам, отправляем в Whisper.
Чужих (не семья и не друзья семьи) даже не декодируем."""
import array
import asyncio
import ctypes
import io
import logging
import random
import re
import select
import struct
import threading
import time
import types
import wave

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks

from core import addressing, config, livepanel, localears, musicwords
from core import minutes as mins
from core.addressing import _dist, is_name
from core.botcore import guarded, now

log = logging.getLogger("family-bot.jarvis")
# libdave пишет ERROR на каждый звуковой кадр, пока ключ собеседника не готов, — сотни строк в секунду.
logging.getLogger("dave").setLevel(logging.CRITICAL)

try:
    import dave
    import disnake
    import nacl.secret
    from disnake.opus import Decoder
    READY = True
except Exception:  # pragma: no cover
    READY = False

WAKE = re.compile(r"^\W*(швейц(?!ари[яиюейх]|арск)\w*|швец\w*|швайц\w*|швейцер\w*)\W*", re.I)
# обращение не в начале фразы: человек говорил без паузы или позвал в конце («включи музыку, швейцар»)
WAKE_ANY = re.compile(r"(?<![а-яёa-z])(швейц(?!ари[яиюейх]|арск)\w*|швец\w*|швайц\w*)\W*", re.I)
# ответ на «Точно делаем?»: отказ ищем первым и в любом месте фразы, согласие — только короткая фраза из этих слов целиком
YES = re.compile(r"да|ага|угу|подтвер(?:жда\w*|ди\w*)|выполн(?:яй|яем|и|ить)|давай(?:те)?|делай|делаем|сделай|ок|окей|хорошо|"
                 r"согласен|согласна|разрешаю", re.I)
FILLER = {"ну", "точно", "конечно", "уже", "можно", "это", "пожалуйста"}  # рядом с согласием смысла не меняют
NO = re.compile(r"\b(?:нет|неа|отмен\w*|отбой|стоп|передума\w*|(?:не|ни)\s+(?:надо|нужно|стоит|выполн\w*|дела\w*|"
                r"подтвер\w*|буд\w*|хочу|сейчас|соглас\w*|разреша\w*|вздума\w*|смей))\b", re.I)
AGAIN = "Не понял, делаем или нет? Скажи коротко: «Швейцар, да» или «Швейцар, нет»."
# «не заходи ко мне» — человек не хочет визитов «проведать одинокого» (persona), запоминаем навсегда
NOVISIT = re.compile(r"\bне\s+(?:надо\s+)?(?:заход\w*|приход\w*|беспоко\w*|навеща\w*)|\bбольше\s+не\s+(?:заход|приход)\w*", re.I)
_WORDS = re.compile(r"[a-zа-яё]+", re.I)
# частые «галлюцинации» распознавателя на тишине/шуме (субтитры из обучающих данных) — это не речь
JUNK = re.compile(r"субтитр|продолжение следует|спасибо за просмотр|подписывайтесь|dimatorzok|редактор|"
                  r"корректор|amara\.org", re.I)
# «выйди», «всё, ты свободен», «уходи из войса» — только фраза целиком: «свободен ли гараж?» — это вопрос, а не команда
STOP = re.compile(r"(?:(?:ну|а|все|так|да|стоп|эй|слушай|слышь|короче|блин|ладно|хватит|пожалуйста|ты|можешь|давай|спасибо)\s+)*"
                  r"(?:(?:выйди|выходи|уходи|уйди|свали|вали|проваливай|отключись|отключайся|выключись|иди\s+отсюда|(?:можешь\s+)?(?:уходить|идти))"
                  r"(?:\s+пожалуйста)?"
                  r"(?:\s+(?:отсюда|вон|[ис][зс]?\s+(?:войса|канала|чата|собрания|голосового(?:\s+(?:канала|чата))?)))?|(?:будь\s+)?свободен|"
                  r"оставь(?:те)?\s+нас(?:\s+(?:одних|наедине))?|(?:хватит|перестань)\s+(?:нас\s+|меня\s+)?слушать)"
                  r"(?:\s+(?:пожалуйста|уже|давай|да|быстро|быстрее|наконец|блин|все|на\s+сегодня|спасибо|я\s+сказал[аи]?))*", re.I)
# «стоп», «хватит» — замолчать. Понимаем и без имени, но только пока бот говорит. Слова послабее («понял», «всё», «подожди») — только от того,
# кому отвечаем: остальные говорят их друг другу. Пока бот ещё думает — только явное «не надо»: «всё, понял» приятелю ответ не отменяет
_FILL = r"ну|а|так|да|ой|эй|блин|ладно|слушай|слышь|короче|пожалуйста|спасибо|окей|ок|все|уже|тебе|тебя|его|говорить|болтать|трепаться|рассказывать|давай"
_HARD = r"стоп|хватит|замолчи|замолкни|умолкни|помолчи|молчи|тихо|тише|заткнись|перестань|прекрати|остановись"
_SOFT = r"хорош|достаточно|довольно|погоди|подожди|не\s+надо|понял[аи]?|понятно|ясно|все|отбой|не\s+то|не\s+об\s+этом"
_CANCEL = r"стоп|хватит|не\s+надо|отбой|отмена|отмени|забей|забудь|не\s*важно|передумал[аи]?"


def _only(words):
    return re.compile(rf"(?:(?:{_FILL})\s+)*(?:{words})(?:\s+(?:{words}|{_FILL}))*", re.I)


HUSH = {"all": _only(f"{_HARD}|{_SOFT}"), "hard": _only(_HARD), "cancel": _only(_CANCEL)}
# «стоп, я про другое: какая погода» — замолчать и ответить на остальное
HUSH_START = re.compile(r"\W*(?:(?:ну|а|так|да|ой|эй|блин)\W+)?(?:стоп|хватит|замолчи|помолчи|подожди|погоди|остановись|не\s+то)\b[\s,.!?—-]*", re.I)
LONG = re.compile(r"подробн|полност|целиком|прочитай|зачитай|расскажи|анекдот|истори|сказк|стих", re.I)  # просят говорить долго


def limit_pause(text):
    """Сколько секунд Groq просит подождать («try again in 5.9s», «1m12s»); не сказал — 20."""
    m = re.search(r"try again in\s*(?:(\d+)h)?\s*(?:(\d+)m(?!s))?\s*(?:([\d.]+)s)?", text or "")
    sec = int(m[1] or 0) * 3600 + int(m[2] or 0) * 60 + float(m[3] or 0) if m else 0
    return min(3600, sec) or 20


def hush_cmd(cmd, kind="all"):
    """Просят замолчать (вся фраза — об этом)? kind: all · hard — только явное «стоп» · cancel — «не надо» на то, что ещё выполняется."""
    return bool(HUSH[kind].fullmatch(" ".join(_WORDS.findall(cmd.lower().replace("ё", "е")))))


def aloud(text, limit=320):
    """Ответ → то, что прозвучит: без разметки и ссылок, не длиннее limit, обрываем на конце предложения."""
    text = re.sub(r"https?://\S+|[*_`>#🔀🗣🎵⏭⏹🔊📣📢🚨🔇⚖️🔁🧹⛔❌⚠️✅]", "", str(text or ""))
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    cut = text[:limit]
    end = max(cut.rfind(x) for x in (". ", "! ", "? ", "… "))
    return cut[:end + 1] if end > limit // 4 else cut.rsplit(" ", 1)[0].rstrip(" ,;:—-") + "…"


def leave_cmd(cmd):
    """Просят выйти из войса (вся фраза — об этом)?"""
    return bool(STOP.fullmatch(" ".join(_WORDS.findall(cmd.lower().replace("ё", "е")))))


SILENCE = 0.9          # сек тишины = конец фразы. «Швейцар… включи музыку» режется на две — вторую принимаем без имени (NAMED_SEC)
NAMED_SEC = 10         # позвали одним именем — столько ждём саму просьбу
AFTER_SEC = 8          # договорили — столько ещё понимаем «всё, выйди» без имени
BARGE_SEC, BARGE_VOICED = 0.6, 0.4  # собеседник говорит поверх бота столько (и столько из этого — речь) — замолкаем и слушаем
PAUSE_MAX = 4          # перебил и говорит дольше — уже не договариваем
MIN_SEC, MAX_SEC = 0.6, 15
# протокол: фразы длиннее и паузы терпим дольше — меньше запросов к распознаванию
MEET_SILENCE, MEET_MAX = 1.6, 25
MEET_QUEUE_BYTES = 64 * 1024 * 1024  # очередь на распознавание в протоколе — не больше (память хостинга)
ANSWER_SEC = 60        # сколько команда «закончить запись» ждёт готового отчёта, прежде чем ответить «пришлю»
MEET_GRACE = 90        # собрание опустело (или ушёл весь совет) — ждём столько, потом закрываем и шлём отчёт
RETURN_WAIT, RETURN_MAX = 1.5, 3  # увели с места: через сколько секунд вернуться и сколько раз за одну запись
TAIL_SEC = 180         # собрание кончилось — столько ещё дораспознаём очередь; что не успели, честно пишем в отчёт
IDLE_STOP = 30 * 60    # нет команд 30 минут — уходим
DAILY_LIMIT = int(getattr(config, "WHISPER_DAILY", 0) or 100)  # столько распознаваний в сутки Groq даёт КАЖДОЙ модели; другое число узнаём из его ответов
DAILY_KEEP = 0.5       # эту долю суток болтовня вокруг не тратит: она для того, кто позвал, голосовых сообщений и собраний
PHRASE_SEC = 8         # столько разговора в среднем уходит на одно распознавание — для «хватит примерно на … минут»
KICK_SEC = 8              # пропали из войса: столько ждём переподключения, потом считаем, что выкинули
MEET_LOW = 120         # распознавания хватит меньше чем на столько минут — предупреждаем до записи, что протокол может быть неполным
PAUSE_SEC = 3 * 3600     # перезапустились: просьбу не писать собрание помним столько (дольше собрания не идут)
RESUME_SEC = 10 * 60   # запись собрания оборвалась — столько пробуем её продолжить (раз в минуту), потом закрываем с отчётом
WHISPER_RPM = int(getattr(config, "WHISPER_RPM", 0) or 10)  # столько в минуту Groq даёт КАЖДОЙ модели; другое число узнаём из его отказа
CMD_WAIT = 6           # лимит минуты вышел: просьбу того, кто позвал, ждём столько секунд, а не теряем
OWNER_RESERVE = 5      # из минутного лимита столько распознаваний держим для того, кто позвал (остальные их не тратят)
STALE_SEC = 20         # фраза остальных, пролежавшая в очереди дольше, уже неактуальна
# полная модель заметно точнее turbo на русском (лимиты Groq у них одинаковые, тоже бесплатно); turbo — запасная
WHISPER_MODELS = ("whisper-large-v3", "whisper-large-v3-turbo")
BYTES_PER_SEC = 48000 * 2 * 2  # 48 кГц, стерео, 16 бит


# фразы без ИИ — разные, чтобы не звучал как автоответчик
HELLO = ["Швейцар на месте. Чё надо?", "Я тут. Излагай.", "На связи. Только не орите все сразу.",
         "Зашёл. Кому чего?", "Ну, я пришёл. Удивляйте.", "Здорово, бродяги. Слушаю.", "Явился. Чего изволите?"]
MUSIC_SIGN = "🎙 Слушаю команды: «Швейцар, пауза»"  # надпись под названием войса, пока слушаем вместе с музыкой
MUSIC_TOLD = 1800  # надпись не поставить — предупреждаем голосом, но в том же войсе не чаще
EARS_WAIT = 100    # через столько секунд после запуска ставим слух на месте: сначала пусть бот встанет на ноги
LONG_SEC, HEAD_SEC = 5, 3.5  # фраза длиннее — имя ищем только в её начале: бережём процессор
WHAT = ["Ну?", "Чё?", "Говори уже.", "Слушаю, не томи.", "Я весь внимание.", "Да-да?", "Ну давай, удиви."]
THINK = ["Ща.", "Секунду, думаю.", "Погоди, соображаю.", "Так, ща гляну.", "Момент.", "Ща-ща, не гони.", "Думаю, не мешай."]
DONE = ["Сделано.", "Готово, шеф.", "Есть.", "Всё чётко.", "Как просил."]
FAILED = re.compile(r"[\s\u200b*]*(?:❌|⛔|⚠️?|🚫)\s*")  # так начинаются отказы
NOPE = ["Ладно, отбой.", "Как скажешь, отменил.", "Проехали.", "Ну и не надо."]

VOICE_LEVEL = 350      # средняя громкость 20-мс кусочка, с которой считаем его речью (из 32768)
MIN_VOICED = 0.35      # сек речи во фразе; меньше — это щелчок, вздох или шум, в распознавание не отправляем


try:  # детектор речи — необязательный (pip webrtcvad-wheels); нет — считаем по громкости, как раньше
    import webrtcvad as _webrtcvad
    _VAD = _webrtcvad.Vad(2)
except Exception:  # noqa: BLE001
    _VAD = None


def verdict(text):
    """Ответ на «Точно делаем?»: "yes" · "no" · "" — непонятно (значит, не выполняем, а переспрашиваем)."""
    if NO.search(text):
        return "no"
    words = _WORDS.findall(text.lower())
    if 0 < len(words) <= 4 and any(YES.fullmatch(w) for w in words) \
            and all(YES.fullmatch(w) or w in FILLER for w in words):
        return "yes"
    return ""


def _voice_name(word):
    """Голосом имя искажается сильнее, чем в чате: «Швицар», «Шварцар» — на «шв», до 2 правок от «швейцар»."""
    w = word.lower().replace("ё", "е")
    if len(w) < 5 or not w.startswith("шв") or re.match(r"швейцари|швейцарск", w):
        return False
    return any(_dist(x, "швейцар") <= 2 for x in {w, w.rstrip("ьуаеоы")})


def _vad_speech(frame):
    try:
        return _VAD.is_speech(frame, 16000)
    except Exception:  # noqa: BLE001 — кривой кадр: не мешаем, считаем речью
        return True


def pcm_to_wav16k(pcm):
    """48 кГц стерео → 16 кГц моно (с простым сглаживанием) → (WAV, сколько секунд в нём похоже на речь)."""
    voiced, raw = 0, localears.mono16k(pcm)
    out = array.array("h", raw)
    for i in range(0, len(out) - 320, 320):
        if sum(map(abs, out[i:i + 320])) // 320 > VOICE_LEVEL:
            # громко — а речь ли это? webrtcvad (если стоит) отсекает кашель, музыку, стук клавиатуры
            if _VAD is None or _vad_speech(raw[i * 2:(i + 320) * 2]):
                voiced += 1
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(raw)
    return buf.getvalue(), voiced * 0.02


_BOX = {}
MAX_SAMPLES = 5760  # 120 мс при 48 кГц — максимум одного Opus-пакета
_PCM = (ctypes.c_int16 * (MAX_SAMPLES * 2))()


def safe_decode(dec, frame):
    """Свой декодер вместо disnake.Decoder.decode: тот выделяет буфер по числу каналов ПАКЕТА (моно → в 2 раза
    меньше), а пишет всегда стерео → переполнение памяти и падение процесса. Здесь буфер всегда максимальный."""
    if not frame or len(frame) > 1275 * 3:
        return b""
    pcm = _PCM  # один буфер на всех: разбор идёт в одном потоке, а результат сразу копируем
    try:
        n = disnake.opus._lib.opus_decode(dec._state, frame, len(frame),
                                          ctypes.cast(pcm, disnake.opus.c_int16_ptr), MAX_SAMPLES, 0)
    except Exception:
        return b""
    if n <= 0 or n > MAX_SAMPLES:
        return b""
    return ctypes.string_at(pcm, n * 4)


def parse_rtp(data, secret_key):
    """→ (ssrc, opus_frame_or_dave_frame) или None."""
    if len(data) < 16 or (data[0] >> 6) != 2:
        return None
    pt = data[1] & 0x7F
    if 72 <= pt <= 76 or pt != 0x78:  # RTCP и всё, что не Opus
        return None
    ssrc = struct.unpack_from(">I", data, 8)[0]
    cc = data[0] & 0x0F
    ext = data[0] & 0x10
    hlen = 12 + 4 * cc + (4 if ext else 0)
    if len(data) < hlen + 4 + 16:
        return None
    nonce = data[-4:] + b"\x00" * 20
    try:
        key = bytes(secret_key)
        box = _BOX.get(key)
        if box is None:
            _BOX.clear()
            box = _BOX[key] = nacl.secret.Aead(key)
        pt_bytes = box.decrypt(bytes(data[hlen:-4]), aad=bytes(data[:hlen]), nonce=nonce)
    except Exception:
        return None
    if data[0] & 0x20 and pt_bytes:  # RTP padding: последний байт — длина выравнивания
        pad = pt_bytes[-1]
        pt_bytes = pt_bytes[:-pad] if 0 < pad <= len(pt_bytes) else pt_bytes
    if ext:
        ext_words = struct.unpack_from(">H", data, 12 + 4 * cc + 2)[0]
        pt_bytes = pt_bytes[ext_words * 4:]
    return ssrc, pt_bytes


def udp_reader(sock, cb, stop):
    """Поток: читает UDP-сокет голосового соединения disnake и отдаёт пакеты в cb. Выходит, когда слушатель
    отписался (stop) или сокет закрыли (переподключение/выход из войса)."""
    while not stop.is_set():
        try:
            ready, _, _ = select.select([sock], [], [], 0.5)
            if not ready:
                continue
            data = sock.recv(4096)
        except BlockingIOError:
            continue
        except (OSError, ValueError):
            return  # сокет закрыт — у нового соединения будет свой поток
        if data and not stop.is_set():
            cb(data)


class Talk:
    """Что бот говорит вслух: кому отвечает, когда договорил, на паузе ли (перебили)."""

    def __init__(self, to=None):
        self.to = to
        self.end = self.paused = None
        self.cut = False    # сказали «стоп», пока ответ ждал очереди: не говорим
        self.tried = False  # уже замолкали: второй раз за один ответ чужая болтовня нас не собьёт


def for_voice(guild, text):
    """Ответ о музыке → то, что можно прочитать вслух: без значков, канал — по названию."""
    text = re.sub(r"<#(\d+)>", lambda m: str(getattr(guild.get_channel(int(m[1])), "name", None) or "другом канале"), str(text or ""))
    return aloud(re.sub(r"[^\w\s.,!?:;«»()%+/—-]", "", text))


class Listener:
    signed = None  # войс, под названием которого стоит надпись «слушаю команды»
    auto = False   # включился сам вместе с музыкой (распознаём на месте) — с ней и выключится
    now = None     # фраза, которую распознаём прямо сейчас и ещё не записали: (приоритет, monotonic, кто, pcm, начало)
    radio = False  # Radio — только отдаёт звук на пульт сайта: не распознаёт, не копит, команд не выполняет

    def __init__(self, cog, guild, channel_id, owner, temp=False):
        self.cog, self.bot = cog, cog.bot
        self.tap = None  # cb(user_id, pcm 48 кГц стерео) — пульт сайта слушает войс (core/webears)
        if not self.radio and hasattr(cog, "radio_off"):
            cog.radio_off(guild.id)  # сокет один: два читателя делили бы пакеты пополам
        self.temp = temp     # временный слушатель «спросил — жду ответ»: команд не выполняет, ловит одну фразу
        self.capture = None  # (user_id, Future) — ждём ответ этого человека (ask_voice)
        self.guild, self.channel_id, self.owner = guild, channel_id, owner
        self.users = {}      # ssrc -> user_id
        self.dec = {}        # user_id -> dave.Decryptor
        self.ratchet_at = {}
        self.fail_until = {}
        self.ssrc_dec = {}   # ssrc -> [user_id, dave.Decryptor, fails]
        self.try_after = {}  # ssrc -> monotonic: когда снова пробовать опознать
        self.tries = {}      # ssrc -> сколько раз пробовали
        self.opus = {}       # user_id -> opus Decoder
        self.buf = {}        # user_id -> bytearray
        self.last = {}       # user_id -> monotonic
        self.began = {}      # user_id -> time.time(): когда начал говорить то, что сейчас в buf
        # Очередь фраз на распознавание: по одной за раз. Первым — тот, кто позвал (и чей ответ ждём),
        # потом руководство, потом остальные. У остальных хранится только последняя фраза, протухшие выкидываются.
        self.todo = []       # [(приоритет, monotonic, user_id, pcm, когда начал говорить)]
        self.wake = asyncio.Event()
        self.key = None      # ключ голосового соединения: сменился — значит, бот переподключился
        self.chatty_until = 0        # до этого момента хозяину можно отвечать без «Швейцар» (бот сам зашёл поболтать)
        self.idle_stop = IDLE_STOP   # сколько молчания терпим, прежде чем уйти
        self.perm = {}       # user_id -> (allowed, checked_at)
        self.stats = {"packets": 0, "rtp_ok": 0, "unknown": 0, "decoded": 0, "dave_fail": 0, "phrases": 0,
                      "heard": "", "ops": {}}
        self.last_cmd = time.monotonic()
        self.inter = None       # /швейцар — для скрытых ответов (Discord даёт 15 минут)
        self.inter_at = 0
        self.pending = None     # (plan, ctx, monotonic) — ждём «Швейцар, да/нет»
        self.minutes = None     # протокол собрания: не None — записываем всех, а не только команды (строки — в базе)
        self.rec_at = None      # с какого момента (monotonic) пишем без обрывов
        self.meeting_id = None  # запись в meetings
        self.auto_meeting = False  # сам зашёл на «📋 Собрание» — сам и уйдёт, когда оно кончится
        self.warned = set()     # кто на этом собрании уже знает, что идёт запись
        self.returning, self.returns = False, 0  # возвращаемся на место после объявления или переноса
        self.skipped = 0        # фраз, которые не успели распознать (лимит) — пишем в отчёт честно
        # Звук берём штатным слушателем discord.py (его поток сам читает UDP-сокет войса) — пакеты кладём сюда.
        # Раньше читали сокет сами через loop.sock_recv с таймаутом: после переподключения номер старого сокета
        # доставался другому соединению, и отменённое чтение роняло asyncio (RuntimeError, issue #5).
        self.inbox = asyncio.Queue(maxsize=1000)
        self.sub = None      # (VoiceConnectionState, callback) — на каком соединении висит наш слушатель
        self.talk = None         # Talk — что говорим сейчас или говорили последним
        self.mouth, self.queued = asyncio.Lock(), []  # ответы звучат по одному; queued — и те, что ждут очереди
        self.job = None          # {"uid", "mute"} — над чьей просьбой думаем; mute — ответ уже не нужен
        self.named = (0, 0.0)    # (кто, когда) позвал одним именем: следующая его фраза — просьба
        self.turn = asyncio.Lock()  # просьбы выполняем по одной, но слушаем и пока думаем, и пока говорим
        self.running = True
        self.tasks = [asyncio.create_task(self.reader()), asyncio.create_task(self.flusher()),
                      asyncio.create_task(self.worker())]

    def reset(self, channel_id=None):
        """Бот сменил канал: у соединения новые ключи и номера голосов — всё опознаём заново."""
        if channel_id:
            self.channel_id = channel_id
        if self.minutes is not None:
            self.flush_buf()  # собрание: уже сказанное не выбрасываем, недоговорённое — в очередь
        for d in (self.users, self.dec, self.ratchet_at, self.fail_until, self.ssrc_dec, self.try_after, self.tries,
                  self.opus, self.buf, self.last, self.began):
            d.clear()
        if self.minutes is None:
            self.todo.clear()

    def flush_buf(self):
        """Недоговорённые фразы — в очередь на распознавание."""
        for uid, buf in list(self.buf.items()):
            if len(buf) / BYTES_PER_SEC >= MIN_SEC:
                self.enqueue(uid, bytes(buf), self.began.get(uid))
        for d in (self.buf, self.last, self.began):
            d.clear()

    def cut(self):
        """Протокол закончен → (id собрания, что ещё не распознано, сколько уже потеряли). Дальше сюда не пишем."""
        self.flush_buf()
        tail, self.todo = self.todo, []
        if self.now and not self.running:  # разбор этой фразы только что прервали — вернём её в очередь
            tail.append(self.now)
            self.now = None
        mid, skipped = self.meeting_id, self.skipped
        self.minutes, self.meeting_id, self.auto_meeting, self.skipped = None, None, False, 0
        return mid, sorted(tail, key=lambda x: x[4]), skipped

    def chatting(self, uid):
        """Бот сам зашёл поболтать с хозяином, и они в канале вдвоём — «Швейцар» говорить не нужно."""
        if uid != self.owner or time.monotonic() > self.chatty_until:
            return False
        ch = self.guild.get_channel(self.channel_id)
        return bool(ch and len([m for m in ch.members if not m.bot]) == 1)

    def stop(self):
        self.running = False
        self.unsubscribe()
        for t in list(self.tasks):
            if not self.inside(t):  # остановили голосом: команда ещё выполняется здесь же — доработает и выйдет сама
                t.cancel()

    def inside(self, task=None):
        """Мы сейчас внутри задачи этого слушателя (разбираем фразу)? task — именно в этой."""
        try:
            me = asyncio.current_task()
        except RuntimeError:  # вне цикла (бот выгружается)
            return False
        return me is not None and (me is task if task else me in self.tasks)

    def subscribe(self, vc):
        """Повесить слушатель пакетов на текущее голосовое соединение (после переподключения — на новое).
        discord.py — штатный слушатель (add_socket_listener). disnake (наш голос) такого не умеет: читаем его
        UDP-сокет сами, в отдельном потоке через select — не через loop.sock_recv (из-за него была гонка, issue #5)."""
        conn = getattr(vc, "_connection", None)
        if conn is not None and hasattr(conn, "add_socket_listener"):
            src = conn
        else:
            src = getattr(vc, "socket", None)
            if src is None or not hasattr(src, "recv") or getattr(src, "fileno", lambda: -1)() < 0:
                return False
        if self.sub and self.sub[0] is src:
            return True
        self.unsubscribe()
        loop, q = asyncio.get_running_loop(), self.inbox

        def put(data):
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                pass  # не успеваем разбирать — лишнее выкидываем, а не копим память

        def cb(data):  # вызывается из чужого потока
            try:
                loop.call_soon_threadsafe(put, data)
            except RuntimeError:
                pass  # цикл уже закрыт (бот выключается)

        if src is conn:
            conn.add_socket_listener(cb)
            self.sub = (conn, cb)
        else:
            stop = threading.Event()
            threading.Thread(target=udp_reader, args=(src, cb, stop), daemon=True, name="jarvis-udp").start()
            self.sub = (src, stop)
        return True

    def unsubscribe(self):
        if self.sub:
            src, x = self.sub
            self.sub = None
            try:
                if isinstance(x, threading.Event):
                    x.set()
                else:
                    src.remove_socket_listener(x)
            except Exception:
                pass

    @property
    def music(self):
        return self.bot.get_cog("Music")

    def vc(self):
        m = self.music
        return m.vc(self.guild) if m else None

    def allowed(self, uid):
        if self.capture and uid == self.capture[0]:
            return True  # ждём ответ именно от него — слушаем, даже если он не из семьи
        if self.temp:
            return False  # временный слушатель: остальных не декодируем и лимит распознавания не тратим
        ok, at = self.perm.get(uid, (False, -1e9))
        if time.monotonic() - at > 30:
            m = self.guild.get_member(uid)
            ok = bool(m and not m.bot and self.bot.has(m, config.FAMILY_PLUS))  # слышим всю семью и друзей
            self.perm[uid] = (ok, time.monotonic())
        return ok

    def hook(self, vc):
        ws = getattr(vc, "ws", None)
        if ws is None or ws is disnake.utils.MISSING:
            return
        if getattr(ws, "_jarvis", False):
            ws._jarvis_li = self  # хук уже стоит — просто направляем сигналы текущему слушателю
            return
        orig = ws._hook

        async def h(w, msg, _orig=orig):
            try:
                li = getattr(w, "_jarvis_li", None) or self
                op = msg.get("op")
                li.stats["ops"][op] = li.stats["ops"].get(op, 0) + 1
                if op == 5:  # SPEAKING: кто за каким ssrc (точнее догадки — перезаписываем)
                    d = msg.get("d") or {}
                    uid, ssrc = int(d["user_id"]), int(d["ssrc"])
                    for k in [k for k, v in li.users.items() if v == uid and k != ssrc]:
                        li.users.pop(k, None)
                    li.users[ssrc] = uid
            except Exception:
                pass
            await _orig(w, msg)

        ws._hook = h
        ws._jarvis = True
        ws._jarvis_li = self

    async def reader(self):
        try:
            await self._reader()
        finally:
            self.unsubscribe()

    async def _reader(self):
        lost = None  # с какого момента нет связи с войсом
        while self.running:
            try:
                vc = self.vc()
                if not vc or not vc.is_connected() or not getattr(vc, "secret_key", None):
                    lost = lost or time.monotonic()
                    if self.temp and time.monotonic() - lost > 5:
                        self.resolve(None)  # временный: связи нет — просто сдаёмся, голосового Швейцара не трогаем
                        self.running = False
                        return
                    if time.monotonic() - lost > 20:
                        # «слушаю», а в войсе меня нет (выкинули, оборвалась связь) — честно выключаемся,
                        # чтобы /швейцар потом включил всё с чистого листа
                        log.warning("Голосовой Швейцар: 20 с нет связи с войсом — выключаю прослушивание")
                        self.bot.spawn(self.cog.stop(self.guild, "потерял связь с голосовым каналом", lost=True))
                        return
                    await asyncio.sleep(0.5)
                    continue
                lost = None
                self.hook(vc)
                key = bytes(vc.secret_key)
                if key != self.key:
                    if self.key is not None:
                        self.reset()  # войс переподключился: старые ключи и номера голосов больше не годятся
                    self.key = key
                    while not self.inbox.empty():  # пакеты старого соединения — со старым ключом
                        self.inbox.get_nowait()
                if not self.subscribe(vc):
                    await asyncio.sleep(1)
                    continue
                data = await asyncio.wait_for(self.inbox.get(), 1.0)
            except asyncio.TimeoutError:
                continue
            except asyncio.CancelledError:
                raise
            except (OSError, ValueError, AttributeError):
                await asyncio.sleep(0.3)
                continue
            except Exception:
                log.exception("Голосовой Швейцар: сбой приёма звука")
                await asyncio.sleep(1)
                continue
            self.stats["packets"] += 1
            try:
                self.packet(vc, data)
            except Exception as e:
                log.debug("пакет: %s", e)

    def packet(self, vc, data):
        here = getattr(vc, "channel", None)
        if here is not None and here.id != self.channel_id:
            return  # бот на минуту в другом войсе (объявление, перенос): людей там не слушаем и не записываем
        r = parse_rtp(data, vc.secret_key)
        if not r:
            return
        ssrc, frame = r
        self.stats["rtp_ok"] += 1
        if frame == b"\xf8\xff\xfe" or len(frame) < 3:
            return
        sess = getattr(getattr(vc, "dave", None), "_session", None)
        if sess is not None and sess.has_established_group():
            if frame[-2:] != b"\xfa\xfa":
                return  # при сквозном шифровании незашифрованных кадров быть не должно — не трогаем
            got = self.dave_frame(sess, ssrc, frame)
            if not got:
                return
            uid, frame = got
        else:
            uid = self.users.get(ssrc) or self.guess(ssrc)
            if not uid:
                return
        if not self.allowed(uid):
            return
        dec = self.opus.get(uid) or self.opus.setdefault(uid, Decoder())
        pcm = safe_decode(dec, frame)
        if not pcm:
            return
        self.stats["decoded"] += 1
        if self.tap:
            self.tap(uid, pcm)
        if self.radio:
            return
        # Конец фразы считаем по ГРОМКОСТИ, а не по приходу пакетов: у кого микрофон включён постоянно, пакеты идут
        # и в тишине — раньше такая фраза не заканчивалась и резалась кусками по 15 секунд.
        a = array.array("h")
        a.frombytes(pcm[: len(pcm) // 2 * 2])
        loud = len(a) and sum(map(abs, a[::16])) * 16 // len(a) > VOICE_LEVEL * 0.6
        buf = self.buf.setdefault(uid, bytearray())
        if not loud and not buf:
            return  # тишину перед фразой не копим
        if not buf:
            self.began[uid] = time.time()
        buf.extend(pcm)
        if loud or uid not in self.last:
            self.last[uid] = time.monotonic()

    def dave_frame(self, sess, ssrc, frame):
        """Снять DAVE. Чей голос — узнаём по ключу: подходит ключ человека → это он (подделать нельзя)."""
        t = time.monotonic()
        ent = self.ssrc_dec.get(ssrc)
        if ent:
            uid, d, _ = ent
            out = d.decrypt(dave.MediaType.audio, frame)
            if out is None and t - self.ratchet_at.get(ssrc, 0) > 1:
                r = sess.get_key_ratchet(str(uid))
                if r is not None:
                    d.transition_to_key_ratchet(r)  # ключи сменились (кто-то зашёл/вышел)
                    self.ratchet_at[ssrc] = t
                    out = d.decrypt(dave.MediaType.audio, frame)
            if out is not None:
                ent[2] = 0
                return uid, out
            ent[2] += 1
            self.stats["dave_fail"] += 1
            if ent[2] > 25:  # полсекунды не подходит — опознаём заново сразу, без паузы
                self.ssrc_dec.pop(ssrc, None)
                self.try_after.pop(ssrc, None)
                self.tries.pop(ssrc, None)
            return None
        if t < self.try_after.get(ssrc, 0):
            return None
        n = self.tries[ssrc] = self.tries.get(ssrc, 0) + 1
        self.try_after[ssrc] = t + min(2 + n // 5, 8)  # пробуем снова и снова, просто реже
        self.stats["unknown"] += 1
        hint = self.users.get(ssrc)
        ch = self.guild.get_channel(self.channel_id)
        cands = [hint] if hint else [m.id for m in (ch.members if ch else []) if not m.bot and self.allowed(m.id)]
        for uid in cands:
            r = sess.get_key_ratchet(str(uid))
            if r is None:
                continue
            d = dave.Decryptor()
            d.transition_to_key_ratchet(r)
            out = d.decrypt(dave.MediaType.audio, frame)
            if out is not None:
                self.ssrc_dec[ssrc] = [uid, d, 0]
                self.ratchet_at[ssrc] = t
                self.users[ssrc] = uid
                return uid, out
        return None

    def guess(self, ssrc):
        """Discord не прислал, чей это голос. Первый незнакомый голос после /швейцар — того, кто вызвал команду.
        Если вызвавший уже привязан, а в канале ровно один человек из руководства без голоса — этот голос его."""
        self.stats["unknown"] += 1
        known = set(self.users.values())
        # наугад голос никому не приписываем: теперь слышим всех, и чужая фраза не должна сойти за команду старшего
        ch = self.guild.get_channel(self.channel_id)
        if not ch:
            return None
        cands = [m.id for m in ch.members if not m.bot and m.id not in known and self.allowed(m.id)]
        if len(cands) == 1:
            self.users[ssrc] = cands[0]
            return cands[0]
        return None

    async def private(self, member, **kw):
        """Скрытый ответ под /швейцар (виден только вызвавшему). Через 15 минут Discord этого не даёт — молчим,
        отвечаем только голосом. В чат и в личку ничего не пишем."""
        if not self.inter or member.id != self.owner or time.monotonic() - self.inter_at > 14 * 60:
            return None
        try:
            return await self.inter.followup.send(ephemeral=True, **kw)
        except discord.HTTPException:
            return None

    async def flusher(self):
        while self.running:
            await asyncio.sleep(0.1)
            try:
                self.barge()
                if self.flush_once():
                    return
            except Exception:
                log.exception("Голосовой Швейцар: сбой разбора фраз")

    def flush_once(self):
        if True:
            t = time.monotonic()
            meet = self.minutes is not None
            silence, max_sec = (MEET_SILENCE, MEET_MAX) if meet else (SILENCE, MAX_SEC)
            for uid, buf in list(self.buf.items()):
                dur = len(buf) / BYTES_PER_SEC
                if (buf and t - self.last.get(uid, t) > silence) or dur > max_sec:
                    pcm = bytes(buf)
                    self.buf[uid] = bytearray()
                    self.last.pop(uid, None)
                    began = self.began.pop(uid, None)
                    if dur < MIN_SEC:
                        continue
                    self.enqueue(uid, pcm, began)
            if not self.temp and t - self.last_cmd > self.idle_stop:
                self.bot.spawn(self.cog.stop(self.guild, "30 минут без команд"))
                return True
            return False

    # ---------- разговор: бота можно перебить ----------
    def live(self):
        """Бот сейчас говорит вслух в этом войсе?"""
        m = self.music
        return (self.talk is not None and self.talk.end is None) or (m is not None and m.speaking(self.guild) is True)

    def hush(self, uid=None):
        """Замолчать: оборвать, что говорим, и не начинать то, что ждёт очереди. uid — только ответы этому человеку.
        Предупреждение о записи собрания договариваем."""
        for t in self.queued:
            if uid is None or t.to in (None, uid):
                t.cut, t.paused = True, None
        m = self.music
        if not self.live() or m is None:
            return False
        if self.talk:
            self.talk.paused = None
        return m.hush(self.guild)

    def barge(self):
        """Собеседник заговорил поверх бота — замолкаем на полуслове и слушаем; окажется, что не нам, — договорим (go_on)."""
        t, now = self.talk, time.monotonic()
        if t is None or t.end is not None:
            return
        if t.paused is not None:
            if now - t.paused > PAUSE_MAX:
                self.hush()
            return
        buf = self.buf.get(t.to) if t.to and not t.tried else None
        if not buf or len(buf) < BARGE_SEC * BYTES_PER_SEC or pcm_to_wav16k(bytes(buf[-BYTES_PER_SEC:]))[1] < BARGE_VOICED:
            return
        t.tried = True
        if self.music and self.music.hold_on(self.guild) is True:
            t.paused = now

    def go_on(self):
        """Перебивали не нас (или это был шум) — договариваем."""
        t = self.talk
        if t is None or t.paused is None or t.end is not None:
            return
        if time.monotonic() - t.paused > PAUSE_MAX:
            self.hush()
        else:
            t.paused = None
            self.music.carry_on(self.guild)

    async def say(self, text, uid=None):
        """Сказать вслух; uid — кому отвечаем: он может перебить."""
        talk = Talk(uid)
        self.queued.append(talk)
        try:
            async with self.mouth:
                if talk.cut:
                    return False
                self.talk = talk
                return await self.cog.say(self.guild, text, reply=True)
        finally:
            talk.end = time.monotonic()
            self.queued.remove(talk)

    def begin(self, coro):
        """Отдельная задача слушателя: пока бот думает и говорит, слушаем дальше."""
        t = asyncio.create_task(coro)
        self.tasks.append(t)
        t.add_done_callback(lambda x: x in self.tasks and self.tasks.remove(x))
        return t

    def priority(self, uid):
        """0 — тот, кто позвал (или чей ответ ждём), 1 — у кого права помощника, 2 — остальные."""
        if uid == self.owner or (self.capture and uid == self.capture[0]):
            return 0
        m = self.guild.get_member(uid)
        return 1 if m and self.bot.has(m, self.cog.users_roles) else 2

    def enqueue(self, uid, pcm, began=None):
        """began — когда человек начал говорить (time.time()): в протоколе фразы стоят по нему, в каком бы порядке их
        ни распознали."""
        prio = self.priority(uid)
        if prio and self.minutes is None:  # у остальных важна только последняя фраза (в протоколе — все)
            self.todo = [x for x in self.todo if x[2] != uid]
        began = began or time.time() - len(pcm) / BYTES_PER_SEC
        self.todo.append((prio, time.monotonic(), uid, pcm, began))
        if self.minutes is not None:  # протокол: ничего не выкидываем, пока хватает памяти
            while sum(len(x[3]) for x in self.todo) > MEET_QUEUE_BYTES and len(self.todo) > 1:
                self.todo.sort(key=lambda x: x[1])
                self.todo.pop(0)
                self.skipped += 1
        elif len(self.todo) > 12:  # шумный канал: сверху очереди — самое важное и свежее
            self.todo.sort(key=lambda x: (x[0], -x[1]))
            del self.todo[12:]
        self.wake.set()

    async def worker(self):
        """Распознаём по одной фразе: позвавший — вне очереди, остальные — по порядку."""
        while self.running:
            await self.wake.wait()
            self.wake.clear()
            while self.todo and self.running:
                self.todo.sort(key=lambda x: (x[0], x[1]))
                item = self.todo.pop(0)
                prio, t, uid, pcm, began = item
                if prio and self.minutes is None and time.monotonic() - t > STALE_SEC:
                    continue  # пока разбирали важное, фраза остальных устарела — отвечать на неё поздно
                self.now = item
                text = await self.hear(uid, pcm, low=prio > 0, began=began)
                self.now = None
                if text:
                    self.begin(self.reply(uid, text))

    def resolve(self, text):
        """Отдать пойманный ответ тому, кто ждёт (ask_capture), и перестать ждать."""
        cap, self.capture = self.capture, None
        if cap and not cap[1].done():
            cap[1].set_result(text)

    async def phrase(self, uid, pcm, low=False, began=None):
        """Одна фраза от начала до конца: распознать и ответить."""
        text = await self.hear(uid, pcm, low, began)
        if text:
            await self.reply(uid, text)

    async def hear(self, uid, pcm, low=False, began=None):
        """Распознать фразу, записать в протокол. → текст, с которым ещё надо что-то сделать, или None."""
        try:
            self.stats["phrases"] += 1
            meet, mid = self.minutes is not None, self.meeting_id  # запись могут закончить, пока распознаём
            text = None if meet else await self.local(uid, pcm)
            if text is None:
                text = await self.cog.transcribe(self.guild, pcm, low=low and not meet, wait=meet)
            self.stats["heard"] = (text or "∅")[:80]
            if text is None and meet:  # дневной лимит, сбой — в отчёте будет видно, что есть пропуски
                if self.meeting_id == mid:
                    self.skipped += 1
                else:
                    mins.add_skipped(self.bot.db, mid, 1)
            if not text:
                if self.talk and uid == self.talk.to:
                    self.go_on()
                return None
            if meet and mid:
                try:
                    mins.add_line(self.bot.db, mid, self.guild.id, uid, text, began)
                except Exception:  # noqa: BLE001
                    log.exception("Протокол: не записал фразу")
                self.last_cmd = time.monotonic()  # пока идёт собрание — не уходим «за молчанием»
            self.now = None  # записано: дальше фраза — только команда
            if self.capture and uid == self.capture[0]:
                self.last_cmd = time.monotonic()
                self.resolve(text)  # это ответ на наш вопрос — командой не считаем
                return None
            return None if self.temp else text
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("Голосовой Швейцар: фраза — %s", e)
            return None

    def expects(self, uid):
        """Ждём ли от этого человека слов без имени: отвечаем ему, думаем над его просьбой, задали вопрос или он позвал одним именем."""
        t, talk = time.monotonic(), self.talk
        asst, m = self.bot.get_cog("Assistant"), self.guild.get_member(uid)
        ours = uid == self.owner or (talk is not None and uid == talk.to) or bool(m and self.bot.has(m, self.cog.users_roles))
        near = self.live() or (talk is not None and talk.end is not None and t - talk.end < AFTER_SEC)
        return bool((near and ours) or (self.job and self.job["uid"] == uid) or (self.named[0] == uid and t - self.named[1] < NAMED_SEC)
                    or (asst and asst.awaiting(self.channel_id, uid) is True) or self.chatting(uid))

    async def local(self, uid, pcm):
        """Распознать на месте, не тратя Whisper: → текст простой команды · "" — фраза не нам, дальше не отправляем · None — пусть слушает
        Whisper (не установлено, собрание, ждём ответа, или позвали с чем-то сложнее «паузы»)."""
        ears = self.cog.ears
        words = self.cog.music_words(self.guild)
        if self.auto and not (ears.ready and words) and self.minutes is None and not self.capture:
            # включились сами, рассчитывая на свой слух, а он отказал (или команды выключили): слать в Groq все разговоры никто не просил
            self.bot.loop.call_soon(self.cog.without_music, self.guild)
            return ""
        if not ears.ready or self.temp or self.minutes is not None or self.capture or self.pending or not words:
            return None
        names = [n for n in addressing.own(self.bot, self.guild) if re.fullmatch(r"[а-яё]+", n)]
        long = len(pcm) > LONG_SEC * BYTES_PER_SEC
        head = pcm[: int(HEAD_SEC * BYTES_PER_SEC) // 12 * 12] if long else pcm
        text = await asyncio.to_thread(ears.hear, head, (*musicwords.VOCAB, *musicwords.DECOYS, "швейцар", *names))
        if text is None:  # помощник споткнулся: позвали нарочно — дослушает Whisper, включились сами — пропускаем
            return "" if self.auto else None
        called, cmd = self.order(text)
        if not called and not self.expects(uid):
            # имени «Легасов» модель не знает: «[unk] пауза» в начале фразы — может быть, и к нам. Проверит Whisper
            rest = re.sub(rf"^(?:{re.escape(localears.UNK)}\s*)+", "", text)
            if rest and rest != text and set(names) & set(ears.missing) and musicwords.parse(rest, bool(self.music and self.music.sounding(self.guild))):
                return None
            return ""
        if long or localears.UNK.strip("[]") in cmd:
            return None
        order = musicwords.parse(cmd, bool(self.music and self.music.sounding(self.guild)))
        simple = order is not None and order[0] not in ("play", "queue", "radio")
        return text if simple or hush_cmd(cmd) or leave_cmd(cmd) or (called and not cmd) else None

    def order(self, text):
        """Фраза → (обратились ли по имени, сама просьба без имени)."""
        found = self.cog.calls(self.guild, text)
        if not found:
            return False, text.strip(" ,.!?-—")
        if not _WORDS.search(text[:found[0][0]]):  # «Швейцар, включи музыку»
            return True, text[found[0][1]:].strip(" ,.!?-—")
        start, end = found[-1]
        cmd = text[end:].strip(" ,.!?-—")
        if len(cmd) < 2:  # позвали в конце фразы — просьба стоит перед именем
            cmd = (re.split(r"[.!?]+", text[:start].strip(" ,.!?-—")) or [""])[-1].strip(" ,-—")
        return True, cmd

    async def reply(self, uid, text):
        """Фраза распознана: нам ли она и что ответить. Перебить бота можно и без имени: «стоп», «всё, выйди»."""
        try:
            t0, member, talk = time.monotonic(), self.guild.get_member(uid), self.talk
            called, cmd = self.order(text)
            boss = uid == self.owner or bool(member and self.bot.has(member, self.cog.users_roles))
            live = self.live()
            near = live or (talk is not None and talk.end is not None and t0 - talk.end < AFTER_SEC)  # говорим или только что договорили
            ours = near and (boss or (talk is not None and uid == talk.to))
            job = self.job if self.job and self.job["uid"] == uid else None
            named = self.named[0] == uid and t0 - self.named[1] < NAMED_SEC
            asst = self.bot.get_cog("Assistant")
            asked = bool(self.pending) and t0 - self.pending[2] < 45 and self.pending[1].author.id == uid  # ждём «да» или «нет»
            if (called or ours or job or named) and leave_cmd(cmd):
                return await self.leave(uid, boss, called)
            if asked and ours and verdict(cmd) == "no":
                called = True  # отказаться можно и без имени: «не надо»
            elif not asked and ((live and (ours or called) and hush_cmd(cmd, "all" if called or talk is not None and uid == talk.to else "hard"))
                                or (job and hush_cmd(cmd, "cancel"))):
                if job:
                    job["mute"] = True  # ответ уже не нужен
                self.hush(None if boss else uid)
                return None
            if live and ours and not called and (m := HUSH_START.match(cmd)) and len(_WORDS.findall(cmd[m.end():])) > 1:
                called, cmd = True, cmd[m.end():].strip(" ,.!?-—")  # «стоп, я про другое: какая погода»
            if not (called or named or (asst and asst.awaiting(self.channel_id, uid)) or self.chatting(uid)):
                if talk is not None and uid == talk.to:
                    self.go_on()  # это не нам — договариваем
                return None  # без имени слушаем только ответ на свой вопрос или разговор один на один
            if talk is not None and talk.end is None and talk.to in (None, uid):
                self.hush(uid)  # спросил о другом — прежний ответ ему больше не нужен
            self.last_cmd, self.named = time.monotonic(), (0, 0.0)
            if not cmd and not asked:
                self.named = (uid, time.monotonic())  # позвал и замолчал: просьбу примем следующей фразой, уже без имени
                if self.buf.get(uid) or any(x[2] == uid for x in self.todo):
                    return None  # уже говорит дальше — не перебиваем
                return None if self.playing() else await self.say(random.choice(WHAT), uid)
            async with self.turn:
                if uid != self.owner and time.monotonic() - t0 > STALE_SEC:
                    return None  # пока выполняли чужую просьбу, эта устарела
                answer = await self.decide(uid, member, text, cmd)
            if answer:
                log.info("Голосовой Швейцар: ответ готов за %.1f с", time.monotonic() - t0)
                await self.say(answer, uid)
            return None
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("Голосовой Швейцар: фраза — %s", e)
            return None

    async def leave(self, uid, boss, called):
        """Просят выйти. Сначала замолкаем: с этим не ждут, пока договорим."""
        self.last_cmd, self.pending = time.monotonic(), None if boss else self.pending
        self.hush(None if boss else uid)
        member = self.guild.get_member(uid)
        if self.auto and member is not None and self.music is not None and self.music.may_steer(self.guild, member):
            # включились вместе с музыкой: «выйди» — выключить её и уйти; сказать это вправе любой, кто её слушает
            self.bot.spawn(self.music.steer(self.guild, member, "stop"), name="music-leave")
            return None
        if not boss:
            return await self.say("Не ты меня звал — не тебе и выгонять.", uid) if called else None
        self.bot.spawn(self.cog.stop(self.guild, "голосовой командой", by_hand=True))  # отдельно: stop гасит и эту задачу
        return None

    async def song(self, uid, member, cmd, ch):
        """Просьба о музыке — без ИИ. → что сказать вслух ("" — выполнили молча: музыку болтовнёй не перебиваем) или None — это не о музыке."""
        m, asst = self.music, self.bot.get_cog("Assistant")
        order = musicwords.parse(cmd, m.sounding(self.guild)) if m is not None and self.cog.music_words(self.guild) else None
        if order is None or asst is None or asst.may(member, musicwords.RIGHTS[order[0]]) is False:
            return None
        if order[0] in ("play", "queue") and asst.is_person(self.guild, order[1]) is True:
            return None  # «включи Вову» — это про микрофон, а не про песню

        async def tell(text):
            return await self.say(for_voice(self.guild, text), uid)
        job = self.job = {"uid": uid, "mute": False}
        try:
            ok, said = await m.perform(self.guild, member, *order, channel=ch, tell=tell, cancelled=lambda: job["mute"])
        finally:
            self.job = None
        if said:
            await self.private(member, content=said[:1900])
        return for_voice(self.guild, said) if said and (not ok or order[0] == "now") else ""

    async def decide(self, uid, member, text, cmd):
        """Выполнить просьбу. → что сказать вслух (None — ничего)."""
        ch = self.guild.get_channel(self.channel_id)
        await self.private(member, content=f"🗣 Услышал: «{text[:300]}»")
        asst = self.bot.get_cog("Assistant")
        if self.pending and time.monotonic() - self.pending[2] < 45 and self.pending[1].author.id == uid:
            plan, pctx, *_ = self.pending
            asked, reply = len(self.pending) > 3, verdict(cmd)
            if reply == "yes":
                self.pending = None
                res = await asst.run(pctx, plan) if asst else []
                await self.private(member, content=("\n".join(r.lstrip("\u200b") for r in res) or "Готово.")[:1900])
                bad = next((r for r in res if FAILED.match(r)), None)  # не вышло — «готово» не говорим
                return aloud(FAILED.sub("", bad)) if bad else None if self.playing() else random.choice(DONE)
            if reply == "no":
                self.pending = None
                return None if self.playing() else random.choice(NOPE)
            if not asked and not leave_cmd(cmd):  # не ответ — ничего не выполняем, один раз переспрашиваем
                self.pending = (plan, pctx, time.monotonic(), True)
                return self.cog.named(self.guild, AGAIN)
            self.pending = None  # опять о другом: прошлый план забыт, это новая просьба
        if not cmd:
            return None if self.playing() else random.choice(WHAT)
        if NOVISIT.search(cmd) and len(cmd) < 60:
            persona = self.bot.get_cog("Persona")
            if persona:
                persona.set_novisit(self.guild, uid, True)
            await self.say("Понял, больше сам не зайду. Передумаешь — команда «помощник визиты».", uid)
            self.bot.spawn(self.cog.stop(self.guild, "попросили не заходить", by_hand=True))  # отдельно: stop гасит и эту задачу
            return None
        if leave_cmd(cmd):
            return await self.leave(uid, uid == self.owner or self.bot.has(member, self.cog.users_roles), True)
        if (done := await self.song(uid, member, cmd, ch)) is not None:
            return done
        if not asst:
            return None
        said, job = [], {"uid": uid, "mute": False}
        ctx = types.SimpleNamespace(guild=self.guild, author=member, channel=ch, content=text, mentions=[],
                                    voice=True, pending=None, cancelled=lambda: job["mute"], ran=False)

        async def send(**kw):
            kw.pop("view", None)  # подтверждение — голосом
            return await self.private(member, **kw)

        async def filler():  # ИИ думает дольше пары секунд — не молчим
            await asyncio.sleep(2.2)
            if not job["mute"] and not self.playing() and self.guild.id not in self.cog.meet_starting:  # включаем запись — предупреждение и есть ответ
                said.append(1)
                await self.say(random.choice(THINK), uid)
        self.job, fill = job, asyncio.create_task(filler())
        try:
            summary = await asst.handle(ctx, cmd, send)
        finally:
            self.job = None
            if not said:
                fill.cancel()
        if self.chatty_until:
            self.chatty_until = time.monotonic() + 150  # разговор идёт — продолжаем слушать без «Швейцар»
        if ctx.pending:
            self.pending = (ctx.pending, ctx, time.monotonic())
        if job["mute"] and not ctx.pending:  # сказали «не надо», пока думали
            return "Поздно, уже сделал. Скажи «отмени» — верну." if ctx.ran else None
        if self.playing():  # поверх музыки — только ответ на вопрос или почему не вышло; сделал — молчим
            return None if not summary or (ctx.ran and not FAILED.match(summary)) else aloud(summary, 700 if LONG.search(cmd) else 220)
        return aloud(summary or random.choice(DONE), 700 if LONG.search(cmd) else 320)

    def playing(self):
        """Играет музыка (или вот-вот заиграет): бот не болтает, а молча выполняет."""
        return self.music is not None and self.music.busy(self.guild) is True


class Radio(Listener):
    """Слушатель только для пульта сайта (core/webears): слышит всех людей в войсе, ничего не распознаёт и не хранит."""
    radio = True

    def allowed(self, uid):
        ch = self.guild.get_channel(self.channel_id)
        return any(m.id == uid and not m.bot for m in getattr(ch, "members", []))


class HowToButton(discord.ui.DynamicItem[discord.ui.Button], template=r"jv:howto"):
    """«Как командовать» под коротким ответом в чате: подсказку видит только нажавший."""

    def __init__(self):
        super().__init__(discord.ui.Button(label="Как командовать", emoji="🎙", style=discord.ButtonStyle.secondary, custom_id="jv:howto"))

    @classmethod
    async def from_custom_id(cls, inter, item, match):
        return cls()

    async def callback(self, inter):
        jv = inter.client.get_cog("Jarvis")
        await inter.response.send_message(jv.howto(inter.guild) if jv and inter.guild else "Голосовой режим сейчас не загружен.", ephemeral=True)


def howto_view():
    v = discord.ui.View(timeout=None)
    v.add_item(HowToButton())
    return v


class Jarvis(commands.Cog):
    sending: "set[int]" = set()  # собрания, отчёт по которым отправляется прямо сейчас
    closing: "set[int]" = set()  # собрания, у которых дораспознаём конец: их отчёт ещё впереди
    key_fail: "dict[str, tuple]" = {}  # ключ Groq → (с какого времени распознавание не работает, почему)
    broken: "dict[int, list]" = {}  # id собрания → [когда оборвалась запись (None — идёт), сколько раз возвращались]
    limit_told: "dict[int, tuple]" = {}  # сервер → (счётчик, что уже сказали про лимит)
    ears = localears.ears  # распознавание на месте, если установлено
    whisper_dead: "set[tuple]" = set()  # (ключ, модель), которых у Groq больше нет
    whisper_rpd: "dict[tuple, int]" = {}  # (ключ, модель) → настоящий предел суток
    whisper_out: "dict[tuple, float]" = {}  # (ключ, модель) → до какого момента Groq отказал из-за него
    late_said: "dict[int, float]" = {}  # сервер → когда предупреждали опоздавшего голосом
    meet_starting: "dict[int, int]" = {}  # сервер → войс, где сейчас включаем запись (0 — уже попросили не включать)
    kicks: "dict[int, int]" = {}  # сервер → сколько раз выкинули с этой записи

    def __init__(self, bot):
        self.bot = bot
        self.listeners = {}
        self.music_told = {}  # guild_id → (войс, когда предупредили голосом, что слушаем команды музыки)
        self.ears_asked = False
        self.deaf = set()   # guild_id — слушатель, что включается с музыкой, выключили руками: до её конца не включаем
        self.radios = {}    # guild_id → Radio: войс слушают на сайте, а голосовой Швейцар выключен
        self._whisper_by_key = {}  # (ключ Groq, модель) -> метки последних распознаваний (минутный лимит)
        self.whisper_dead = set()  # модели, которых у Groq больше нет (до перезапуска)
        self.whisper_rpm, self.whisper_rest = {}, {}  # (ключ, модель) -> настоящий лимит минуты; до какого момента не спрашивать
        self.whisper_rpd, self.whisper_out = {}, {}  # (ключ, модель) -> настоящий лимит суток; до какого момента Groq отказал из-за него
        self.whisper_fail_since, self.whisper_fail_reason = None, ""  # для сторожа (cogs/maintenance.py)
        self.asking = set()  # guild_id — сейчас ходим спрашивать человека в войсе (ask_voice)
        self.meet_checking = set()  # guild_id — уже ждём, чтобы проверить «📋 Собрание»
        self.meet_fail = {}         # guild_id -> когда не смогли включить запись (не повторяем 10 минут)
        self.meet_paused = set()    # guild_id — запись на собрании закончили руками: не включаем, пока не разойдутся
        # живёт у бота, а не у модуля: перезагрузка модуля посреди отправки не должна дать второй такой же отчёт
        self.sending = bot.__dict__.setdefault("meet_sending", set())
        self.closing, self.key_fail, self.broken, self.limit_told, self.late_said = set(), {}, {}, {}, {}
        self.meet_starting, self.kicks = {}, {}
        self.resumed = False
        bot.db.c.executescript(mins.SCHEMA)
        for r in bot.db.all("SELECT guild_id, value FROM guild_settings WHERE key='meet:paused'"):
            if time.time() - int(r["value"]) < PAUSE_SEC:  # перезапуск посреди собрания: «выйди» остаётся в силе
                self.meet_paused.add(r["guild_id"])
        from cogs.assistant import USERS
        self.users_roles = USERS

    async def cog_load(self):
        self.meet_loop.start()

    def music_words(self, guild):
        """Команды музыки голосом у семьи включены?"""
        return bool(self.bot.feature(guild, "voice:music"))

    def with_music(self, guild, who=None):
        """Заиграла музыка: если распознаём на месте — слушаем команды, пока она играет (предупредив об этом). Лимит Whisper это не тратит."""
        if self.ears.ready and self.music_words(guild) and guild.id not in self.listeners and guild.id not in self.deaf \
                and guild.id not in self.asking and guild.id not in self.meet_starting:
            self.bot.spawn(self._with_music(guild, who), name="music-ears")

    async def _with_music(self, guild, who):
        music = self.bot.get_cog("Music")
        vc = music.vc(guild) if music else None
        room = guild.get_channel(vc.channel.id) if vc and vc.channel else None
        here = [m for m in getattr(room, "members", []) if not m.bot and self.bot.has(m, config.FAMILY_PLUS)]
        who = next((m for m in here if who is not None and m.id == who.id), here[0] if here else None)
        if who is None or guild.id in self.listeners or guild.id in self.meet_starting:
            return
        said = await self.start(guild, who, quiet=True)
        li = self.listeners.get(guild.id)
        if li is None or said.startswith("❌"):
            return log.info("Слушатель музыки не включился: %s", said[:150])
        li.auto, li.idle_stop = True, float("inf")
        if music.vc(guild) is None:  # пока подключался, бот из войса вышел
            self.without_music(guild)

    def without_music(self, guild):
        """Бот уходит из войса или музыку выключили кнопкой: слушатель, который включился вместе с ней, больше не нужен."""
        self.deaf.discard(guild.id)
        li = self.listeners.get(guild.id)
        if li is None or not li.auto or li.minutes is not None:
            return
        del self.listeners[guild.id]
        music = self.bot.get_cog("Music")
        if music:
            music.hold.pop(guild.id, None)
        li.stop()
        self.unsign(guild, li)
        self.show_mic(guild)

    async def sign(self, guild, li):
        """Надпись под названием войса «слушаю команды»: её видят все, и говорить об этом поверх музыки незачем. → стоит ли."""
        ch = guild.get_channel(li.channel_id)
        try:
            await asyncio.wait_for(ch.edit(status=self.named(guild, MUSIC_SIGN)), 5)
        except (discord.HTTPException, TypeError, AttributeError, asyncio.TimeoutError):  # нет права, сцена, Discord просит подождать
            return False
        li.signed = ch.id
        self.bot.db.gset(guild.id, "ears:sign", ch.id)
        return True

    def unsign(self, guild, li):
        cid, li.signed = li.signed, None
        if cid:
            self.bot.spawn(self._unsign(guild, cid), name="ears-unsign")

    async def _unsign(self, guild, cid):
        li, ch = self.listeners.get(guild.id), guild.get_channel(cid)
        if li is not None and li.signed == cid:
            return  # тем временем снова слушаем там же
        self.bot.db.gset(guild.id, "ears:sign", "")
        try:
            if ch is not None:
                await ch.edit(status=None)
        except (discord.HTTPException, TypeError):
            pass

    @commands.Cog.listener()
    async def on_ready(self):
        """Запустились: снять надпись, оставшуюся с прошлого раза, и один раз поставить слух на месте."""
        for g in list(self.bot.home_guilds):
            cid = str(self.bot.db.gget(g.id, "ears:sign") or "")
            if cid.isdecimal() and g.id not in self.listeners:
                self.bot.spawn(self._unsign(g, int(cid)), name="ears-unsign")
        if not self.ears_asked:
            self.ears_asked = True
            self.bot.spawn(self.get_ears(), name="ears-install")

    async def get_ears(self):
        await asyncio.sleep(EARS_WAIT)
        if READY and any(self.music_words(g) for g in self.bot.home_guilds) and await self.ears.install():
            music = self.bot.get_cog("Music")
            for g in list(self.bot.home_guilds) if music else ():
                if music.sounding(g):  # музыка уже играет — слушаем с этого места
                    self.with_music(g, music.player(g).current.requester)

    def show_mic(self, guild):
        """На панели музыки видно, слушаем ли команды."""
        livepanel.touch(self.bot, guild, "music", delay=1)

    def cog_unload(self):
        self.meet_loop.cancel()
        for li in [*self.listeners.values(), *self.radios.values()]:
            li.stop()
        self.ears.close()

    # ---------- звук для пульта сайта ----------
    def can_hear(self):
        return READY

    def tap(self, guild, channel_id, cb):
        """Отдавать звук войса в cb. Вызывают раз в секунду: слушатель мог смениться."""
        li = self.listeners.get(guild.id)
        if li and li.running and li.channel_id == channel_id:
            self.radio_off(guild.id)
            li.tap = cb
            return
        if guild.id in self.asking:
            return  # бот ждёт ответ на свой вопрос — сокет занят, через секунду попробуем снова
        r = self.radios.get(guild.id)
        if r is None or r.channel_id != channel_id or not r.running:
            self.radio_off(guild.id)
            try:
                if not disnake.opus.is_loaded():
                    disnake.opus._load_default()
            except Exception:  # noqa: BLE001
                pass
            r = self.radios[guild.id] = Radio(self, guild, channel_id, 0, temp=True)
        r.tap = cb

    def untap(self, guild):
        self.radio_off(guild.id)
        li = self.listeners.get(guild.id)
        if li:
            li.tap = None

    def radio_off(self, gid):
        r = self.radios.pop(gid, None)
        if r:
            r.stop()

    # ---------- «сходи-спроси-принеси ответ» ----------
    def ask_busy(self, guild, channel):
        """Почему сейчас нельзя сходить спросить (или None). голосовой Швейцар слушает в другом канале — не уводим его."""
        if not READY:
            return "на хостинге нет модулей для приёма звука"
        if not self.whisper_key(guild):
            return "нет ключа Groq для распознавания речи (`/ии ключ`)"
        if guild.id in self.asking:
            return "я уже пошёл спрашивать другого — дай закончить"
        li = self.listeners.get(guild.id)
        if li and li.channel_id != channel.id:
            return f"я слушаю команды в <#{li.channel_id}>, оттуда не уйду"
        music = self.bot.get_cog("Music")
        if not music or not music.dn or not music.dn.is_ready():
            return "голосовой модуль ещё запускается"
        vc = music.vc(guild)
        if vc and vc.is_connected() and vc.channel and vc.channel.id != channel.id and vc.is_playing() \
                and music.player(guild).current:
            return f"в <#{vc.channel.id}> играет музыка"
        return None

    async def ask_capture(self, guild, channel, user_id, timeout=20):
        """Одноразово поймать первую распознанную фразу user_id в channel. → текст или None (молчал/не разобрал).
        Бот уже должен стоять в канале. голосовой Швейцар слушает тут же — берём его слушателя, иначе свой временный."""
        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        li = self.listeners.get(guild.id)
        own = None
        if li and li.channel_id == channel.id:
            if li.capture:
                return None
            li.capture = (user_id, fut)
        else:
            own = li = Listener(self, guild, channel.id, user_id, temp=True)
            li.capture = (user_id, fut)
        try:
            return await asyncio.wait_for(asyncio.shield(fut), timeout=max(5, min(60, timeout)))
        except asyncio.TimeoutError:
            return None
        finally:
            if li.capture and li.capture[1] is fut:
                li.capture = None
            if own:
                own.stop()

    async def ask_voice(self, guild, channel, member, question, timeout=20):
        """Зайти в channel, спросить вслух, дождаться ответа member. → (текст|None, причина сбоя|None)."""
        why = self.ask_busy(guild, channel)
        if why:
            return None, why
        music = self.bot.get_cog("Music")
        self.asking.add(guild.id)
        held = guild.id not in music.hold
        try:
            if held:
                music.hold[guild.id] = channel.id  # после вопроса не выходим — надо послушать ответ
            ok = await music.announce(guild, [channel.id], text=question)
            vc = music.vc(guild)
            if not ok or not vc or not vc.is_connected() or not vc.channel or vc.channel.id != channel.id:
                return None, "не смог зайти в войс или озвучить вопрос"
            if not disnake.opus.is_loaded():
                try:
                    disnake.opus._load_default()
                except Exception:
                    pass
            text = await self.ask_capture(guild, channel, member.id, timeout)
            return (text or None), (None if text else "не услышал ответа")
        except Exception as e:
            log.warning("Спросить в войсе: %s", e)
            return None, "что-то сломалось по дороге"
        finally:
            self.asking.discard(guild.id)
            if held and guild.id not in self.listeners and music.hold.get(guild.id) == channel.id:
                music.hold.pop(guild.id, None)
                vc = music.vc(guild)
                if vc and not music.player(guild).current:
                    try:
                        await vc.disconnect(force=True)
                    except Exception:
                        pass

    # ---------- распознавание ----------
    def whisper_key(self, guild):
        """Ключ Groq для распознавания: домашний сервер — ключ хоста, остальные семьи — только свой (/ии ключ)."""
        ai = self.bot.ai_for(guild)
        return ai.keys.get("groq", "")

    def whisper_counter(self, guild):
        """Дневной счётчик ключа: ключ хоста один на все семьи — и счётчик у него общий, у своего ключа семьи — свой."""
        day = now().strftime("%Y-%m-%d")
        return f"whisper:{day}" if self.is_host_key(self.whisper_key(guild)) else f"whisper:{day}:{guild.id}"

    def is_host_key(self, key):
        return bool(key) and key == (getattr(getattr(self.bot, "ai", None), "keys", None) or {}).get("groq")

    def used_today(self, guild):
        return int(self.bot.db.get(self.whisper_counter(guild)) or 0)

    def whisper_left(self, key, counter):
        """Сколько распознаваний осталось на сегодня: у каждой живой модели свой суточный предел."""
        mono, left = time.monotonic(), 0
        for m in self._whisper_models(key):
            if self.whisper_out.get((key, m), 0) <= mono:
                left += max(0, self.whisper_rpd.get((key, m), DAILY_LIMIT) - int(self.bot.db.get(f"{counter}:{m}") or 0))
        return left

    def left_today(self, guild):
        return self.whisper_left(self.whisper_key(guild), self.whisper_counter(guild))

    def daily_cap(self, key):
        """Суточный предел ключа — по всем живым моделям вместе."""
        return sum(self.whisper_rpd.get((key, m), DAILY_LIMIT) for m in self._whisper_models(key))

    def left_text(self, guild):
        return (f"Распознаваний сегодня: {self.used_today(guild)}, осталось: {self.left_today(guild)} "
                f"из {self.daily_cap(self.whisper_key(guild))} (бесплатный предел Groq)"
                + ("\nСвой слух работает: команды музыки — без лимита, а кончится Groq — всё остальное тоже слушаю сам." if self.ears.ready else ""))

    def back_text(self, key):
        """Когда слух вернётся: счётчик суток обнуляется в три ночи по Москве, а если отказал сам Groq — когда он велел."""
        mono = time.monotonic()
        out = [t - mono for m in self._whisper_models(key) if (t := self.whisper_out.get((key, m), 0)) > mono]
        return f"ещё примерно {max(1, round(min(out) / 60))} мин" if out else "до трёх ночи по Москве"

    def enough_for(self, guild):
        """Предупреждение перед записью собрания: на сколько минут хватит бесплатного распознавания. Хватит надолго — пусто."""
        if self.ears.ready:
            return ""  # кончится Whisper — дослушаем сами
        left = self.left_today(guild)
        mins_ = left * PHRASE_SEC // 60
        if mins_ >= MEET_LOW:
            return ""
        if not left:
            return "⚠️ Бесплатное распознавание на сегодня кончилось — в протокол сейчас ничего не попадёт."
        return (f"⚠️ Бесплатного распознавания на сегодня хватит примерно на {max(1, mins_)} мин разговора (осталось фраз: {left}). "
                "Что не поместится, в протокол не попадёт — в отчёте будет сказано, сколько фраз пропущено.")

    def whisper_result(self, key, reason=None):
        """Состояние распознавания — по ключу: сбой ключа семьи не тревожит владельца бота, а сбой хоста виден сторожу."""
        if reason is None:
            self.key_fail.pop(key, None)
        else:
            self.key_fail[key] = (self.key_fail.get(key, (time.time(),))[0], reason)
        home = getattr(self.bot, "home_id", None)
        if self.is_host_key(key) or isinstance(home, int) and home and self.bot.ai_for(home).keys.get("groq") == key:
            self.whisper_fail_since, self.whisper_fail_reason = self.key_fail.get(key, (None, ""))

    async def limit_say(self, guild, level):
        """Лимит слуха кончился (full) или остался только запас (low) — сказать один раз за сутки: голосом и в чат войса."""
        if self.ears.ready:
            return  # слышим и без него — говорить не о чем
        mark = (self.whisper_counter(guild), level)
        if self.limit_told.get(guild.id) in (mark, (mark[0], "full")):
            return
        text = (f"На сегодня лимит слуха кончился: голосом не слышу {self.back_text(self.whisper_key(guild))}. Пишите в чат." if level == "full" else
                f"Лимит слуха на сегодня подходит к концу, осталось фраз: {self.left_today(guild)}. Дальше слышу только того, кто меня позвал, "
                "и записываю собрания.")
        li = self.listeners.get(guild.id)
        ch = guild.get_channel(li.channel_id) if li else None
        if ch is None:
            return  # сказать негде — скажем, когда позовут в войс
        self.limit_told[guild.id] = mark
        try:
            await ch.send("🔇 " + text)
        except (discord.HTTPException, AttributeError):
            pass
        await self.say(guild, text)

    async def transcribe(self, guild, pcm, low=False, wait=False):
        """low=True — фраза не того, кто позвал: она не тратит запас лимита, оставленный позвавшему.
        wait=True (протокол) — упёрлись в минутный лимит: ждём, а не выкидываем фразу. Тишина → ""."""
        key = self.whisper_key(guild)
        if not key and not self.ears.ready:
            return None
        wav, voiced = await asyncio.to_thread(pcm_to_wav16k, pcm)
        if voiced < MIN_VOICED:
            return ""  # тишина или шум — не тратим лимит и не даём распознавателю «додумать» команду
        text = await self._whisper(guild, key, wav, "cmd.wav", "audio/wav", low, wait) if key else None
        if text is None and self.ears.ready:  # Whisper кончился на сегодня, сбоит или ключа нет — дослушиваем сами: чуть хуже, зато без лимита
            text = await asyncio.to_thread(self.ears.hear, pcm)
        return text

    async def transcribe_file(self, guild, data, filename="voice.ogg", ctype="audio/ogg"):
        """Голосовое сообщение Discord (ogg/opus) → текст. Те же лимиты и тот же ключ, что у голосового Швейцара."""
        key = self.whisper_key(guild)
        if not key or not data:
            return None
        return await self._whisper(guild, key, data, filename, ctype, False)

    async def _whisper(self, guild, key, payload, filename, ctype, low, wait=False):
        counter = self.whisper_counter(guild)
        own = addressing.own(self.bot, guild).full  # своё имя бота распознаватель должен знать заранее, иначе пишет его криво
        hint = {"name": own} if own else {}
        try:
            for _ in range(6 if wait else 2):
                left = self.whisper_left(key, counter)
                if left <= (self.daily_cap(key) * DAILY_KEEP if low else 0):
                    self.bot.spawn(self.limit_say(guild, "low" if left else "full"))
                    return None
                free = self.whisper_free(key, counter)
                if low and sum(n for _, n in free) <= OWNER_RESERVE:
                    return None  # остаток минуты — тому, кто позвал
                for model, _ in free:
                    self._whisper_by_key[(key, model)].append(time.monotonic())
                    text = await self._whisper_call(key, payload, filename, ctype, model, counter, **hint)
                    if text is not False:  # False — у этой модели лимит или её больше нет: пробуем вторую
                        return text
                if not self.whisper_left(key, counter):
                    continue  # Groq только что отказал из-за суток: ждать минуту незачем
                pause = self.whisper_pause(key, counter)
                if low or not wait and pause > CMD_WAIT:
                    return None
                await asyncio.sleep(min(61, max(0.5, pause)))  # протоколу важна каждая фраза, позвавшему — его просьба
            return None
        except Exception as e:
            log.warning("Whisper: %s", e)
            self.whisper_result(key, type(e).__name__)
            return None

    def _whisper_models(self, key):
        return [m for m in WHISPER_MODELS if (key, m) not in self.whisper_dead] or list(WHISPER_MODELS[-1:])

    def _day_models(self, key, counter):
        """Модели, у которых ещё есть место на сегодня."""
        mono = time.monotonic()
        return [m for m in self._whisper_models(key) if self.whisper_out.get((key, m), 0) <= mono
                and int(self.bot.db.get(f"{counter}:{m}") or 0) < self.whisper_rpd.get((key, m), DAILY_LIMIT)]

    def whisper_free(self, key, counter):
        """Модели, у которых на этой минуте есть место: [(модель, сколько)]. Лимит у Groq — у каждой модели свой."""
        mono, out = time.monotonic(), []
        for m in self._day_models(key, counter):
            calls = self._whisper_by_key.setdefault((key, m), [])
            calls[:] = [c for c in calls if mono - c < 60]
            n = self.whisper_rpm.get((key, m), WHISPER_RPM) - len(calls)
            if n > 0 and self.whisper_rest.get((key, m), 0) <= mono:
                out.append((m, n))
        return out

    def whisper_pause(self, key, counter):
        """Через сколько секунд у какой-нибудь модели освободится место."""
        mono, out = time.monotonic(), []
        for m in self._day_models(key, counter):
            calls, cap = self._whisper_by_key.get((key, m), []), self.whisper_rpm.get((key, m), WHISPER_RPM)
            full = 60 - (mono - sorted(calls)[-cap]) if len(calls) >= cap else 0
            out.append(max(full, self.whisper_rest.get((key, m), 0) - mono, 0))
        return min(out, default=0)

    def whisper_limited(self, key, model, text):
        """Groq сказал «слишком часто»: запоминаем настоящий лимит минуты или суток и сколько ждать; тем временем работает вторая модель."""
        if m := re.search(r"per day \((RP|AS)D\): Limit (\d+)", text):
            if m[1] == "RP" and int(m[2]) > 0:
                self.whisper_rpd[(key, model)] = int(m[2])
            self.whisper_out[(key, model)] = time.monotonic() + limit_pause(text)  # сутки у Groq скользящие: место освободится раньше полуночи
            return
        m = re.search(r"per minute \(RPM\): Limit (\d+)", text)
        if m and int(m[1]) > 0:
            self.whisper_rpm[(key, model)] = int(m[1])
        self.whisper_rest[(key, model)] = time.monotonic() + limit_pause(text)

    def calls(self, guild, text):
        """Где во фразе обращение к боту — «Швейцар» или имя, которое ему дала семья: [(начало, конец)]."""
        return addressing.spans(text, addressing.own(self.bot, guild), lambda w: bool(WAKE_ANY.match(w)) or _voice_name(w))

    def named(self, guild, text):
        """Заготовка с именем, которое боту дала семья: «Скажи коротко: „Валерий, да“»."""
        name = addressing.call_name(self.bot, guild)
        return text if name == "Швейцар" else text.replace("Швейцар", name)

    def fuzzy_wake(self, text, first=False):
        """Имя бота, которое распознаватель записал криво («Швицар», «Шварцар», «Sveitsar»): совпадения слов.
        first — только если имя первое слово фразы (как WAKE.match)."""
        hits = [m for m in _WORDS.finditer(text[:300]) if is_name(m.group(0)) or _voice_name(m.group(0))]
        if first:
            w = _WORDS.search(text)
            return w if w and hits and hits[0].start() == w.start() else None
        return hits

    async def _whisper_call(self, key, payload, filename, ctype, model, counter, name=""):
        """Текст / None (не распознано, лимит) / False (модель недоступна — пробуем следующую)."""
        form = aiohttp.FormData()
        form.add_field("file", payload, filename=filename, content_type=ctype)
        form.add_field("model", model)
        form.add_field("language", "ru")
        form.add_field("response_format", "verbose_json")
        form.add_field("temperature", "0")
        # подсказка только для написания имени. Готовых команд в ней быть не должно: на шуме распознаватель
        # возвращает текст подсказки, и бот «слышал» команду, которую никто не говорил
        form.add_field("prompt", f"Разговор в голосовом канале. К боту обращаются по имени: {name + ', ' if name else ''}Швейцар.")
        if True:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=30)) as s:
                async with s.post("https://api.groq.com/openai/v1/audio/transcriptions", data=form,
                                  headers={"Authorization": f"Bearer {key}"}) as r:
                    if r.status in (400, 404) and "model" in (await r.text()).lower() and \
                            model != WHISPER_MODELS[-1]:
                        log.warning("Whisper: модель %s недоступна (%s) — перехожу на запасную", model, r.status)
                        self.whisper_dead.add((key, model))  # у другого ключа модель может быть
                        return False
                    if r.status != 200:
                        body = await r.text()
                        if r.status == 429:  # минутный лимит — штатно: сразу пробуем вторую модель
                            log.info("Whisper 429, %s: %s", model, re.sub(r"org_\w+", "org", body)[:260])
                            self.whisper_limited(key, model, body)
                            return False
                        log.warning("Whisper %s: %s", r.status, body[:200])
                        self.whisper_result(key, f"ошибка {r.status}")
                        return None
                    data = await r.json()
                    self.whisper_result(key)
                    # в дневной счётчик — только реально распознанное (429 и сбои лимит не съедают)
                    for k in (counter, f"{counter}:{model}"):
                        self.bot.db.set(k, int(self.bot.db.get(k) or 0) + 1)
                    cap = str(r.headers.get("x-ratelimit-limit-requests") or "")  # у Groq это предел именно суток
                    if cap.isdigit() and int(cap) > 0:
                        self.whisper_rpd[(key, model)] = int(cap)
                    segs = data.get("segments")
                    if isinstance(segs, list) and segs:
                        # выкидываем куски, где это не речь. Правило самого Whisper: «тишина» = no_speech высокий
                        # И уверенность низкая. Раньше резали по любому из двух — и теряли слова команды
                        good = []
                        for sg in segs:
                            if not isinstance(sg, dict):
                                continue
                            ns, lp = float(sg.get("no_speech_prob") or 0), float(sg.get("avg_logprob") or 0)
                            if (ns > 0.6 and lp < -0.8) or lp < -1.6 or JUNK.search(sg.get("text", "")):
                                continue
                            good.append(sg.get("text", ""))
                        return "".join(good).strip()
                    text = (data.get("text") or "").strip()
                    return "" if JUNK.search(text) else text

    async def say(self, guild, text, reply=False):
        """Сказать там, где слушаем. reply — ответ на просьбу; остальное (встретить вошедшего, пошутить) поверх музыки не говорим.
        → прозвучало ли."""
        music = self.bot.get_cog("Music")
        li = self.listeners.get(guild.id)
        if not (music and li and text):
            return False
        if not reply and not text.startswith((self.REC_HELLO, self.REC_AGAIN, self.MUSIC_HELLO)) and music.busy(guild) is True:
            return False
        own = li.talk is None or li.talk.end is not None  # сказали мимо Listener.say: встретить вошедшего, предупредить о записи
        if own:
            li.talk = Talk()
        talk = li.talk
        try:
            # о записи люди должны узнать целиком — это не перебить ни словом, ни голосом
            firm = {"firm": True} if text.startswith((self.REC_HELLO, self.REC_AGAIN, self.MUSIC_HELLO)) else {}
            return await music.announce(guild, [li.channel_id], text=text, **firm)
        finally:
            if own:
                talk.end = time.monotonic()

    # ---------- старт / стоп ----------
    async def start(self, guild, member, inter=None, hello=None, quiet=False):
        """quiet — играет музыка: вместо приветствия коротко предупредить поверх неё, что слушаем. hello="" — предупредит тот, кто позвал."""
        if not READY:
            return "❌ На хостинге нет нужных модулей для приёма звука."
        music = self.bot.get_cog("Music")
        if not music or not music.dn or not music.dn.is_ready():
            return "❌ Голосовой модуль ещё запускается — попробуй через 10 секунд."
        if not member.voice or not member.voice.channel:
            return "❌ Сначала зайди в голосовой канал."
        if guild.id in self.asking:
            return "❌ Я сейчас пошёл спрашивать человека в войсе — позови через полминуты."
        if guild.id in self.meet_starting and hello != "":  # "" — зовёт само включение записи
            return "❌ Я как раз включаю запись собрания — позови через полминуты."
        if not self.whisper_key(guild) and not self.ears.ready:
            return "❌ Для голосовых команд нужен бесплатный ключ Groq — руководство может вставить его: `/ии ключ`."
        rec = self.listeners.get(guild.id)
        if rec and rec.minutes is not None:
            # идёт протокол собрания — никуда не уходим (проведать, музыка, «/швейцар» в другом войсе):
            # раньше новый слушатель молча затирал запись, и отчёт не приходил
            return (f"❌ Я сейчас веду протокол собрания в <#{rec.channel_id}> — освобожусь, когда оно закончится "
                    "(или выключи запись: `/собрание запись`).")
        try:
            if not disnake.opus.is_loaded():
                disnake.opus._load_default()
        except Exception:
            pass
        ch = member.voice.channel
        before = self.listeners.get(guild.id)
        # один заход за раз: второй вызов (или объявление) во время подключения принял бы ещё не поднявшуюся связь за
        # мёртвую и оборвал её. Поднятую связь ждёт и мёртвую сбрасывает сам music.go
        async with music.locks.setdefault(guild.id, asyncio.Lock()):
            old = self.listeners.get(guild.id)
            if old is not None and old is not before:  # пока ждали очереди, меня уже позвали
                return (f"🎙 Я уже слушаю в <#{old.channel_id}>. Выключить: «Швейцар, выйди» или `/швейцар`." if old.channel_id == ch.id else
                        f"❌ Меня только что позвали в <#{old.channel_id}>.")
            vc = music.vc(guild)
            if vc and vc.channel and vc.channel.id != ch.id and vc.is_playing() and music.humans(guild, vc.channel.id):
                return f"❌ Я сейчас играю музыку в <#{vc.channel.id}>."
            try:
                vc = await music.go(guild, music.dn.get_channel(ch.id))
            except Exception as e:
                log.warning("Голосовой Швейцар: не зашёл в войс — %r", e)
                return f"❌ Не могу зайти в войс: {e or type(e).__name__}. Попробуй ещё раз через несколько секунд."
            if not vc or not vc.is_connected():
                return "❌ Не получилось подключиться к голосовому каналу. Попробуй ещё раз через несколько секунд."
            old = self.listeners.pop(guild.id, None)
            if old:
                old.stop()
                if old.signed != ch.id:
                    self.unsign(guild, old)
                if old.minutes is not None and old.meeting_id:  # на всякий случай: протокол не теряем
                    self.close_minutes(guild, old, "слушатель сменился")
            music.hold[guild.id] = ch.id
            li = self.listeners[guild.id] = Listener(self, guild, ch.id, member.id)
            li.signed = old.signed if old and old.signed == ch.id else None  # тот же войс — надпись остаётся
        if inter is not None:
            li.inter, li.inter_at = inter, time.monotonic()
        self.show_mic(guild)
        # втихую не слушаем никогда. Играет музыка — об этом говорит надпись под войсом; голосом — если её не поставить или фразы всех слышит Groq
        if quiet:
            t, (told, at) = time.monotonic(), self.music_told.get(guild.id, (0, float("-inf")))
            if not (await self.sign(guild, li) and self.ears.ready) and (told != ch.id or t - at >= MUSIC_TOLD):
                self.music_told[guild.id] = (ch.id, t)
                self.bot.spawn(self.say(guild, self.MUSIC_HELLO))
        elif hello != "":
            self.bot.spawn(self.say(guild, hello or self.named(guild, random.choice(HELLO))))
        said = f"🎙 Слушаю команды в {ch.mention}."
        if inter is None:  # позвали словами в общем чате: там хватит строки, подсказка — под кнопкой (HowToButton)
            return said
        return (f"{said} Первые 15 минут что услышал и что сделал покажу здесь (видишь только ты), дальше — только голосом.\n"
                + self.howto(guild))

    def howto(self, guild):
        return self.named(guild, "Говори: «Швейцар, …». В чат ничего не пишу.\n"
                                 "Музыка: «Швейцар, пауза», «дальше», «громче», «включи …».\n"
                                 "Меня можно перебить: «стоп» — замолчу, «всё, выйди» — уйду.\n"
                                 "Серьёзное (мут, выговор…) подтверждай голосом: «Швейцар, да» / «Швейцар, нет». "
                                 "Выключить: «Швейцар, выйди» или `/швейцар`.")

    # ---------- протокол собрания ----------
    REC_HELLO = "Веду протокол собрания. Всё, что здесь говорят, записывается."
    REC_AGAIN = "Напоминаю: идёт запись протокола."
    MUSIC_HELLO = "Слушаю команды."

    async def minutes_start(self, guild, member, auto=False, resume=None):
        """Зайти в войс автора и записывать всё сказанное. Вслух и текстом предупреждаем, что идёт запись.
        auto — сам зашёл на «📋 Собрание» (и сам уйдёт, когда оно кончится); resume — продолжить запись после
        перезапуска бота (id из meetings). Одно включение за раз: предупреждение звучит до 40 секунд."""
        if guild.id in self.meet_starting:
            return "📝 Уже включаю запись — сначала предупреждаю людей."
        self.meet_starting[guild.id] = member.voice.channel.id if member.voice and member.voice.channel else -1
        try:
            return await self._minutes_start(guild, member, auto, resume)
        finally:
            self.meet_starting.pop(guild.id, None)

    async def _minutes_start(self, guild, member, auto, resume):
        cancelled = "❌ Меня попросили выйти или увели из войса, пока я предупреждал о записи, — запись не включил."
        li = self.listeners.get(guild.id)
        if li and li.minutes is not None and member.voice and li.channel_id == member.voice.channel.id:
            return f"📝 Протокол в <#{li.channel_id}> уже ведётся."
        if li and li.minutes is not None:
            return (f"❌ Я сейчас веду протокол собрания в <#{li.channel_id}> — новый начну, когда оно закончится "
                    "(или выключи запись: `/собрание запись`).")
        came = not li or not member.voice or li.channel_id != member.voice.channel.id
        if came:
            res = await self.start(guild, member, hello="")
            li = self.listeners.get(guild.id)
            if not self.meet_starting.get(guild.id):  # попросили выйти, пока заходил
                await self.stop(guild)
                return cancelled
            if not li or str(res).startswith("❌"):
                return res
        ch = guild.get_channel(li.channel_id)
        room = li.channel_id
        few = self.enough_for(guild)
        wrote = await self.warn(ch, "🔴 **Идёт запись собрания.** Всё, что здесь говорят, расшифровывается — после собрания "
                                    "руководство получит протокол." + (" (продолжаю прерванную запись)" if resume else "")
                                + (f"\n{few}" if few else ""))
        try:  # запись включаем после предупреждения, но голосового сервиса ждём не вечно
            said = bool(await asyncio.wait_for(self.say(guild, self.REC_HELLO + (
                "" if auto else " Закончить: «Швейцар, закончи протокол».")), 40))
        except Exception as e:  # noqa: BLE001
            log.warning("Протокол: голосом не предупредил — %s", type(e).__name__)
            said = False
        if self.listeners.get(guild.id) is li and li.channel_id != room:  # перенесли в другой войс
            await self.stop(guild, "меня увели в другой войс", by_hand=True)
        if self.listeners.get(guild.id) is not li or not self.meet_starting.get(guild.id):
            return cancelled
        if resume and not self.bot.db.one("SELECT 1 FROM meetings WHERE id=? AND status='open'", resume):
            if came:
                await self.stop(guild)
            return "❌ Эту запись уже закончили — не продолжаю."
        if li.minutes is not None:
            return f"📝 Протокол в <#{li.channel_id}> уже ведётся."
        if not wrote and not said:
            if came:
                await self.stop(guild)
            return ("❌ Не смог предупредить людей о записи ни голосом, ни в чате войса — запись не включил. Дай мне право писать "
                    f"в чат <#{li.channel_id}>.")
        here = [m.id for m in getattr(ch, "members", []) if not m.bot]
        li.minutes, li.auto_meeting, li.skipped, li.rec_at = [], auto, 0, time.monotonic()
        li.auto = False
        if self.is_meet(guild, li.channel_id):
            self.meet_free(guild, keep_kicks=resume or auto)
        li.warned = set(here) | set(mins.people(self.bot.db.one("SELECT people FROM meetings WHERE id=?", resume)) if resume else ())
        li.meeting_id = resume or mins.open_meeting(self.bot.db, guild.id, li.channel_id, member.id, auto, here)
        if resume:
            mins.add_people(self.bot.db, resume, here)
        li.idle_stop = max(li.idle_stop, 3 * 3600)
        how = ("голосом и в чате войса" if said and wrote else "голосом (в чат войса писать не могу)" if said else
               "в чате войса (голосом не вышло)")
        return (f"📝 Веду протокол в <#{li.channel_id}>. О записи предупредил {how}; кто придёт позже, тому напишу в чат войса. "
                f"Закончить: «Швейцар, закончи протокол» или `/собрание запись`. Отчёт придёт в ЛС Главе и в канал совета."
                + (f"\n{few}" if few else ""))

    @staticmethod
    async def warn(ch, text, **kw):
        """Сообщение в чат войса → ушло ли."""
        try:
            await ch.send(text, **kw)
            return True
        except (discord.HTTPException, AttributeError):
            return False

    async def warn_late(self, guild, li, member):
        """Пришёл на собрание позже: один раз — коротко в чат войса; писать нельзя — голосом, не чаще раза в минуту."""
        ch = guild.get_channel(li.channel_id)
        if await self.warn(ch, f"🔴 {member.mention}, идёт запись протокола: всё, что здесь говорят, расшифровывается.",
                           allowed_mentions=discord.AllowedMentions(users=[member], everyone=False, roles=False)):
            return
        if time.monotonic() - self.late_said.get(guild.id, float("-inf")) > 60:
            self.late_said[guild.id] = time.monotonic()
            await self.say(guild, self.REC_AGAIN)

    NO_MINUTES = "Протокол сейчас не ведётся."

    async def minutes_stop(self, guild, by):
        li = self.listeners.get(guild.id)
        name = getattr(by, "display_name", str(by))
        if not li or li.minutes is None:
            rows, starting = self.resumable(guild), guild.id in self.meet_starting
            task = self.end_broken(guild, rows, "выключил " + name) if rows else None  # запись прервалась, вернуться не успел
            if starting:
                await self.stop(guild, "выключил " + name, by_hand=True)
            if not task:
                return "📝 Хорошо, запись не включаю." if starting else self.NO_MINUTES
            return await self.report_soon(task, li)
        self.meet_pause(guild, li.channel_id)  # выключили руками — сам заново не включаю, пока собрание не разойдётся
        auto = li.auto_meeting
        if auto:
            li.stop()  # собрание кончилось — звук больше не принимаем
        task = self.close_minutes(guild, li, name)
        if auto:
            self.bot.spawn(self.stop(guild, "выключил " + name))
        return await self.report_soon(task, li)

    @staticmethod
    async def report_soon(task, li=None):
        """Голосом просят изнутри слушателя — там не ждём; остальным отвечаем, как только отчёт готов."""
        if not li or not li.inside():
            await asyncio.wait([task], timeout=ANSWER_SEC)
            if task.done():
                return task.result()
        return "📝 Заканчиваю протокол: дораспознаю последние фразы — отчёт придёт в ЛС Главе и в канал совета."

    def is_meet(self, guild, channel_id):
        meet = self.bot.ch(guild, "meeting")
        return bool(meet) and meet.id == channel_id

    def meet_pause(self, guild, channel_id):
        """Запись на «📋 Собрание» закончена по просьбе (или бота упорно выкидывают): сама не вернётся, пока не разойдутся."""
        if self.is_meet(guild, channel_id):
            self.meet_paused.add(guild.id)
            self.bot.db.gset(guild.id, "meet:paused", int(time.time()))

    def meet_free(self, guild, keep_kicks=False):
        if not keep_kicks or guild.id in self.meet_paused:
            self.kicks.pop(guild.id, None)
        if guild.id in self.meet_paused:
            self.meet_paused.discard(guild.id)
            self.bot.db.gdel(guild.id, "meet:paused")

    def end_broken(self, guild, rows, why):
        """Прерванные записи закончить насовсем → задача: дождаться, пока распознается уже сказанное, и разослать отчёт."""
        since = {r["id"]: self.broken.get(r["id"], (None, 0))[0] or time.time() for r in rows}
        for r in rows:
            self.broken[r["id"]] = [since[r["id"]], RETURN_MAX]  # больше не возвращаемся
            self.meet_pause(guild, r["channel_id"])
        self.kicks.pop(guild.id, None)

        async def close():
            said = []
            for mid, ts in since.items():
                for _ in range(TAIL_SEC * 10 + 50):  # прерванная запись дораспознаётся не дольше TAIL_SEC
                    if mid not in self.closing:
                        break
                    await asyncio.sleep(0.1)
                self.broken.pop(mid, None)
                if self.bot.db.one("SELECT 1 FROM meetings WHERE id=? AND status='open'", mid):
                    said.append(await self.finish(guild, mid, why, diag=self.diagnose(guild), ended=ts))
            return "\n".join(said) or "📝 Запись закончена, отчёт уже отправил."
        return self.bot.spawn(close())

    def close_minutes(self, guild, li, why):
        """Закончить запись у слушателя li → задача: дораспознать то, что уже сказано, и разослать отчёт."""
        mid, tail, skipped = li.cut()
        self.closing.add(mid)
        self.broken.pop(mid, None)  # закрываем насовсем — продолжать нечего
        self.kicks.pop(guild.id, None)
        ended = int(time.time())

        async def close():
            try:
                lost = await self.recognise_tail(guild, li, mid, tail)
                return await self.finish(guild, mid, why, skipped + lost, self.diagnose(guild, li), ended)
            finally:
                self.closing.discard(mid)
        return self.bot.spawn(close())

    def pause_minutes(self, guild, li):
        """Связь оборвалась посреди собрания: сказанное дораспознаём, а запись не закрываем — meet_tick её продолжит."""
        mid, tail, skipped = li.cut()
        self.closing.add(mid)
        self.broken.setdefault(mid, [None, 0])[0] = time.time()

        async def save():
            try:
                mins.add_skipped(self.bot.db, mid, skipped + await self.recognise_tail(guild, li, mid, tail))
            finally:
                self.closing.discard(mid)
        return self.bot.spawn(save())

    async def recognise_tail(self, guild, li, mid, tail):
        """Дораспознать конец собрания, не дольше TAIL_SEC → сколько фраз не успели или не смогли."""
        end, lost = time.monotonic() + TAIL_SEC, 0
        while tail and time.monotonic() < end:
            uid, pcm, began = tail[0][2:]
            try:
                li.stats["phrases"] += 1
                text = await asyncio.wait_for(self.transcribe(guild, pcm, wait=True), end - time.monotonic())
            except asyncio.TimeoutError:
                break
            except Exception:  # noqa: BLE001 — одна кривая фраза не должна оставить без отчёта
                log.exception("Протокол: фраза из конца собрания не распознана")
                text = None
            tail.pop(0)
            if text:
                mins.add_line(self.bot.db, mid, guild.id, uid, text, began)
            elif text is None:
                lost += 1
        busy = li.now  # запись закончили, а слушатель работает дальше: дождёмся фразы, которую он сейчас разбирает
        for _ in range(int(max(0, end - time.monotonic()) * 10)):
            if not busy or li.now is not busy or not li.running:
                break
            await asyncio.sleep(0.1)
        return lost + len(tail) + (1 if busy and li.now is busy else 0)

    async def finish(self, guild, mid, why="", skipped=0, diag="", ended=None):
        """Закрыть собрание: расшифровка + черновой отчёт ИИ → в канал совета и в ЛС Главе (и тому, кто включал).
        Отчёт уходит ВСЕГДА — даже если ничего не распознали (тогда с причиной), чтобы запись не пропадала молча."""
        db = self.bot.db
        row = db.one("SELECT * FROM meetings WHERE id=?", mid) if mid else None
        if not row or row["status"] != "open":
            return "Протокол сейчас не ведётся."
        # «done» — только когда отчёт ушёл: перезапустят бота, пока ИИ его пишет, — meet_tick дошлёт
        db.q("UPDATE meetings SET status='closing', ended_at=?, skipped=skipped+? WHERE id=?",
             int(ended or time.time()), int(skipped or 0), mid)
        self.sending.add(mid)
        try:
            row = db.one("SELECT * FROM meetings WHERE id=?", mid)
            return await self._finish(guild, row, why, diag)
        finally:
            self.sending.discard(mid)

    def unsent(self, guild):
        """Собрания, которые закончились, а отчёт по ним так и не ушёл (бота перезапустили на полпути)."""
        return [r for r in self.bot.db.all("SELECT * FROM meetings WHERE guild_id=? AND status='closing' ORDER BY id", guild.id)
                if r["id"] not in self.sending]

    async def resend(self, guild, row, why="бот перезапускался"):
        # список собран заранее: пока писали отчёт по прошлому собранию, этот мог уйти по «/собрание отчёт».
        # Между проверкой и отметкой — никаких await, иначе оба отправят его
        now_row = self.bot.db.one("SELECT * FROM meetings WHERE id=? AND guild_id=?", row["id"], guild.id)
        if not now_row or now_row["status"] != "closing" or row["id"] in self.sending:
            return "Отчёт по этому собранию уже отправлен или отправляется."
        row = now_row
        self.sending.add(row["id"])
        try:
            return await self.close_report(guild, row, why)
        finally:
            self.sending.discard(row["id"])

    async def close_report(self, guild, row, why="", diag=""):
        """Отправить отчёт и отметить, что собрание закончено. Ошибка в самом отчёте повтором не лечится — его можно взять
        командой «/собрание отчёт»; прервали на полпути (CancelledError) — отметки нет, дошлём."""
        try:
            res = await self.deliver(guild, row, why, diag)
        except Exception:  # noqa: BLE001
            log.exception("Протокол собрания %s: отчёт не ушёл", row["id"])
            res = "❌ Отчёт отправить не вышло. Забрать его: `/собрание отчёт`."
        self.bot.db.q("UPDATE meetings SET status='done' WHERE id=?", row["id"])
        return res

    async def _finish(self, guild, row, why, diag):
        db = self.bot.db
        try:
            mins.cleanup(db, self.closing | {li.meeting_id for li in self.listeners.values()})
        except Exception:  # noqa: BLE001
            pass
        vch = guild.get_channel(row["channel_id"]) if row["channel_id"] else None
        try:
            if vch:
                await vch.send("⏹ Запись собрания закончена. Протокол — у руководства.")
        except (discord.HTTPException, AttributeError):
            pass
        return await self.close_report(guild, row, why, diag)

    def diagnose(self, guild, li=None):
        """Почему могло ничего не записаться — для отчёта (по-человечески, без кода)."""
        out = []
        if not self.whisper_key(guild):
            out.append("нет ключа Groq для распознавания (`/ии ключ`)")
        elif not self.left_today(guild):
            out.append(f"кончилось бесплатное распознавание на сегодня (распознано {self.used_today(guild)}, предел Groq — "
                       f"{self.daily_cap(self.whisper_key(guild))} в сутки)")
        fail = self.key_fail.get(self.whisper_key(guild))
        if fail:
            out.append(f"распознавание сбоило: {fail[1] or 'ошибка'}")
        if li is not None:
            st = li.stats
            if not st["packets"]:
                out.append("звук из войса не приходил вообще")
            elif not st["decoded"]:
                out.append(f"звук приходил ({st['packets']} пакетов), но не расшифровался (шифрование Discord, "
                           f"ошибок: {st['dave_fail']})")
            elif not st["phrases"]:
                out.append("звук был, но фраз не набралось (тихо или микрофоны молчали)")
            else:
                out.append(f"фраз отправлено на распознавание: {st['phrases']}, последнее услышанное: "
                           f"«{st['heard'] or '—'}»")
        return "; ".join(out)

    async def deliver(self, guild, row, why="", diag="", only=None):
        """Собрать отчёт по собранию из базы и разослать. only — только этому человеку (повтор по кнопке)."""
        db, mid = self.bot.db, row["id"]
        rows = mins.lines(db, mid)
        ended = row["ended_at"] or int(time.time())

        def name(uid):
            m = guild.get_member(uid)
            return m.display_name if m else f"id{uid}"

        head = mins.header(row, name, ended)
        raw = mins.transcript(rows, name)
        text = None
        if rows:
            ai = self.bot.ai_for(guild)
            try:
                budget = 60000 if getattr(ai, "is_claude", False) else 14000
                text = await mins.report(ai, self.bot.family(guild).get("name", ""), raw, budget=budget)
            except Exception as e:  # noqa: BLE001
                log.info("Протокол: ИИ не ответил — %s", e)
            body = text or "ИИ недоступен — полная расшифровка в файле."
        else:
            body = ("😶 Запись шла, но распознать ничего не удалось — расшифровка пустая."
                    + (f"\nПохоже, причина: {diag}." if diag else ""))
        if row["skipped"]:
            body += (f"\n\n⚠️ Не распознано фрагментов речи: {row['skipped']} (лимит распознавания или сбой) — "
                     "в расшифровке могут быть пропуски.")
        footer = f"{head.splitlines()[0]} · фраз: {len(rows)}" + (f" · закрыл: {why}" if why else "")
        full = f"{head}\n\n{raw}\n"
        rep = f"ЧЕРНОВОЙ ОТЧЁТ\n{head}\n\n{body}\n"

        def pack():
            e = self.bot.embed("📝 Протокол собрания (черновик)", body[:4000], config.GOLD, guild)
            e.set_footer(text=footer[:2000])
            files = [discord.File(io.BytesIO(rep.encode("utf-8")), filename="отчёт.txt")]
            if rows:
                files.append(discord.File(io.BytesIO(full.encode("utf-8")), filename="расшифровка.txt"))
            return dict(embed=e, files=files)

        sent = []
        if only is None:
            c = self.bot.ch(guild, "council_chat") or self.bot.ch(guild, "botcmd")
            if c:
                try:
                    await c.send(**pack())
                    sent.append(c.mention)
                except discord.HTTPException as e:
                    log.warning("Протокол собрания %s: в канал совета не ушёл — %s", mid, e)
            targets = {}
            leader = self.bot.role(guild, "leader")
            for m in [guild.owner, guild.get_member(row["started_by"] or 0) if not row["auto"] else None,
                      *(leader.members if leader else [])]:
                if m and not m.bot:
                    targets[m.id] = m
        else:
            targets = {only.id: only}
        dm = 0
        for m in targets.values():
            try:
                await m.send(**pack())
                dm += 1
            except discord.HTTPException:
                pass
        if dm:
            sent.append(f"ЛС ({dm})")
        if not sent:
            log.error("Протокол собрания %s: некуда отправить (нет канала совета, ЛС закрыты)", mid)
            return "❌ Протокол готов, но отправить некуда: нет канала совета и закрыты ЛС."
        return f"📝 Протокол ({len(rows)} фраз) — " + ", ".join(sent) + "."

    async def last_report(self, guild, member):
        """/собрание отчёт: закрыть «зависшую» запись (бот ушёл, а отчёт не ушёл) или прислать последний отчёт ещё раз."""
        li = self.listeners.get(guild.id)
        live = li.meeting_id if li and li.minutes is not None else None
        still = [r for r in self.bot.db.all("SELECT * FROM meetings WHERE guild_id=? AND status='open'", guild.id)
                 if r["id"] != live]
        stuck = [r for r in still if r["id"] not in self.closing]
        if stuck:
            res = [await self.finish(guild, r["id"], "закрыл вручную " + member.display_name, diag=self.diagnose(guild))
                   for r in stuck]
            return "\n".join(res)
        if lost := self.unsent(guild):
            return "\n".join([await self.resend(guild, r) for r in lost])
        if self.bot.db.one("SELECT 1 FROM meetings WHERE guild_id=? AND status='closing'", guild.id):
            return "⏳ Отчёт по собранию как раз пишется — придёт через пару минут."
        if still:
            return "⏳ Дораспознаю последние фразы собрания — отчёт придёт через пару минут, как обычно."
        row = self.bot.db.one("SELECT * FROM meetings WHERE guild_id=? AND status='done' ORDER BY id DESC LIMIT 1",
                              guild.id)
        if not row:
            return ("Записей собраний ещё не было." if not live else
                    f"Запись идёт сейчас в <#{li.channel_id}> — отчёт придёт, когда собрание закончится.")
        return await self.deliver(guild, row, only=member)

    # ---------- «📋 Собрание»: запись включается и выключается сама ----------
    def meeting_state(self, guild):
        """(канал собрания, люди в нём, совет среди них) или None, если авто-запись не нужна."""
        bot = self.bot
        ch = bot.ch(guild, "meeting")
        if not ch or not bot.is_family(guild) or not bot.feature(guild, "voice:minutes"):
            return None
        humans = [m for m in ch.members if not m.bot]
        return ch, humans, [m for m in humans if bot.has(m, config.LEAD)]

    def schedule_check(self, guild, delay=15):
        if guild.id in self.meet_checking:
            return
        self.meet_checking.add(guild.id)
        self.bot.spawn(self.meeting_check(guild, delay))

    async def meeting_check(self, guild, delay=15):
        try:
            await asyncio.sleep(delay)
            await self._meeting_check(guild)
        finally:
            self.meet_checking.discard(guild.id)

    async def _meeting_check(self, guild):
        if guild.id in self.meet_starting:
            return  # запись как раз включается — не перебиваем предупреждение; дальше проверит meet_loop
        li = self.listeners.get(guild.id)
        rec = li if li and li.minutes is not None else None
        if rec:  # идёт запись: закончилась ли встреча?
            def where():  # собрание — всегда его войс (бот мог на секунду уйти объявить сбор в другой)
                meet = self.bot.ch(guild, "meeting") if rec.auto_meeting else None
                return meet or guild.get_channel(rec.channel_id)
            ch = where()
            humans = [m for m in getattr(ch, "members", []) if not m.bot]
            council = [m for m in humans if self.bot.has(m, config.LEAD)]
            if humans and (council or not rec.auto_meeting):
                return
            await asyncio.sleep(MEET_GRACE)  # вдруг вышли на минуту
            if self.listeners.get(guild.id) is not rec or rec.minutes is None:
                return
            ch = where()
            humans = [m for m in getattr(ch, "members", []) if not m.bot]
            council = [m for m in humans if self.bot.has(m, config.LEAD)]
            if humans and (council or not rec.auto_meeting):
                return
            await self.stop(guild, "собрание закончилось" if rec.auto_meeting else "все вышли из войса")
            return
        st = self.meeting_state(guild)
        if not st:
            return
        ch, humans, council = st
        if len(humans) < 2:
            self.meet_free(guild)
        if len(humans) < 2 or not council or guild.id in self.asking or guild.id in self.meet_paused:
            return
        if self.orphans(guild):
            return await self.meet_tick(guild)  # прерванная запись продолжается, а не начинается вторая
        failed, n = self.meet_fail.get(guild.id, (0, 0))
        if time.time() - failed < min(600, 60 * n):  # не вышло — повторяем через минуту, дальше реже
            return
        if li:  # Швейцар слушал команды в другом войсе — собрание важнее
            await self.stop(guild, "началось собрание — ушёл его записывать")
        res = await self.minutes_start(guild, council[0], auto=True)
        li = self.listeners.get(guild.id)
        if li and li.minutes is not None:
            self.meet_fail.pop(guild.id, None)
            return
        if guild.id in self.meet_paused or guild.id in self.meet_starting:
            return  # попросили не писать — или запись в этот же миг включают командой
        self.meet_fail[guild.id] = (time.time(), n + 1)
        log.warning("Собрание: не включил запись — %s", res)
        if not n:  # об этом — один раз, дальше молча пробуем ещё
            await self.warn(ch, f"⚠️ Не смог включить запись собрания: {res}\nПопробую ещё раз сам.")

    @tasks.loop(minutes=1)
    @guarded
    async def meet_loop(self):
        """Собрание идёт, а записи нет: голосовой модуль ещё поднимался, оборвалась связь, перезапустился бот."""
        for g in list(self.bot.home_guilds):
            try:
                await self.meet_tick(g)
            except Exception:  # noqa: BLE001 — одна семья не мешает остальным
                log.exception("Собрание: проверка записи")

    @meet_loop.before_loop
    async def _meet_wait(self):
        await self.bot.wait_until_ready()
        await asyncio.sleep(30)  # голосовой модуль поднимается не сразу

    def orphans(self, guild):
        """Записи, которые не закончены, но никто их сейчас не ведёт (те, что закрываем сами, — не в счёт)."""
        li = self.listeners.get(guild.id)
        live = li.meeting_id if li and li.minutes is not None else None
        return [r for r in self.bot.db.all("SELECT * FROM meetings WHERE guild_id=? AND status='open' ORDER BY id", guild.id)
                if r["id"] != live and (r["id"] not in self.closing or r["id"] in self.broken)]

    def resumable(self, guild):
        """Прерванные записи, к которым бот ещё собирается вернуться."""
        return [r for r in self.orphans(guild) if self.broken.get(r["id"], (None, 0))[1] < RETURN_MAX]

    async def meet_tick(self, guild):
        """Продолжить прерванные записи (или закрыть с отчётом, если люди разошлись) и включить запись, если собрание есть."""
        def recording():
            li = self.listeners.get(guild.id)
            return li if li and li.minutes is not None else None
        for row in self.unsent(guild):
            await self.resend(guild, row)
        if guild.id in self.meet_starting:
            return
        for row in self.orphans(guild):
            mid = row["id"]
            state = self.broken.setdefault(mid, [None, 0])  # нет отметки — запись осталась от прошлого запуска бота
            state[0] = state[0] or time.time()
            ch = guild.get_channel(row["channel_id"]) if row["channel_id"] else None
            humans = [m for m in getattr(ch, "members", []) if not m.bot]
            council = [m for m in humans if self.bot.has(m, config.LEAD)]
            wanted = council and self.bot.feature(guild, "voice:minutes") if row["auto"] else humans
            paused = guild.id in self.meet_paused and self.is_meet(guild, row["channel_id"])
            if wanted and not recording() and not paused \
                    and state[1] < RETURN_MAX and time.time() - state[0] < RESUME_SEC:
                if guild.id in self.asking:
                    continue
                if guild.id in self.listeners:  # слушал команды в другом войсе — собрание важнее
                    await self.stop(guild, "продолжаю запись собрания")
                res = await self.minutes_start(guild, (council or humans)[0], auto=bool(row["auto"]), resume=mid)
                if (li := recording()) and li.meeting_id == mid:
                    state[:] = [None, state[1] + 1]
                else:
                    log.warning("Собрание: запись пока не продолжил — %s", res)
                continue
            if mid in self.closing:
                continue  # конец ещё дораспознаётся — отчёт в следующий раз
            self.broken.pop(mid, None)
            await self.finish(guild, mid, "запись прервалась", diag=self.diagnose(guild))
        st = None if recording() else self.meeting_state(guild)
        if st and len(st[1]) < 2:
            self.meet_free(guild)
        if st and len(st[1]) >= 2 and st[2] and guild.id not in self.meet_paused:
            self.schedule_check(guild)

    async def stop(self, guild, why="", lost=False, by_hand=False, kicked=False):
        """lost — не выключили, а оборвалась связь или выкинули (kicked): запись собрания продолжим, если люди на месте.
        by_hand — попросили выйти или увели: запись собрания закончена и сама не вернётся, пока люди не разойдутся."""
        starting = self.meet_starting.get(guild.id)
        ended = self.resumable(guild) if by_hand else []
        if ended:
            self.end_broken(guild, ended, why)
        if by_hand and starting:
            self.meet_starting[guild.id] = 0
            self.meet_pause(guild, starting)
        li = self.listeners.pop(guild.id, None)
        music = self.bot.get_cog("Music")
        if music:
            music.hold.pop(guild.id, None)
        if li:
            self.show_mic(guild)
            if by_hand and music and music.player(guild).current:
                self.deaf.add(guild.id)  # со следующей песней сам не включится
        if not li:
            vc = music.vc(guild) if music else None
            if vc and (not vc.is_connected() or not music.player(guild).current):  # сидит без дела — выходим
                try:
                    await vc.disconnect(force=True)
                except Exception:
                    pass
                return "🚪 Вышел из войса."
            return "🔇 Запись собрания закончил, сам не вернусь." if ended or starting and by_hand else "Я и так не слушаю."
        li.stop()
        self.unsign(guild, li)
        rec = li.minutes is not None and li.meeting_id
        if kicked and (rec or starting):
            self.kicks[guild.id] = self.kicks.get(guild.id, 0) + 1
        if lost and rec and not kicked and li.rec_at and time.monotonic() - li.rec_at > RESUME_SEC:
            self.broken[rec] = [None, 0]  # долго писали спокойно: редкие обрывы связи возвратов не тратят
        enough = lost and (self.kicks.get(guild.id, 0) >= RETURN_MAX or self.broken.get(rec or 0, (None, 0))[1] >= RETURN_MAX)
        if (rec or starting) and (by_hand or enough):
            self.meet_pause(guild, li.channel_id)
        if rec:
            ch = guild.get_channel(li.channel_id)
            if lost and not enough and any(not m.bot for m in getattr(ch, "members", [])):
                self.pause_minutes(guild, li)
            else:
                self.close_minutes(guild, li, why)  # протокол не теряем, как бы ни ушли
        owner = guild.get_member(li.owner)
        if owner and why and not why.startswith("выключил"):
            await li.private(owner, content=f"🔇 Перестал слушать — {why}.")
        vc = music.vc(guild) if music else None
        if vc and (not vc.is_connected() or not music.player(guild).current):
            try:
                await vc.disconnect(force=True)
            except Exception:
                pass
        return "🔇 Перестал слушать."

    async def kicked(self, guild, li):
        """Бот пропал из войса. Даём 8 секунд на переподключение (Discord иногда сам перекидывает на другой сервер);
        не вернулся — выключаем прослушивание и убираем зависшее соединение."""
        await asyncio.sleep(KICK_SEC)
        if self.listeners.get(guild.id) is not li:
            return
        me = guild.me
        if me and me.voice and me.voice.channel:
            return
        await self.stop(guild, "меня отключили от голосового канала", lost=True, kicked=True)

    async def return_back(self, guild, li):
        """Бота увели с места — объявление или кто-то перенёс. Дожидаемся конца фразы и возвращаемся. Не вышло или
        уводят раз за разом — честно заканчиваем (протокол закрывается с отчётом), а не слушаем чужой войс."""
        if li.returning:
            return
        li.returning = True
        try:
            await asyncio.sleep(RETURN_WAIT)
            music = self.bot.get_cog("Music")
            if not music:
                return
            async with music.locks.setdefault(guild.id, asyncio.Lock()):
                def away():
                    vc = music.vc(guild)
                    return bool(vc and vc.channel and vc.channel.id != li.channel_id)
                if self.listeners.get(guild.id) is not li or not away():
                    return
                li.returns += 1
                dch = music.dn.get_channel(li.channel_id)
                if dch and li.returns <= RETURN_MAX:
                    await music.back(guild, dch)
                if not away():
                    return
        finally:
            li.returning = False
        await self.stop(guild, "меня увели в другой войс, вернуться не вышло",
                        by_hand=li.minutes is not None or guild.id in self.meet_starting)

    async def follow(self, guild, li, channel):
        music = self.bot.get_cog("Music")
        vc = music.vc(guild) if music else None
        if not vc or (vc.channel and vc.channel.id == channel.id):
            return
        p = music.player(guild)
        if (vc.is_playing() and p.current or p.starting) and music.humans(guild, vc.channel.id):
            return  # в старом канале люди слушают музыку — не уводим её
        lock = music.locks.setdefault(guild.id, asyncio.Lock())
        async with lock:  # не дёргаем соединение посреди фразы
            try:
                dch = music.dn.get_channel(channel.id)
                if dch:
                    music.hold[guild.id] = channel.id
                    await vc.move_to(dch)
                    li.reset(channel.id)
            except Exception as e:
                log.warning("Голосовой Швейцар: не смог перейти за хозяином: %s", e)

    @commands.Cog.listener()
    async def on_voice_state_update(self, member, before, after):
        g = member.guild
        if before.channel != after.channel and not member.bot:
            meet = self.bot.ch(g, "meeting")
            li = self.listeners.get(g.id)
            ids = {getattr(meet, "id", 0), li.channel_id if li and li.minutes is not None else 0} - {0}
            if {getattr(before.channel, "id", 0), getattr(after.channel, "id", 0)} & ids:
                self.schedule_check(g)
        li = self.listeners.get(member.guild.id)
        if not li:
            return
        if li.minutes is not None and li.meeting_id and after.channel and after.channel.id == li.channel_id \
                and not member.bot:
            mins.add_people(self.bot.db, li.meeting_id, [member.id])  # кто был на собрании — в отчёт
            if member.id not in li.warned:
                li.warned.add(member.id)
                self.bot.spawn(self.warn_late(g, li, member))
        if member.id == self.bot.user.id:
            if before.channel and not after.channel:
                self.bot.spawn(self.kicked(g, li))  # отключили вручную или оборвалась связь
                return
            if after.channel and before.channel != after.channel:
                music = self.bot.get_cog("Music")
                lock = music.locks.get(g.id) if music else None
                if li.minutes is not None or (lock and lock.locked()):
                    # идёт запись собрания или бот отошёл сделать объявление: место слушателя прежнее
                    if after.channel.id != li.channel_id:
                        self.bot.spawn(self.return_back(g, li))
                    return
                li.reset(after.channel.id)  # бота перенесли (или он перешёл сам) — слушаем в новом канале
                if music:
                    music.hold[g.id] = after.channel.id
            return
        if member.bot:
            return
        if li.minutes is not None:
            return  # протокол: не здороваемся, за хозяином не ходим; конец собрания ловит meeting_check
        if li.auto:  # слушаем вместе с музыкой: не здороваемся и ни за кем не ходим; ушёл тот, кто её включил, — слушаем остальных
            here = [m for m in getattr(g.get_channel(li.channel_id), "members", []) if not m.bot]
            if here and all(m.id != li.owner for m in here):
                li.owner = here[0].id
            return
        if after.channel and after.channel.id == li.channel_id and before.channel != after.channel \
                and member.id != li.owner:
            persona = self.bot.get_cog("Persona")
            if persona:
                self.bot.spawn(persona.greet(g, member))  # иногда встречаем входящих личной фразой
        if member.id == li.owner and after.channel and before.channel != after.channel \
                and after.channel.id != li.channel_id:
            afk = self.bot.ch(g, "afk")
            if not (afk and after.channel.id == afk.id):
                await self.follow(g, li, after.channel)  # хозяин перешёл в другой войс — идём за ним
                return
        ch = member.guild.get_channel(li.channel_id)
        if ch and not [m for m in ch.members if m.id == li.owner]:
            await self.stop(member.guild, "тот, кто меня звал, ушёл из канала")

    @app_commands.command(name="швейцар", description="Швейцар заходит в твой войс и слушает голосовые команды (вкл/выкл)")
    async def jarvis_cmd(self, inter: discord.Interaction):
        await self.switch(inter)

    async def switch(self, inter, button=False):
        """Включить или выключить слушателя в войсе человека: /швейцар и кнопка 🎙 на панели музыки (button)."""
        if not self.bot.has(inter.user, config.FAMILY_PLUS):
            return await inter.response.send_message("⛔ Швейцар разговаривает только с семьёй и друзьями семьи.",
                                                      ephemeral=True)
        li, music = self.listeners.get(inter.guild.id), self.bot.get_cog("Music")
        if button and self.meet_starting.get(inter.guild.id):
            return await inter.response.send_message("🔴 Я как раз включаю запись собрания — команды музыки подождут.", ephemeral=True)
        if li and li.minutes is not None and button:
            return await inter.response.send_message("🔴 Сейчас я записываю собрание — закончить запись можно командой `/собрание запись`.", ephemeral=True)
        free = li and li.auto and music and music.may_steer(inter.guild, inter.user)  # включился сам — распоряжаются те, кто слушает музыку
        if li and li.owner != inter.user.id and not free and not self.bot.has(inter.user, self.users_roles):
            # занят другим: забрать или выключить его может только тот, у кого есть права помощника
            return await inter.response.send_message(f"⛔ Швейцар сейчас занят — его позвал <@{li.owner}>.",
                                                     ephemeral=True)
        await inter.response.defer(ephemeral=True)
        if li and not (li.auto and not button):
            msg = await self.stop(inter.guild, "выключил " + inter.user.display_name, by_hand=True)
        else:  # /швейцар, пока слушаем вместе с музыкой, — позвали уже по-настоящему: останемся и без неё
            quiet = bool(music and music.sounding(inter.guild))
            msg = await self.start(inter.guild, inter.user, inter, quiet=quiet)
            if msg.startswith("🎙"):
                msg += ("\nПока слушаю, фразы всех, кто говорит в этом войсе, распознаёт сервис Groq. Ни звук, ни текст я не "
                        "сохраняю. Предупреди остальных." if not self.ears.ready else
                        "\nРазговоры вокруг никуда не уходят: имя и простые команды узнаю сам, а сервис Groq слышит только фразы, где меня позвали "
                        "(откажет мой слух — фразы всех, как раньше).\n"
                        "Пока играет музыка, эту кнопку можно не нажимать: команды слушаю и так.")
        await inter.followup.send(msg, ephemeral=True)

    @app_commands.default_permissions(manage_guild=True)  # служебное: видно только админам
    @app_commands.command(name="швейцар-статус", description="Диагностика голосового режима (приём звука)")
    async def jarvis_status(self, inter: discord.Interaction):
        if not self.bot.has(inter.user, self.users_roles):  # в статусе видно последнюю услышанную фразу
            return await inter.response.send_message("⛔ Только для руководства и старшего состава.", ephemeral=True)
        li = self.listeners.get(inter.guild.id)
        if not li:
            return await inter.response.send_message(f"Сейчас не слушаю.\n{self.left_text(inter.guild)}", ephemeral=True)
        vc = li.vc()
        sess = getattr(getattr(vc, "dave", None), "_session", None)
        st = li.stats
        await inter.response.send_message(
            f"Пакетов получено: **{st['packets']}** · голосовых: **{st['rtp_ok']}** · без владельца: "
            f"**{st['unknown']}** · декодировано: **{st['decoded']}** · ошибок DAVE: **{st['dave_fail']}** · "
            f"фраз в распознавание: **{st['phrases']}**\nПоследнее услышанное: «{st['heard'] or '—'}»\n"
            f"Сигналы Discord: {dict(sorted(st['ops'].items(), key=lambda x: str(x[0])))} · "
            f"Опознано по ключу: {len(li.ssrc_dec)} · Знаю голоса: {len(li.users)} · DAVE-группа: {'да' if sess and sess.has_established_group() else 'нет'} · "
            f"режим: `{getattr(vc, 'mode', '?')}`\n"
            f"{self.left_text(inter.guild)}"
            + (f"\n⚠️ Распознавание сбоит: {fail[1]} (с <t:{int(fail[0])}:R>)" if (fail := self.key_fail.get(self.whisper_key(inter.guild)))
               else ""),
            ephemeral=True)


async def setup(bot):
    bot.add_dynamic_items(HowToButton)
    await bot.add_cog(Jarvis(bot))
