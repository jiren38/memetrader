"""Server HTTP minimale (stdlib asyncio) per la dashboard locale. Ascolta solo su 127.0.0.1 di default."""
from __future__ import annotations

import hmac
import json
import logging
import os
import secrets
import time
from urllib.parse import parse_qs, urlparse

from ..config import save_config, update_config
from . import api

log = logging.getLogger("web")
STATIC = os.path.join(os.path.dirname(__file__), "static")

EDITABLE = {"risk", "exits", "filters", "strategies", "execution", "fees"}

LOGIN_PAGE = """<!DOCTYPE html><html lang="it"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>MemeTrader · Accesso</title>
<style>body{margin:0;min-height:100vh;display:grid;place-items:center;background:#0b0e13;color:#dce3ee;
font:15px system-ui,Segoe UI,Roboto,sans-serif}form{background:#121722;border:1px solid #232c3d;border-radius:12px;
padding:28px;width:min(320px,88vw)}h1{font-size:18px;margin:0 0 4px}p{color:#8592a8;font-size:13px;margin:0 0 18px}
input{width:100%;box-sizing:border-box;padding:11px;border-radius:8px;border:1px solid #232c3d;background:#171e2c;
color:#dce3ee;font-size:16px}button{margin-top:12px;width:100%;padding:11px;border:0;border-radius:8px;background:#5aa7ff;
color:#fff;font-size:16px}.e{color:#ff5d6c;font-size:13px;margin-top:10px}</style></head><body>
<form method="post" action="/login"><h1>MemeTrader</h1><p>Paper trading &middot; accesso riservato</p>
<input type="password" name="password" placeholder="Password" autofocus autocomplete="current-password">
<button>Entra</button>%ERR%</form></body></html>"""


