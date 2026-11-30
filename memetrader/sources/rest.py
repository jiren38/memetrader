"""Fonti REST in sola lettura: prezzo SOL, controlli di sicurezza, metadati.

Ogni chiamata e' limitata in frequenza e viene fatta solo per i token che superano
il filtro rapido (Livello 2), per non sprecare le quote delle API.
"""
from __future__ import annotations

import logging

from ..config import WSOL_MINT
from ..util.http import HttpError, JsonHttp

log = logging.getLogger("rest")

# Estensioni Token-2022 che possono impedire/condizionare la vendita o tassarla
DANGEROUS_EXTENSIONS = {
    "transferFeeConfig": "tassa sui trasferimenti",
    "permanentDelegate": "delegato permanente (puo' spostare i tuoi token)",
    "transferHook": "transfer hook (puo' bloccare le vendite)",
    "nonTransferable": "token non trasferibile",
    "pausableConfig": "trasferimenti sospendibili",
    "defaultAccountState": "account creati congelati",
    "confidentialTransferMint": "trasferimenti confidenziali",
}


class RestSources:
    def __init__(self, cfg, health, http: JsonHttp | None = None):
        self.cfg = cfg
        self.health = health
        self.http = http or JsonHttp()
        self.http.set_limit("api.dexscreener.com", 0.25)
        self.http.set_limit("api.rugcheck.xyz", cfg.sources.rugcheck_min_interval_s)
        self.http.set_limit("api.coingecko.com", 3.0)
        from urllib.parse import urlparse
        self.http.set_limit(urlparse(cfg.sources.solana_http_url).hostname or "", cfg.sources.rpc_min_interval_s)
        for n in ("dexscreener", "rugcheck", "solana_rpc", "coingecko"):
            health.src(n, False)

    def _ok(self, name):
        h = self.health.sources[name]
        h.connected = True
        self.health.on_message(name)

    def _err(self, name, e):
        h = self.health.sources[name]
        h.errors += 1
        h.last_error = str(e)[:200]

    # --- prezzo SOL ------------------------------------------------------
    async def sol_price(self) -> float | None:
        try:
            pairs = await self.http.get(f"https://api.dexscreener.com/tokens/v1/solana/{WSOL_MINT}")
            best = None
            for p in pairs or []:
                q = (p.get("quoteToken") or {}).get("symbol", "")
                if (p.get("baseToken") or {}).get("address") == WSOL_MINT and q in ("USDC", "USDT"):
                    liq = (p.get("liquidity") or {}).get("usd") or 0
                    if best is None or liq > best[0]:
                        best = (liq, float(p["priceUsd"]))
            if best:
                self._ok("dexscreener")
                return best[1]
        except Exception as e:
            self._err("dexscreener", e)
        try:
            d = await self.http.get("https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd")
            self._ok("coingecko")
            return float(d["solana"]["usd"])
        except Exception as e:
            self._err("coingecko", e)
        return None

    # --- verifica on-chain del mint -------------------------------------------
    async def mint_check(self, mint: str) -> dict:
        body = {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
                "params": [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}]}
        try:
            res = await self.http.post(self.cfg.sources.solana_http_url, body)
            self._ok("solana_rpc")
        except Exception as e:
            self._err("solana_rpc", e)
            return {"ok": False, "error": str(e)}
        val = (res.get("result") or {}).get("value")
        if not val:
            return {"ok": False, "error": "account mint non trovato (ancora non confermato?)"}
        parsed = (val.get("data") or {}).get("parsed") or {}
        info = parsed.get("info") or {}
        exts = [e.get("extension") for e in info.get("extensions") or []]
        dangerous = [DANGEROUS_EXTENSIONS[e] for e in exts if e in DANGEROUS_EXTENSIONS]
        return {
            "ok": True,
            "program": val.get("owner"),
            "mint_authority": info.get("mintAuthority"),
            "freeze_authority": info.get("freezeAuthority"),
            "extensions": exts,
            "dangerous_extensions": dangerous,
            "decimals": info.get("decimals"),
        }

    # --- RugCheck ------------------------------------------------------------
    async def rugcheck(self, mint: str) -> dict:
        if not self.cfg.sources.rugcheck_enabled:
            return {"ok": False, "error": "disattivato"}
        try:
            d = await self.http.get(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary", retries=1)
            self._ok("rugcheck")
        except HttpError as e:
            self._err("rugcheck", e)
            return {"ok": False, "error": str(e)}
        except Exception as e:
            self._err("rugcheck", e)
            return {"ok": False, "error": str(e)}
        risks = d.get("risks") or []
        return {
            "ok": True,
            "score_normalised": d.get("score_normalised"),
            "danger": [r.get("name") for r in risks if r.get("level") == "danger"],
            "warn": [r.get("name") for r in risks if r.get("level") == "warn"],
        }

    # --- DexScreener per il token (profilo/boost = promozione a pagamento) ------
    async def dex_token(self, mint: str) -> dict:
        if not self.cfg.sources.dexscreener_enabled:
            return {"ok": False}
        try:
            pairs = await self.http.get(f"https://api.dexscreener.com/tokens/v1/solana/{mint}", retries=1)
            self._ok("dexscreener")
        except Exception as e:
            self._err("dexscreener", e)
            return {"ok": False, "error": str(e)}
        if not pairs:
            return {"ok": True, "indexed": False}
        p = pairs[0]
        info = p.get("info") or {}
        return {
            "ok": True, "indexed": True,
            "socials": len(info.get("socials") or []),
            "websites": len(info.get("websites") or []),
            "boosts": (p.get("boosts") or {}).get("active", 0),
            "dex": p.get("dexId"),
        }

    # --- metadati (link social dichiarati dal creatore) ----------------------
    async def metadata(self, uri: str) -> dict:
        if not uri or not uri.startswith("http"):
            return {"ok": False}
        try:
            d = await self.http.get(uri, retries=0)
        except Exception as e:
            return {"ok": False, "error": str(e)[:120]}
        if not isinstance(d, dict):
            return {"ok": False}
        return {"ok": True, "twitter": bool(d.get("twitter")), "telegram": bool(d.get("telegram")),
                "website": bool(d.get("website")), "description_len": len(d.get("description") or "")}

