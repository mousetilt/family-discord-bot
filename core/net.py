# -*- coding: utf-8 -*-
"""Скачивание по чужим ссылкам: размер ответа ограничен всегда (считаем распакованные данные, а не то, что шло по
сети), а внутренняя сеть хостинга недоступна: адрес проверяется у ссылки, у каждого перенаправления и ещё раз в момент
соединения — подменить DNS между проверкой и запросом нельзя."""
import asyncio
import ipaddress
import socket
from contextlib import asynccontextmanager
from urllib.parse import urljoin, urlsplit

import aiohttp
from aiohttp.abc import AbstractResolver

MAX_HOPS = 5  # перенаправлений на одну ссылку
INSIDE = "это внутренний адрес — такие ссылки не скачиваю"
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


def is_public(ip):
    """Обычный адрес в интернете (не localhost, не 10.x/192.168.x, не метаданные облака, не рассылка)."""
    a = ipaddress.ip_address(str(ip).split("%")[0])
    return a.is_global and not a.is_multicast


async def _lookup(host, port, family=socket.AF_UNSPEC, flags=0):
    infos = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM, family=family, flags=flags)
    return [(i[0], i[4][0]) for i in infos]


async def check_public_url(url):
    """Только http(s) и только внешние адреса, иначе ValueError. Ссылку даёт человек или чужой сайт."""
    try:
        parts = urlsplit(url)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("ссылка записана с ошибкой") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError("нужна обычная ссылка http(s)://…")
    try:
        found = await _lookup(host, port or 443)
    except (OSError, UnicodeError):
        raise ValueError("такой сайт не найден") from None
    if not all(is_public(ip) for _, ip in found):
        raise ValueError(INSIDE)


class PublicResolver(AbstractResolver):
    """DNS для aiohttp: соединяемся только с теми адресами, которые сами только что проверили."""

    async def resolve(self, host, port=0, family=socket.AF_INET):
        found = [(f, ip) for f, ip in await _lookup(host, port, family, socket.AI_ADDRCONFIG) if is_public(ip)]
        if not found:
            raise OSError(INSIDE)
        return [{"hostname": host, "host": ip, "port": port, "family": f, "proto": 0, "flags": socket.AI_NUMERICHOST}
                for f, ip in found]

    async def close(self):
        """Держать нечего: разрешение имён — системное."""


def public_session(**kw):
    """Сессия для чужих ссылок. Имена проверяет PublicResolver; адрес цифрами aiohttp берёт мимо него — поэтому
    ходить через open_public (он проверяет каждую ссылку до запроса)."""
    return aiohttp.ClientSession(connector=aiohttp.TCPConnector(resolver=PublicResolver()), **kw)


@asynccontextmanager
async def open_public(session, url, headers=None, checked=False):
    """GET по чужой ссылке: перенаправления — вручную, каждое с проверкой адреса. headers — функция(ссылка) → заголовки.
    checked — саму ссылку уже проверили (или она наша)."""
    for hop in range(MAX_HOPS + 1):
        if hop or not checked:
            await check_public_url(url)
        async with session.get(url, allow_redirects=False, headers=headers(url) if headers else None) as r:
            where = r.headers.get("Location") if r.status in (301, 302, 303, 307, 308) else None
            if not where:
                yield r
                return
            url = urljoin(url, where).split("#")[0]
    raise ValueError("сайт бесконечно перенаправляет с адреса на адрес")
