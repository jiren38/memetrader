"""Sorgenti in tempo reale (WebSocket) con riconnessione automatica e backoff."""
from __future__ import annotations

import asyncio
import json
import logging
import time

from ..config import PUMP_PROGRAM_ID
from ..core.events import CurveComplete, TokenCreated, Trade
from ..util.ws import WSClient, WSClosed
from .pump_decoder import parse_logs

log = logging.getLogger("sources")


class StreamSource:
    name = "stream"
    critical = False

    def __init__(self, url: str, sink, health, clock):
        self.url = url
        self.sink = sink          # callable(event)
        self.health = health
        self.clock = clock
        self.h = health.src(self.name, self.critical)
        self._stop = False
        self.ws: WSClient | None = None

    async def on_open(self, ws: WSClient):
        pass

    async def on_message(self, msg):
        raise NotImplementedError

    async def _pinger(self, ws: WSClient):
        while not ws.closed:
            await asyncio.sleep(20)
            try:
                await ws.ping()
            except Exception:
                return

    async def run(self):
        backoff = 1.0
        while not self._stop:
            ws = WSClient(self.url)
            pinger = None
            try:
                await ws.connect()
                self.ws = ws
                await self.on_open(ws)
                self.h.connected = True
                backoff = 1.0
                log.info("%s connesso", self.name)
                pinger = asyncio.create_task(self._pinger(ws))
                while not self._stop:
                    msg = await ws.recv()
                    t = time.perf_counter()
                    try:
                        await self.on_message(msg)
                        self.h.add_proc(time.perf_counter() - t, time.perf_counter())
                    except Exception as e:  # un messaggio malformato non deve fermare lo stream
                        self.h.errors += 1
                        self.h.last_error = f"parse: {type(e).__name__}: {e}"
            except (WSClosed, OSError, asyncio.TimeoutError, ConnectionError) as e:
                self.h.errors += 1
                self.h.last_error = f"{type(e).__name__}: {e}"
                log.warning("%s disconnesso: %s", self.name, e)
            except asyncio.CancelledError:
                await ws.close()
                raise
            finally:
                self.h.connected = False
                if pinger:
                    pinger.cancel()
                await ws.close()
            if self._stop:
                break
            self.h.reconnects += 1
            self.on_disconnect()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    def on_disconnect(self):
        pass

    def stop(self):
        self._stop = True


class SolanaPumpLogsSource(StreamSource):
    """Fonte primaria: log del programma pump.fun via logsSubscribe (RPC Solana, sola lettura).

    Fornisce creazioni, ogni singolo trade (con riserve aggiornate) e completamento curva.
    """
    name = "solana_pump_logs"
    critical = True

    def __init__(self, url, sink, health, clock, commitment="confirmed", on_gap=None):
        super().__init__(url, sink, health, clock)
        self.commitment = commitment
        self.on_gap = on_gap

    async def on_open(self, ws):
        await ws.send_text(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "logsSubscribe",
            "params": [{"mentions": [PUMP_PROGRAM_ID]}, {"commitment": self.commitment}],
        }))

    def on_disconnect(self):
        if self.on_gap:
            self.on_gap()

    async def on_message(self, msg):
        data = json.loads(msg)
        if data.get("method") != "logsNotification":
            if "error" in data:
                self.h.last_error = f"rpc: {data['error']}"
                self.h.errors += 1
            return
        res = data["params"]["result"]
        val = res["value"]
        slot = res.get("context", {}).get("slot")
        now = self.clock.now()
        if val.get("err") is not None:
            self.health.on_message(self.name)
            return  # transazione fallita: nessun effetto on-chain
        sig = val.get("signature")
        events = parse_logs(val.get("logs") or [])
        block_ts = None
        for kind, d in events:
            if kind == "trade":
                block_ts = d["timestamp"]
                self.sink(Trade(mint=d["mint"], sol_amount=d["sol_amount"], token_amount=d["token_amount"],
                                is_buy=d["is_buy"], user=d["user"], block_ts=d["timestamp"], vsol=d["vsol"],
                                vtok=d["vtok"], rsol=d["rsol"], rtok=d["rtok"], recv_ts=now, slot=slot,
                                signature=sig, creator=d.get("creator")))
            elif kind == "create":
                block_ts = d.get("timestamp") or block_ts
                self.sink(TokenCreated(mint=d["mint"], name=d["name"], symbol=d["symbol"], uri=d["uri"],
                                       creator=d.get("creator") or d["user"], bonding_curve=d["bonding_curve"],
                                       recv_ts=now, slot=slot, signature=sig, source="onchain",
                                       block_ts=d.get("timestamp"), vsol=d.get("vsol"), vtok=d.get("vtok")))
            elif kind == "complete":
                self.sink(CurveComplete(mint=d["mint"], recv_ts=now, slot=slot))
        self.health.on_message(self.name, block_ts)


class PumpPortalNewTokenSource(StreamSource):
    """Discovery ridondante: stream gratuito 'subscribeNewToken' di PumpPortal.

    NON usa lo stream dei trade di PumpPortal (a pagamento e legato a un wallet).
    """
    name = "pumpportal_new_tokens"
    critical = False

    async def on_open(self, ws):
        await ws.send_text(json.dumps({"method": "subscribeNewToken"}))

    async def on_message(self, msg):
        d = json.loads(msg)
        now = self.clock.now()
        if "mint" not in d or d.get("txType") not in (None, "create"):
            self.health.on_message(self.name)
            return
        vsol = d.get("vSolInBondingCurve")
        vtok = d.get("vTokensInBondingCurve")
        self.sink(TokenCreated(
            mint=d["mint"], name=d.get("name", ""), symbol=d.get("symbol", ""), uri=d.get("uri", ""),
            creator=d.get("traderPublicKey", ""), bonding_curve=d.get("bondingCurveKey"), recv_ts=now,
            signature=d.get("signature"), source="pumpportal",
            vsol=int(vsol * 1e9) if isinstance(vsol, (int, float)) else None,
            vtok=int(vtok * 1e6) if isinstance(vtok, (int, float)) else None,
        ))
        self.health.on_message(self.name)
