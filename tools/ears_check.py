# -*- coding: utf-8 -*-
"""Проверить слух на месте на этой машине: python tools/ears_check.py папка запись.wav …
Ставит библиотеку и модель в папку тем же кодом, что и бот, и показывает, что услышано, сколько это заняло и сколько памяти."""
import asyncio
import json
import os
import pathlib
import sys
import time
import wave

os.environ.setdefault("DISCORD_TOKEN", "x")
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from core import localears, musicwords  # noqa: E402


def main(home, files):
    e, t = localears.Ears(pathlib.Path(home)), time.time()
    print("установка:", asyncio.run(e.install()), round(time.time() - t, 1), "с", flush=True)
    words = (*musicwords.VOCAB, *musicwords.DECOYS, "швейцар")
    for f in files:
        with wave.open(f) as w:
            pcm = w.readframes(w.getnframes())
        t = time.time()
        text = e.hear(pcm, words)
        print(os.path.basename(f), f"{len(pcm) / 192000:.1f} с звука →", repr(text), "за", round(time.time() - t, 2), "с", flush=True)
    if e.proc and os.path.exists(f"/proc/{e.proc.pid}/status"):
        with open(f"/proc/{e.proc.pid}/status", encoding="ascii") as s:
            print(*[ln.strip() for ln in s if ln.startswith(("VmRSS", "VmHWM"))])
    print(json.dumps(e.state(), ensure_ascii=False))
    e.close()


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2:])
