"""Pipeline reale (client WS, decoder, motore, server web) contro un server WebSocket LOCALE che
parla il protocollo JSON-RPC di Solana. I dati inviati sono sintetici e servono solo al test."""
import asyncio
import base64
import json
import os
import struct
import sys
import urllib.request

sys.path.insert(0, os.path.dirname(__file__))
from simmarket import FakeRest, SimToken, addr  # noqa: E402

from memetrader.config import AppConfig  # noqa: E402
from memetrader.engine import Engine  # noqa: E402
from memetrader.sources import pump_decoder as pd  # noqa: E402
from memetrader.sources.streams import SolanaPumpLogsSource  # noqa: E402
from memetrader.storage.db import DB  # noqa: E402
from memetrader.util import ws  # noqa: E402
from memetrader.util.clock import Clock  # noqa: E402
from memetrader.web.server import WebServer  # noqa: E402


def notif(logs, slot=1, err=None):
    return json.dumps({"jsonrpc": "2.0", "method": "logsNotification", "params": {"subscription": 7, "result": {
        "context": {"slot": slot}, "value": {"signature": "sig", "err": err, "logs": logs}}}})


class FakeSolanaWS:
    def __init__(self, batches):
        self.batches = batches          # una lista di messaggi per ogni connessione
        self.conn = 0
        self.subscribed = []

    async def handle(self, r, w):
        head = await r.readuntil(b"\r\n\r\n")
        key = [ln.split(":", 1)[1].strip() for ln in head.decode().split("\r\n") if ln.lower().startswith("sec-websocket-key")][0]
        w.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                 f"Sec-WebSocket-Accept: {ws.accept_key(key)}\r\n\r\n").encode())
        _, op, payload = await ws.read_frame(r)   # richiesta di sottoscrizione (mascherata dal client)
        self.subscribed.append(json.loads(payload))
        msgs = self.batches[min(self.conn, len(self.batches) - 1)]
        self.conn += 1
        w.write(ws.encode_frame(0x1, json.dumps({"jsonrpc": "2.0", "result": 7, "id": 1}).encode(), mask=False))
        for m in msgs:
            w.write(ws.encode_frame(0x1, m.encode(), mask=False))
            await w.drain()
            await asyncio.sleep(0.01)
        if self.conn == 1:   # prima connessione: il server chiude -> il client deve riconnettersi
            w.write(ws.encode_frame(0x8, struct.pack("!H", 1001), mask=False))
            await w.drain()
            w.close()
            return
        await asyncio.sleep(30)


def build_batches(clock):
    tk = SimToken("live", clock=clock)
    create = pd.encode_create(tk.symbol, tk.symbol, "", tk.mint, addr("bc"), tk.creator, int(clock.now()),
                              tk.vtok, tk.vsol)
    first, second = [notif(["Program data: " + base64.b64encode(create).decode()])], []
    for i in range(20):
        ev = tk.buy(addr(f"u{i}"), 0.3)
        raw = pd.encode_trade(ev.mint, ev.sol_amount, ev.token_amount, True, ev.user, int(clock.now()), ev.vsol,
                              ev.vtok, ev.rsol, ev.rtok, creator=tk.creator)
        (first if i < 10 else second).append(notif(["Program log: Instruction: Buy",
                                                    "Program data: " + base64.b64encode(raw).decode()], slot=100 + i))
    second.append(notif(["Program data: " + base64.b64encode(raw).decode()], err={"InstructionError": [0, 1]}))
    return tk, [first, second]