class WebServer:
    def __init__(self, engine, cfg, config_path: str):
        self.engine = engine
        self.cfg = cfg
        self.config_path = config_path
        self.sessions = set(engine.db.kv_get("web_sessions", []) or [])
        self.failures: dict[str, list] = {}

    # ------------------------------------------------------------------ accesso con password
    @property
    def auth_required(self) -> bool:
        return bool(self.cfg.web_password)

    def _authed(self, hdrs) -> bool:
        if not self.auth_required:
            return True
        for part in hdrs.get("cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == "mt_session" and v in self.sessions:
                return True
        return False

    def _login(self, body, ip):
        now = time.time()
        fails = [t for t in self.failures.get(ip, []) if now - t < 900]
        self.failures[ip] = fails
        if len(fails) >= 5:
            return 429, "text/html; charset=utf-8", LOGIN_PAGE.replace(
                "%ERR%", '<div class="e">Troppi tentativi: riprova tra 15 minuti.</div>').encode(), {}
        pw = (parse_qs(body.decode("utf-8", "replace")).get("password") or [""])[0]
        if hmac.compare_digest(pw.encode(), self.cfg.web_password.encode()):
            tok = secrets.token_urlsafe(32)
            self.sessions.add(tok)
            self.engine.db.kv_set("web_sessions", list(self.sessions)[-20:])
            return 303, "text/html", b"", {"Location": "/", "Set-Cookie":
                                           f"mt_session={tok}; Path=/; HttpOnly; SameSite=Strict; Max-Age=2592000"}
        fails.append(now)
        log.warning("login fallito da %s", ip)
        return 401, "text/html; charset=utf-8", LOGIN_PAGE.replace(
            "%ERR%", '<div class="e">Password errata.</div>').encode(), {}

    def routes(self, path):
        e = self.engine
        return {
            "/api/summary": lambda: api.summary(e),
            "/api/scanner": lambda: api.scanner(e),
            "/api/positions": lambda: api.positions(e),
            "/api/trades": lambda: api.trades(e),
            "/api/analysis": lambda: api.analysis(e),
            "/api/risk": lambda: api.risk(e),
            "/api/feed": lambda: list(e.feed)[:150],
            "/api/settings": lambda: {k: v for k, v in self.cfg.to_dict().items() if k in EDITABLE},
        }.get(path)

    async def handle(self, reader, writer):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            hdrs = {ln.split(":", 1)[0].lower(): ln.split(":", 1)[1].strip() for ln in lines[1:] if ":" in ln}
            body = b""
            if int(hdrs.get("content-length", 0) or 0):
                body = await reader.readexactly(int(hdrs["content-length"]))
            path = urlparse(target).path
            extra = {}
            ip = (writer.get_extra_info("peername") or ("?",))[0]
            if path == "/login" and method == "POST":
                status, ctype, payload, extra = self._login(body, ip)
            elif path == "/login" or (not self._authed(hdrs) and not path.startswith("/api/")):
                status, ctype, payload = 200, "text/html; charset=utf-8", LOGIN_PAGE.replace("%ERR%", "").encode()
            elif not self._authed(hdrs):
                status, ctype, payload = 401, "application/json", b'{"error":"accesso richiesto"}'
            else:
                status, ctype, payload = self.dispatch(method, path, body)
        except Exception as ex:
            log.exception("errore richiesta")
            status, ctype, payload, extra = 500, "application/json", json.dumps({"error": str(ex)}).encode(), {}
        reason = {200: "OK", 303: "See Other", 401: "Unauthorized", 404: "Not Found", 409: "Conflict",
                  429: "Too Many Requests"}.get(status, "Error")
        more = "".join(f"{k}: {v}\r\n" for k, v in extra.items())
        writer.write(f"HTTP/1.1 {status} {reason}\r\nContent-Type: {ctype}\r\nContent-Length: {len(payload)}\r\n"
                     f"{more}Cache-Control: no-store\r\nX-Frame-Options: DENY\r\nConnection: close\r\n\r\n".encode()
                     + payload)
        try:
            await writer.drain()
        finally:
            writer.close()

    def dispatch(self, method, path, body):
        if method == "GET" and path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), "rb") as fh:
                return 200, "text/html; charset=utf-8", fh.read()
        if method == "GET":
            fn = self.routes(path)
            if fn:
                return 200, "application/json", json.dumps(fn(), default=str).encode()
        if method == "POST" and path == "/api/settings":
            patch = json.loads(body or b"{}")
            patch = {k: v for k, v in patch.items() if k in EDITABLE}
            update_config(self.cfg, patch)
            save_config(self.cfg, self.config_path)
            self.engine.db.log_change(self.engine.clock.now(), "settings", json.dumps(patch))
            return 200, "application/json", b'{"ok":true}'
        if method == "POST" and path == "/api/learn":
            lm = getattr(self.engine, "learning", None)
            if lm is None:
                return 409, "application/json", b'{"error":"apprendimento non disponibile"}'
            import asyncio
            asyncio.get_running_loop().create_task(lm.run_cycle())
            return 200, "application/json", b'{"ok":true,"note":"ciclo avviato, risultati tra poco in AI Analysis"}'
        if method == "POST" and path == "/api/reset_portfolio":
            # ricrea il portafoglio con il capitale iniziale impostato (solo virtuale)
            if self.engine.portfolio and self.engine.portfolio.positions:
                return 409, "application/json", b'{"error":"chiudi o attendi la chiusura delle posizioni aperte"}'
            if not self.engine.health.sol_price_ok():
                return 409, "application/json", b'{"error":"prezzo SOL non disponibile"}'
            self.engine.reset_portfolio(self.engine.health.sol_usd)
            return 200, "application/json", b'{"ok":true}'
        return 404, "application/json", b'{"error":"not found"}'

    async def start(self, host, port):
        import asyncio
        if host not in ("127.0.0.1", "localhost", "::1") and not self.cfg.web_password:
            raise RuntimeError("La dashboard e' raggiungibile da altri dispositivi: imposta web_password in config.json")
        srv = await asyncio.start_server(self.handle, host, port)
        log.info("Dashboard: http://%s:%d", host, port)
        return srv
