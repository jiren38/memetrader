"""Client WebSocket minimale (RFC 6455) basato solo sulla libreria standard.

Evita dipendenze esterne. Supporta: wss/ws, frame testo/binari, frammentazione,
ping/pong automatici, close. Non negozia la compressione (i server inviano dati in chiaro).
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import os
import ssl
import struct
from urllib.parse import urlparse

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 32 * 1024 * 1024


class WSClosed(Exception):
    pass


def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


def encode_frame(opcode: int, payload: bytes, mask: bool = True, fin: bool = True, mask_key: bytes | None = None) -> bytes:
    head = bytearray([(0x80 if fin else 0) | opcode])
    n = len(payload)
    mbit = 0x80 if mask else 0
    if n < 126:
        head.append(mbit | n)
    elif n < 65536:
        head.append(mbit | 126)
        head += struct.pack("!H", n)
    else:
        head.append(mbit | 127)
        head += struct.pack("!Q", n)
    if mask:
        mk = mask_key if mask_key is not None else os.urandom(4)
        head += mk
        payload = bytes(b ^ mk[i % 4] for i, b in enumerate(payload))
    return bytes(head) + payload


async def read_frame(reader: asyncio.StreamReader):
    b1, b2 = await reader.readexactly(2)
    fin = bool(b1 & 0x80)
    opcode = b1 & 0x0F
    masked = bool(b2 & 0x80)
    n = b2 & 0x7F
    if n == 126:
        (n,) = struct.unpack("!H", await reader.readexactly(2))
    elif n == 127:
        (n,) = struct.unpack("!Q", await reader.readexactly(8))
    if n > MAX_MESSAGE:
        raise WSClosed(f"frame troppo grande: {n}")
    mk = await reader.readexactly(4) if masked else None
    payload = await reader.readexactly(n) if n else b""
    if mk:
        payload = bytes(b ^ mk[i % 4] for i, b in enumerate(payload))
    return fin, opcode, payload


class WSClient:
    def __init__(self, url: str, open_timeout: float = 15.0, ssl_context: ssl.SSLContext | None = None):
        self.url = url
        self.open_timeout = open_timeout
        self.ssl_context = ssl_context
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self._send_lock = asyncio.Lock()
        self.closed = True

    async def connect(self):
        u = urlparse(self.url)
        secure = u.scheme == "wss"
        port = u.port or (443 if secure else 80)
        ctx = None
        if secure:
            ctx = self.ssl_context or ssl.create_default_context()
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(u.hostname, port, ssl=ctx, server_hostname=u.hostname if secure else None,
                                    limit=MAX_MESSAGE),
            self.open_timeout,
        )
        key = base64.b64encode(os.urandom(16)).decode()
        path = (u.path or "/") + (f"?{u.query}" if u.query else "")
        host = u.hostname if (u.port is None) else f"{u.hostname}:{u.port}"
        req = (
            f"GET {path} HTTP/1.1\r\nHost: {host}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
            f"User-Agent: memetrader-paper/1.0\r\n\r\n"
        )
        self.writer.write(req.encode())
        await self.writer.drain()
        head = await asyncio.wait_for(self.reader.readuntil(b"\r\n\r\n"), self.open_timeout)
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise WSClosed(f"handshake fallito: {lines[0]}")
        hdrs = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdrs[k.strip().lower()] = v.strip()
        if hdrs.get("sec-websocket-accept") != accept_key(key):
            raise WSClosed("Sec-WebSocket-Accept non valido")
        self.closed = False
        return self

    async def _send(self, opcode: int, payload: bytes):
        if self.closed or self.writer is None:
            raise WSClosed("connessione chiusa")
        async with self._send_lock:
            self.writer.write(encode_frame(opcode, payload))
            await self.writer.drain()

    async def send_text(self, text: str):
        await self._send(0x1, text.encode())

    async def ping(self, data: bytes = b"hb"):
        await self._send(0x9, data)

    async def recv(self):
        buf = bytearray()
        msg_op = None
        while True:
            if self.reader is None:
                raise WSClosed("non connesso")
            try:
                fin, op, payload = await read_frame(self.reader)
            except (asyncio.IncompleteReadError, ConnectionError) as e:
                self.closed = True
                raise WSClosed(str(e))
            if op == 0x9:      # ping
                await self._send(0xA, payload)
                continue
            if op == 0xA:      # pong
                continue
            if op == 0x8:      # close
                self.closed = True
                try:
                    await self._send_close_reply(payload[:2])
                except Exception:
                    pass
                raise WSClosed("chiusa dal server")
            if op in (0x1, 0x2):
                msg_op = op
                buf = bytearray(payload)
            elif op == 0x0:
                buf += payload
            if len(buf) > MAX_MESSAGE:
                raise WSClosed("messaggio troppo grande")
            if fin and msg_op is not None:
                data = bytes(buf)
                return data.decode("utf-8", "replace") if msg_op == 0x1 else data

    async def _send_close_reply(self, code: bytes):
        if self.writer:
            self.writer.write(encode_frame(0x8, code))
            await self.writer.drain()

    async def close(self):
        if self.writer and not self.closed:
            try:
                self.writer.write(encode_frame(0x8, struct.pack("!H", 1000)))
                await self.writer.drain()
            except Exception:
                pass
        self.closed = True
        if self.writer:
            try:
                self.writer.close()
            except Exception:
                pass
