# -*- coding: utf-8 -*-
"""Скачивание по чужим ссылкам: размер ответа ограничен всегда (считаем распакованные данные, а не то, что шло по сети)."""

CHUNK = 64 * 1024


class TooBig(ValueError):
    """Ответ больше разрешённого; текст — для человека."""


async def read_limited(resp, limit):
    """Тело ответа целиком, но не больше limit байт — иначе TooBig. `resp.content.read(n)` так не умеет: он отдаёт лишь
    то, что уже пришло, и длинный ответ обрывается на первом куске."""
    out = bytearray()
    async for part in resp.content.iter_chunked(CHUNK):
        out += part
        if len(out) > limit:
            resp.close()  # остальное не докачиваем
            raise TooBig(f"ответ больше {max(1, limit // 1_000_000)} МБ — такое не скачиваю")
    return bytes(out)


async def text_limited(resp, limit):
    """То же текстом, в кодировке из заголовка ответа (нет или неизвестна — UTF-8)."""
    raw = await read_limited(resp, limit)
    try:
        return raw.decode(resp.charset or "utf-8", "replace")
    except LookupError:
        return raw.decode("utf-8", "replace")
