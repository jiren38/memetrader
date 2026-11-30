"""Rilevamento di wallet coordinati, costruito dai co-acquisti osservati.

Idea: se gli stessi wallet compaiono ripetutamente insieme tra i primi compratori di token
diversi, probabilmente appartengono allo stesso operatore (gruppo che gonfia e scarica).
Inoltre i "wallet nuovi" (mai visti prima di comprare questo token) tra i primi compratori
sono tipici dei lanci preparati. Quest'ultimo indicatore vale solo dopo un periodo di
riscaldamento in cui il bot ha visto abbastanza wallet.

Limite dichiarato: non si analizza il grafo dei finanziamenti (chi ha mandato SOL a chi),
che richiederebbe molte chiamate RPC per ogni wallet.
"""
from __future__ import annotations

from itertools import combinations

EARLY_N = 12
LINK_MIN = 3


class CoBuyBook:
    def __init__(self, warmup_s: float = 3600):
        self.pairs: dict[tuple[str, str], int] = {}
        self.first_seen: dict[str, float] = {}
        self.started = None
        self.warmup = warmup_s

    def seen(self, wallet: str, ts: float):
        if self.started is None:
            self.started = ts
        if wallet not in self.first_seen:
            self.first_seen[wallet] = ts

    def register_token(self, early_buyers: list[str]):
        """Chiamato una volta per token, quando ha raggiunto EARLY_N compratori."""
        ws = sorted(set(early_buyers[:EARLY_N]))
        for a, b in combinations(ws, 2):
            self.pairs[(a, b)] = self.pairs.get((a, b), 0) + 1

    def features(self, early_buyers: list[str], creator: str, ts: float, created_ts: float,
                 self_registered: bool = False) -> dict:
        ws = sorted(set(w for w in early_buyers[:EARLY_N] if w != creator))
        thr = LINK_MIN + (1 if self_registered else 0)   # non contare il token stesso
        links = [(a, b) for a, b in combinations(ws, 2) if self.pairs.get((a, b), 0) >= thr]
        linked = len(links)
        linked_wallets = {w for pair in links for w in pair}
        warm = self.started is not None and created_ts - self.started >= self.warmup
        fresh = None
        if warm and ws:
            # wallet visto per la prima volta dopo (o poco prima) la nascita del token
            fresh = sum(1 for w in ws if self.first_seen.get(w, created_ts) >= created_ts - 120) / len(ws)
        return {"linked_early_pairs": linked, "linked_early_wallets": len(linked_wallets),
                "fresh_early_share": fresh, "cluster_warm": warm}

    def prune(self, now: float, max_age_s: float = 86400):
        if len(self.first_seen) > 600_000:
            for w in [w for w, t in self.first_seen.items() if now - t > max_age_s]:
                del self.first_seen[w]
        if len(self.pairs) > 2_000_000:
            for k in [k for k, v in self.pairs.items() if v < 2]:
                del self.pairs[k]

    def summary(self):
        return {"wallet_pairs": len(self.pairs),
                "linked_pairs": sum(1 for v in self.pairs.values() if v >= LINK_MIN),
                "wallets_seen": len(self.first_seen)}
