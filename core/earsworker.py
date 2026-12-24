# -*- coding: utf-8 -*-
"""Помощник слуха: отдельный процесс с библиотекой Vosk (хозяин — core/localears). Упал или съел память — бот работает дальше.

Запуск: python earsworker.py <libvosk> <папка модели>
Вход: кадр — длина слов и длина звука (u32, u32), слова (JSON; null — свободная речь, без словаря), звук 16 кГц моно 16 бит.
Выход: строка JSON {"text", "rest" — сколько секунд речи не объяснено словами словаря, "miss" — слова, которых модель не знает, "cpu", "sec"}.
Вход закрыли или IDLE секунд нет работы — выходим, память освобождается. Из библиотек — только стандартные."""
import array
import ctypes
import json
import os
import struct
import sys
import threading
import time

RATE, UNK = 16000, "[unk]"
IDLE = 1200      # столько без работы — и выходим
CHUNK = 6400     # 0,2 с звука: между кусками отдыхаем, чтобы на слабом процессоре не заикалась музыка
REST = 0.6       # доля отдыха от времени счёта


def polite():
    """Уступать процессор боту и музыке; не хватит памяти — пусть система закроет нас, а не бота."""
    try:
        os.nice(10)
    except (AttributeError, OSError):
        pass
    try:
        with open("/proc/self/oom_score_adj", "w", encoding="ascii") as f:
            f.write("900")
    except OSError:
        pass


def unexplained(pcm, words, base=0.0):
    """Сколько секунд речи не накрыто узнанными словами: «включи песню» + 0,8 с чего-то ещё — это «включи песню Батарейка».
    Тишину и ровный шум за речь не считаем. base — сколько звука распознаватель получил до этой фразы: время слов он ведёт с начала."""
    s, n = array.array("h"), 480  # кусочки по 30 мс
    s.frombytes(pcm[: len(pcm) // 2 * 2])
    loud = [(sum(x * x for x in s[i:i + n:6]) / (n // 6)) ** 0.5 for i in range(0, len(s) - n + 1, n)]
    if not loud:
        return 0.0
    rank = sorted(loud)
    low, high = rank[len(rank) // 10], rank[len(rank) * 9 // 10]
    edge = max(120.0, low + 0.3 * (high - low))
    known = [(w["start"] - base - 0.12, w["end"] - base + 0.12) for w in words if w.get("word") != UNK]
    return round(sum(0.03 for k, v in enumerate(loud) if v > edge and not any(a <= k * 0.03 + 0.015 <= b for a, b in known)), 2)


class Vosk:
    def __init__(self, lib, model):
        if hasattr(os, "add_dll_directory"):  # Windows: рядом лежат её собственные библиотеки
            os.add_dll_directory(os.path.dirname(os.path.abspath(lib)))
        x = self.x = ctypes.CDLL(os.path.abspath(lib))
        for name, res, args in (("vosk_set_log_level", None, [ctypes.c_int]), ("vosk_model_new", ctypes.c_void_p, [ctypes.c_char_p]),
                                ("vosk_model_find_word", ctypes.c_int, [ctypes.c_void_p, ctypes.c_char_p]),
                                ("vosk_recognizer_new_grm", ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_float, ctypes.c_char_p]),
                                ("vosk_recognizer_new", ctypes.c_void_p, [ctypes.c_void_p, ctypes.c_float]),
                                ("vosk_recognizer_set_words", None, [ctypes.c_void_p, ctypes.c_int]),
                                ("vosk_recognizer_accept_waveform", ctypes.c_int, [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]),
                                ("vosk_recognizer_final_result", ctypes.c_char_p, [ctypes.c_void_p]),
                                ("vosk_recognizer_free", None, [ctypes.c_void_p])):
            f = getattr(x, name)
            f.restype, f.argtypes = res, args
        x.vosk_set_log_level(-1)
        self.model = x.vosk_model_new(os.path.abspath(model).encode())
        if not self.model:
            raise OSError("модель не открылась")
        self.words, self.rec, self.miss, self.fed, self.any = None, None, [], 0.0, None  # any — распознаватель свободной речи

    def use(self, words):
        if words == self.words:
            return
        if self.rec:
            self.x.vosk_recognizer_free(self.rec)
        self.miss = [w for w in words if self.x.vosk_model_find_word(self.model, w.encode()) < 0]
        known = [w for w in words if w not in self.miss]
        self.rec = self.x.vosk_recognizer_new_grm(self.model, float(RATE), json.dumps([*known, UNK], ensure_ascii=False).encode())
        self.x.vosk_recognizer_set_words(self.rec, 1)
        self.words, self.fed = words, 0.0

    def feed(self, rec, pcm):
        for i in range(0, len(pcm), CHUNK):
            t = time.perf_counter()
            part = pcm[i:i + CHUNK]
            self.x.vosk_recognizer_accept_waveform(rec, part, len(part))
            if i + CHUNK < len(pcm):
                time.sleep((time.perf_counter() - t) * REST)
        return json.loads(self.x.vosk_recognizer_final_result(rec).decode("utf-8", "replace"))

    def free(self, pcm):
        """Всё, что сказано, обычным текстом."""
        self.any = self.any or self.x.vosk_recognizer_new(self.model, float(RATE))
        return self.feed(self.any, pcm).get("text") or ""

    def hear(self, pcm):
        r = self.feed(self.rec, pcm)
        base, self.fed = self.fed, self.fed + len(pcm) / RATE / 2
        return r.get("text") or "", unexplained(pcm, r.get("result") or [], base)


def main():
    polite()
    src, out = sys.stdin.buffer, sys.stdout.buffer
    vosk = Vosk(sys.argv[1], sys.argv[2])
    last = [time.monotonic()]

    def watch():
        while time.monotonic() - last[0] < IDLE:
            time.sleep(5)
        os._exit(0)
    threading.Thread(target=watch, daemon=True).start()
    while True:
        head = src.read(8)
        if len(head) < 8:
            return
        n, m = struct.unpack("<II", head)
        words, pcm = json.loads(src.read(n)), src.read(m)
        if len(pcm) < m:
            return
        last[0], cpu = time.monotonic(), time.process_time()
        if words is None:
            text, rest = vosk.free(pcm), 0
        else:
            vosk.use(words)
            text, rest = vosk.hear(pcm)
        last[0] = time.monotonic()
        out.write(json.dumps({"text": text, "rest": rest, "miss": vosk.miss if words is not None else None, "cpu": round(time.process_time() - cpu, 3), "sec": round(m / RATE / 2, 2)},
                             ensure_ascii=False).encode() + b"\n")
        out.flush()


if __name__ == "__main__":
    main()
