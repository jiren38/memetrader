"""Client HTTP JSON asincrono (stdlib) con rate limiting per host e retry con backoff."""
from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse


class RateLimiter:
    def __init__(self, min_interval_s: float):
        self.min_interval = min_interval_s
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def wait(self):
        async with self._lock:
            delta = time.monotonic() - self._last
            if delta < self.min_interval:
                await asyncio.sleep(self.min_interval - delta)
            self._last = time.monotonic()


class HttpError(Exception):
    def __init__(self, status: int, msg: str):
        super().__init__(f"HTTP {status}: {msg}")
        self.status = status


class JsonHttp:
    def __init__(self, timeout: float = 10.0):
        self.timeout = timeout
        self.limiters: dict[str, RateLimiter] = {}
        self.stats: dict[str, dict] = {}

    def set_limit(self, host: str, min_interval_s: float):
        self.limiters[host] = RateLimiter(min_interval_s)

    def _blocking(self, method: str, url: str, body: dict | None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method, headers={
            "User-Agent": "memetrader-paper/1.0",
            "Accept": "application/json",
            **({"Content-Type": "application/json"} if data else {}),
        })
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            raise HttpError(e.code, e.reason)

    async def request(self, method: str, url: str, body: dict | None = None, retries: int = 2):
        host = urlparse(url).hostname or ""
        st = self.stats.setdefault(host, {"ok": 0, "err": 0, "last_ok": None, "last_err": None})
        lim = self.limiters.get(host)
        delay = 1.0
        for attempt in range(retries + 1):
            if lim:
                await lim.wait()
            try:
                res = await asyncio.to_thread(self._blocking, method, url, body)
                st["ok"] += 1
                st["last_ok"] = time.time()
                return res
            except HttpError as e:
                st["err"] += 1
                st["last_err"] = f"{time.strftime('%H:%M:%S')} {e}"
                if e.status == 429:
                    await asyncio.sleep(delay * 3)
                elif e.status in (400, 401, 403, 404):
                    raise
            except Exception as e:  # rete, timeout, json
                st["err"] += 1
                st["last_err"] = f"{time.strftime('%H:%M:%S')} {type(e).__name__}: {e}"
            if attempt < retries:
                await asyncio.sleep(delay)
                delay *= 2
        raise HttpError(0, f"richiesta fallita dopo {retries + 1} tentativi: {url}")

    async def get(self, url: str, retries: int = 2):
        return await self.request("GET", url, None, retries)

    async def post(self, url: str, body: dict, retries: int = 2):
        return await self.request("POST", url, body, retries)
