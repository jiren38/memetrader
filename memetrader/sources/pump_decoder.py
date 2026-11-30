"""Decodifica degli eventi Anchor emessi dal programma pump.fun nei log ("Program data: <base64>").

Layout dall'IDL pubblico pump-fun/pump-public-docs. Si leggono solo i campi iniziali
stabili; i campi aggiunti in coda dagli aggiornamenti del programma vengono ignorati.
"""
from __future__ import annotations

import base64
import hashlib
import struct

from ..util.b58 import b58encode


def _disc(name: str) -> bytes:
    return hashlib.sha256(f"event:{name}".encode()).digest()[:8]


TRADE_DISC = _disc("TradeEvent")        # bddb7fd34ee661ee
CREATE_DISC = _disc("CreateEvent")      # 1b72a94ddeeb6376
COMPLETE_DISC = _disc("CompleteEvent")  # 5f72619cd42e9808


class _R:
    def __init__(self, b: bytes, off: int = 8):
        self.b, self.o = b, off

    def take(self, n):
        if self.o + n > len(self.b):
            raise ValueError("dati troppo corti")
        v = self.b[self.o:self.o + n]
        self.o += n
        return v

    def u64(self):
        return struct.unpack("<Q", self.take(8))[0]

    def i64(self):
        return struct.unpack("<q", self.take(8))[0]

    def u8(self):
        return self.take(1)[0]

    def pk(self):
        return b58encode(self.take(32))

    def string(self):
        (n,) = struct.unpack("<I", self.take(4))
        if n > 2000:
            raise ValueError("stringa non valida")
        return self.take(n).decode("utf-8", "replace")

    def remaining(self):
        return len(self.b) - self.o


def decode_trade(raw: bytes) -> dict:
    r = _R(raw)
    d = {
        "mint": r.pk(), "sol_amount": r.u64(), "token_amount": r.u64(), "is_buy": bool(r.u8()),
        "user": r.pk(), "timestamp": r.i64(), "vsol": r.u64(), "vtok": r.u64(), "rsol": r.u64(), "rtok": r.u64(),
    }
    if r.remaining() >= 32 + 8 + 8 + 32:
        r.pk(); r.u64(); r.u64()
        d["creator"] = r.pk()
    return d


def decode_create(raw: bytes) -> dict:
    r = _R(raw)
    d = {"name": r.string(), "symbol": r.string(), "uri": r.string(), "mint": r.pk(),
         "bonding_curve": r.pk(), "user": r.pk()}
    if r.remaining() >= 32 + 8:
        d["creator"] = r.pk()
        d["timestamp"] = r.i64()
    if r.remaining() >= 16:
        d["vtok"] = r.u64()
        d["vsol"] = r.u64()
    return d


def decode_complete(raw: bytes) -> dict:
    r = _R(raw)
    user = r.pk()
    return {"user": user, "mint": r.pk()}


def parse_logs(logs: list[str]) -> list[tuple[str, dict]]:
    out = []
    for line in logs:
        if not line.startswith("Program data: "):
            continue
        try:
            raw = base64.b64decode(line[14:].strip())
        except Exception:
            continue
        disc = raw[:8]
        try:
            if disc == TRADE_DISC:
                out.append(("trade", decode_trade(raw)))
            elif disc == CREATE_DISC:
                out.append(("create", decode_create(raw)))
            elif disc == COMPLETE_DISC:
                out.append(("complete", decode_complete(raw)))
        except ValueError:
            continue
    return out


# --- encoder usati SOLO dai test per costruire eventi sintetici ---
def _pkb(s: str) -> bytes:
    from ..util.b58 import b58decode
    b = b58decode(s)
    return b.rjust(32, b"\0")


def encode_trade(mint, sol_amount, token_amount, is_buy, user, ts, vsol, vtok, rsol, rtok, creator=None) -> bytes:
    b = TRADE_DISC + _pkb(mint) + struct.pack("<QQB", sol_amount, token_amount, int(is_buy)) + _pkb(user) + \
        struct.pack("<qQQQQ", ts, vsol, vtok, rsol, rtok)
    if creator:
        b += b"\x01" * 32 + struct.pack("<QQ", 95, 0) + _pkb(creator) + struct.pack("<QQ", 30, 0)
    return b


def encode_create(name, symbol, uri, mint, curve_pk, user, ts=0, vtok=None, vsol=None) -> bytes:
    def st(s):
        e = s.encode()
        return struct.pack("<I", len(e)) + e
    b = CREATE_DISC + st(name) + st(symbol) + st(uri) + _pkb(mint) + _pkb(curve_pk) + _pkb(user) + _pkb(user) + \
        struct.pack("<q", ts)
    if vtok is not None:
        b += struct.pack("<QQ", vtok, vsol)
    return b
