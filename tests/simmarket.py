"""SOLO PER I TEST: generatore di eventi sintetici che rispetta la matematica della curva.
Non viene mai usato dal sistema in esecuzione."""
from __future__ import annotations

import hashlib

from memetrader.core import curve
from memetrader.core.events import TokenCreated, Trade
from memetrader.util.b58 import b58encode


def addr(seed: str) -> str:
    return b58encode(hashlib.sha256(seed.encode()).digest())


class SimToken:
    def __init__(self, name, creator="creator", clock=None, slot=1000):
        self.mint = addr("mint-" + name)
        self.symbol = name.upper()
        self.creator = addr(creator + name)
        self.vsol, self.vtok = curve.INITIAL_VSOL, curve.INITIAL_VTOK
        self.rsol, self.rtok = 0, curve.INITIAL_RTOK
        self.clock = clock
        self.slot = slot
        self.bal = {}

    def created(self):
        return TokenCreated(mint=self.mint, name=self.symbol, symbol=self.symbol, uri="", creator=self.creator,
                            bonding_curve=addr("bc" + self.mint), recv_ts=self.clock.now(), slot=self.slot,
                            block_ts=self.clock.now())

    def buy(self, user, sol):
        net = int(sol * curve.LAMPORTS)
        out = self.vtok - (self.vsol * self.vtok) // (self.vsol + net)
        out = min(out, self.rtok)
        self.vsol += net
        self.vtok -= out
        self.rsol += net
        self.rtok -= out
        self.bal[user] = self.bal.get(user, 0) + out
        return self._ev(user, net, out, True)

    def sell(self, user, frac=1.0):
        tok = int(self.bal.get(user, 0) * frac)
        if tok <= 0:
            return None
        sol = (self.vsol * tok) // (self.vtok + tok)
        sol = min(sol, self.rsol)
        self.vsol -= sol
        self.vtok += tok
        self.rsol -= sol
        self.rtok += tok
        self.bal[user] -= tok
        return self._ev(user, sol, tok, False)

    def _ev(self, user, sol, tok, is_buy):
        self.slot += 1
        return Trade(mint=self.mint, sol_amount=sol, token_amount=tok, is_buy=is_buy, user=user,
                     block_ts=self.clock.now(), vsol=self.vsol, vtok=self.vtok, rsol=self.rsol, rtok=self.rtok,
                     recv_ts=self.clock.now(), slot=self.slot, creator=self.creator)


class FakeRest:
    def __init__(self, mint_ok=True, freeze=None):
        self.mint_ok = mint_ok
        self.freeze = freeze

    async def mint_check(self, mint):
        return {"ok": self.mint_ok, "mint_authority": None, "freeze_authority": self.freeze,
                "dangerous_extensions": [], "extensions": []}

    async def rugcheck(self, mint):
        return {"ok": True, "danger": [], "warn": []}

    async def dex_token(self, mint):
        return {"ok": True, "indexed": False}

    async def metadata(self, uri):
        return {"ok": False}
