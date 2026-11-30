"""Registro dei wallet costruito osservando TUTTI i trade pump.fun ricevuti.

Per ogni wallet calcola il PnL realizzato sui token che ha chiuso. Dopo alcune ore
di funzionamento emergono wallet con uno storico positivo ("smart wallet").
I dati si accumulano nel tempo: all'avvio nessun wallet e' ancora "smart".
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass
class WalletStats:
    closed: int = 0
    wins: int = 0
    pnl_sol: float = 0.0
    last_ts: float = 0.0


class WalletBook:
    def __init__(self, min_closed: int = 5, min_winrate: float = 0.55, min_pnl_sol: float = 0.5):
        self.min_closed = min_closed
        self.min_winrate = min_winrate
        self.min_pnl = min_pnl_sol
        self.open: dict[tuple[str, str], list] = {}   # (wallet,mint) -> [sol_in, sol_out, tokens, ts]
        self.stats: dict[str, WalletStats] = {}

    def on_trade(self, user: str, mint: str, is_buy: bool, sol: float, tokens: int, ts: float):
        key = (user, mint)
        pos = self.open.get(key)
        if pos is None:
            if not is_buy:
                return
            pos = self.open[key] = [0.0, 0.0, 0, ts]
        pos[3] = ts
        if is_buy:
            pos[0] += sol
            pos[2] += tokens
        else:
            pos[1] += sol
            pos[2] -= tokens
            if pos[2] <= max(1, int(0.01 * (pos[2] + tokens))):
                st = self.stats.setdefault(user, WalletStats())
                pnl = pos[1] - pos[0]
                st.closed += 1
                st.wins += 1 if pnl > 0 else 0
                st.pnl_sol += pnl
                st.last_ts = ts
                del self.open[key]

    def is_smart(self, user: str) -> bool:
        st = self.stats.get(user)
        return bool(st and st.closed >= self.min_closed and st.wins / st.closed >= self.min_winrate
                    and st.pnl_sol >= self.min_pnl)

    def prune(self, now: float, max_age_s: float = 7200):
        for k in [k for k, v in self.open.items() if now - v[3] > max_age_s]:
            del self.open[k]
        if len(self.stats) > 300_000:
            for u in [u for u, s in self.stats.items() if s.closed < 2 and now - s.last_ts > 6 * 3600]:
                del self.stats[u]

    def top(self, n: int = 20):
        smart = [(u, s) for u, s in self.stats.items() if self.is_smart(u)]
        smart.sort(key=lambda x: x[1].pnl_sol, reverse=True)
        return [{"wallet": u, "closed": s.closed, "winrate": round(s.wins / s.closed, 2),
                 "pnl_sol": round(s.pnl_sol, 3)} for u, s in smart[:n]]

    def summary(self):
        return {"tracked_wallets": len(self.stats), "open_pairs": len(self.open),
                "smart_wallets": sum(1 for u in self.stats if self.is_smart(u))}
