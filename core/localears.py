# -*- coding: utf-8 -*-
"""Слух без лимитов: простые команды в войсе бот узнаёт сам, ничего никуда не отправляя (библиотека Vosk, бесплатно, работает на хостинге).

Необязательная часть. Нет библиотеки `vosk` или папки с моделью data/models/vosk-ru — ready=False, и всё распознаёт Whisper, как раньше.
Сами ничего не скачиваем. Vosk не пишет текст целиком: ему дают короткий словарь (имя бота и команды), остальное он отмечает как [unk]."""
import array
import json
import logging
import threading

from core import config

try:
    import vosk
except Exception:  # noqa: BLE001 — нет библиотеки или она не для этой системы
    vosk = None

log = logging.getLogger("family-bot.ears")
MODEL = config.BASE_DIR / "data" / "models" / "vosk-ru"
RATE, UNK = 16000, "[unk]"


def mono16k(pcm):
    """48 кГц стерео → 16 кГц моно, 16 бит."""
    s = array.array("h")
    s.frombytes(pcm[: len(pcm) // 12 * 12])
    out = array.array("h", bytes(len(s) // 6 * 2))
    for k, i in enumerate(range(0, len(s), 6)):
        out[k] = (s[i] + s[i + 1] + s[i + 2] + s[i + 3] + s[i + 4] + s[i + 5]) // 6
    return out.tobytes()


class Ears:
    def __init__(self, path=MODEL, lib=None):
        self.path, self.lib = path, vosk if lib is None else lib
        self.model = self.rec = self.words = None
        self.broken = False
        self.lock = threading.Lock()  # распознаватель один, а фразы приходят из разных семей

    @property
    def ready(self):
        return self.lib is not None and not self.broken and self.path.is_dir()

    def hear(self, pcm, words):
        """Фраза (48 кГц, стерео) → текст из слов words, незнакомое — [unk]. Долгое: звать из потока. Сбой — None."""
        words = tuple(sorted(set(words)))
        with self.lock:
            if not self.ready:
                return None
            try:
                if self.model is None:
                    if hasattr(self.lib, "SetLogLevel"):
                        self.lib.SetLogLevel(-1)
                    self.model = self.lib.Model(str(self.path))
                if self.rec is None or self.words != words:
                    self.rec = self.lib.KaldiRecognizer(self.model, RATE, json.dumps([*words, UNK], ensure_ascii=False))
                    self.words = words
                self.rec.AcceptWaveform(mono16k(pcm))
                return str(json.loads(self.rec.FinalResult()).get("text") or "").strip()
            except Exception:  # модель повреждена или не та — больше не пробуем, распознаёт Whisper
                log.exception("Распознавание на месте не работает")
                self.broken, self.model, self.rec = True, None, None
                return None


ears = Ears()
