"""Livello 7 (base): registra ogni token analizzato e ogni segnale, poi misura cosa e' successo dopo
(+1m, +5m, +15m, +30m, massimo rialzo e ribasso). Questi dati servono a capire quali
indicatori hanno davvero capacita' predittiva, senza dipendere dalle poche operazioni eseguite.
"""
from __future__ import annotations

HORIZONS = [("r1m", 60), ("r5m", 300), ("r15m", 900), ("r30m", 1800)]


class ObservationTracker:
    def __init__(self, db, clock):
        self.db = db
        self.clock = clock
        self.active: dict[int, dict] = {}

    def record(self, st, kind: str, strategy: str | None, score: dict, features: dict):
        if st.price <= 0:
            return
        now = self.clock.now()
        oid = self.db.insert("observations", {
            "ts": now, "mint": st.mint, "symbol": st.symbol, "kind": kind, "strategy": strategy,
            "score": score.get("score"), "class": score.get("class"),
            "price0": st.price, "features": {k: v for k, v in features.items() if isinstance(v, (int, float, bool))},
        })
        self.active[oid] = {"mint": st.mint, "t0": now, "p0": st.price, "max": st.price, "min": st.price,
                            "filled": {}}

    def tick(self, tokens: dict):
        now = self.clock.now()
        done = []
        for oid, o in self.active.items():
            st = tokens.get(o["mint"])
            if st is None:
                continue  # token rimosso dalla memoria: si usa l'ultimo valore noto
            p = st.price
            o["max"] = max(o["max"], p)
            o["min"] = min(o["min"], p)
            for name, sec in HORIZONS:
                if name not in o["filled"] and now - o["t0"] >= sec:
                    o["filled"][name] = (p / o["p0"] - 1) * 100
                    # salvato subito: se il bot viene chiuso prima dei 30 minuti, i risultati
                    # gia' maturati (1m, 5m, 15m) non vanno persi
                    self.db.update("observations", oid, {name: o["filled"][name],
                                                         "max_up": (o["max"] / o["p0"] - 1) * 100,
                                                         "max_dn": (o["min"] / o["p0"] - 1) * 100})
            if len(o["filled"]) == len(HORIZONS):
                self.db.update("observations", oid, {
                    **o["filled"], "max_up": (o["max"] / o["p0"] - 1) * 100,
                    "max_dn": (o["min"] / o["p0"] - 1) * 100, "done": 1})
                done.append(oid)
        for oid in done:
            del self.active[oid]

    def flush_partial(self):
        """Salva i risultati parziali (es. allo spegnimento)."""
        for oid, o in self.active.items():
            if o["filled"]:
                self.db.update("observations", oid, {**o["filled"],
                                                     "max_up": (o["max"] / o["p0"] - 1) * 100,
                                                     "max_dn": (o["min"] / o["p0"] - 1) * 100})