def test_ws_pipeline_reconnect_and_dashboard(tmp_path):
    async def go():
        clock = Clock()
        tk, batches = build_batches(clock)
        fake = FakeSolanaWS(batches)
        srv = await asyncio.start_server(fake.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        cfg = AppConfig()
        db = DB(str(tmp_path / "p.db"))
        e = Engine(cfg, clock, db, rest=FakeRest())
        src = SolanaPumpLogsSource(f"ws://127.0.0.1:{port}", e.submit, e.health, clock, on_gap=e.mark_gap)
        task = asyncio.create_task(src.run())
        web = await WebServer(e, cfg, str(tmp_path / "c.json")).start("127.0.0.1", 0)
        wport = web.sockets[0].getsockname()[1]
        e.health.set_sol_price(150)
        e.init_portfolio(150)
        for _ in range(60):
            await asyncio.sleep(0.1)
            e.step()
            if e.counters["trades_seen"] >= 20:
                break

        def get(path):
            with urllib.request.urlopen(f"http://127.0.0.1:{wport}{path}", timeout=5) as r:
                return json.loads(r.read())
        out = {p: await asyncio.to_thread(get, p) for p in
               ("/api/summary", "/api/scanner", "/api/positions", "/api/trades", "/api/analysis", "/api/risk",
                "/api/feed", "/api/settings")}
        html = await asyncio.to_thread(lambda: urllib.request.urlopen(f"http://127.0.0.1:{wport}/").read())
        src.stop()
        task.cancel()
        srv.close()
        web.close()
        return e, fake, src, out, html, tk

    e, fake, src, out, html, tk = asyncio.run(go())
    assert fake.subscribed[0]["method"] == "logsSubscribe"
    assert fake.subscribed[0]["params"][0]["mentions"] == ["6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"]
    assert fake.conn >= 2 and src.h.reconnects >= 1          # riconnessione automatica
    assert e.counters["discovered"] == 1
    assert e.counters["trades_seen"] == 20                   # la tx fallita (err) e' ignorata
    st = e.tokens[tk.mint]
    assert st.n_buys == 20 and st.gap_suspected              # segnalato il possibile buco dati
    assert any("riconnesso" in f["text"] for f in e.feed)
    assert out["/api/summary"]["paper_trading_only"] is True
    assert out["/api/scanner"][0]["mint"] == tk.mint
    assert "risk" in out["/api/settings"] and b"PAPER TRADING" in html


def test_dashboard_login_required_when_password_set(tmp_path):
    import http.client

    async def go():
        cfg = AppConfig()
        cfg.web_password = "Prova123"
        e = Engine(cfg, Clock(), DB(str(tmp_path / "l.db")), rest=FakeRest())
        web = await WebServer(e, cfg, str(tmp_path / "c.json")).start("127.0.0.1", 0)
        port = web.sockets[0].getsockname()[1]

        def req(method, path, body=None, cookie=None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            h = {"Content-Type": "application/x-www-form-urlencoded"} if body else {}
            if cookie:
                h["Cookie"] = cookie
            c.request(method, path, body=body, headers=h)
            r = c.getresponse()
            return r.status, dict(r.getheaders()), r.read()
        out = {}
        out["api_noauth"] = await asyncio.to_thread(req, "GET", "/api/summary")
        out["page_noauth"] = await asyncio.to_thread(req, "GET", "/")
        out["bad"] = await asyncio.to_thread(req, "POST", "/login", "password=sbagliata")
        out["good"] = await asyncio.to_thread(req, "POST", "/login", "password=Prova123")
        cookie = out["good"][1]["Set-Cookie"].split(";")[0]
        out["api_auth"] = await asyncio.to_thread(req, "GET", "/api/summary", None, cookie)
        for _ in range(5):
            await asyncio.to_thread(req, "POST", "/login", "password=x")
        out["locked"] = await asyncio.to_thread(req, "POST", "/login", "password=Prova123")
        web.close()
        # senza password non si puo' esporre la dashboard
        cfg2 = AppConfig()
        try:
            await WebServer(e, cfg2, str(tmp_path / "c.json")).start("0.0.0.0", 0)
            out["exposed"] = True
        except RuntimeError:
            out["exposed"] = False
        return out
    o = asyncio.run(go())
    assert o["api_noauth"][0] == 401
    assert o["page_noauth"][0] == 200 and b"Password" in o["page_noauth"][2]
    assert o["bad"][0] == 401
    assert o["good"][0] == 303
    assert o["api_auth"][0] == 200 and b"paper_trading_only" in o["api_auth"][2]
    assert o["locked"][0] == 429
    assert o["exposed"] is False
