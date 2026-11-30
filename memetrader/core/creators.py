"""Storico dei creatori, costruito dai token che il bot vede nascere e morire.

Esito di ogni token del creatore:
- rug:       il creatore ha venduto piu' del 50% della sua quota, o il prezzo e' crollato >85% dal massimo
- graduated: la curva e' stata completata (migrazione a PumpSwap)
- faded:     nessuno dei due (token semplicemente abbandonato)
Lo storico e' salvato nel database e sopravvive ai riavvii.
"""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class CreatorStats:
    tokens: int = 0
    rugs: int = 0
    graduated: int = 0
    faded: int = 0
    launches: list = field(default_factory=list)   # timestamp degli ultimi lanci

    def rug_rate(self) -> float:
        closed = self.rugs + self.graduated + self.faded
        return self.rugs / closed if closed else 0.0


class CreatorBook:
    def __init__(self, db=None):
        self.db = db
        self.stats: dict[str, CreatorStats] = {}
        if db is not None:
            for r in db.query("SELECT * FROM creators"):
                self.stats[r["creator"]] = CreatorStats(r["tokens"], r["rugs"], r["graduated"], r["faded"], [])

    def on_launch(self, creator: str, ts: float):
        if not creator:
            return
        st = self.stats.setdefault(creator, CreatorStats())
        st.tokens += 1
        st.launches = [t for t in st.launches if ts - t < 86400] + [ts]
        self._save(creator)

    def on_outcome(self, creator: str, outcome: str):
        if not creator:
            return
        st = self.stats.setdefault(creator, CreatorStats())
        if outcome == "rug":
            st.rugs += 1
        elif outcome == "graduated":
            st.graduated += 1
        else:
            st.faded += 1
        self._save(creator)

    def _save(self, creator):
        if self.db is None:
            return
        s = self.stats[creator]
        self.db.conn.execute(
            "INSERT INTO creators(creator,tokens,rugs,graduated,faded) VALUES(?,?,?,?,?) "
            "ON CONFLICT(creator) DO UPDATE SET tokens=excluded.tokens, rugs=excluded.rugs, "
            "graduated=excluded.graduated, faded=excluded.faded",
            (creator, s.tokens, s.rugs, s.graduated, s.faded))

    def features(self, creator: str, now: float) -> dict:
        st = self.stats.get(creator)
        if not st:
            return {"creator_prev_tokens": 0, "creator_prev_rugs": 0, "creator_rug_rate": 0.0,
                    "creator_prev_graduated": 0, "creator_launches_24h": 0}
        return {
            # il token corrente e' gia' contato in tokens: i "precedenti" sono tokens-1
            "creator_prev_tokens": max(0, st.tokens - 1),
            "creator_prev_rugs": st.rugs,
            "creator_rug_rate": round(st.rug_rate(), 3),
            "creator_prev_graduated": st.graduated,
            "creator_launches_24h": sum(1 for t in st.launches if now - t < 86400),
        }

    def summary(self):
        serial = sum(1 for s in self.stats.values() if s.tokens >= 3)
        bad = sum(1 for s in self.stats.values() if s.rugs >= 2 and s.rug_rate() >= 0.6)
        return {"creators": len(self.stats), "serial_creators": serial, "known_ruggers": bad}
