"""Ciclo di apprendimento autonomo: riaddestra il modello, valuta le strategie, promuove o retrocede.

Regole (tutte registrate nel changelog con la motivazione):
- Modello: accettato solo se supera la validazione fuori campione (vedi model.train_and_validate).
- Promozione shadow -> live: almeno N segnali misurati, rendimento medio netto > 0,
  statistica t >= soglia E migliore della baseline casuale nello stesso periodo.
- Retrocessione live -> shadow: almeno N operazioni chiuse con rendimento significativamente
  negativo (t <= soglia), oppure peggiore della baseline nei segnali misurati.
- random_baseline non viene mai promossa: e' il termine di paragone.
Nessuna decisione viene presa su campioni piccoli.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import ProcessPoolExecutor
import json
import logging
import math

from .model import LogitModel, train_and_validate
from .report import ROUND_TRIP_COST_PCT

log = logging.getLogger("learning")
MAX_ROWS = 20000


def _stats(xs):
    n = len(xs)
    if n < 2:
        return n, (xs[0] if xs else None), None
    m = sum(xs) / n
    sd = math.sqrt(sum((x - m) ** 2 for x in xs) / (n - 1))
    return n, m, (m / (sd / math.sqrt(n)) if sd > 0 else None)


class LearningManager:
    def __init__(self, engine):
        self.e = engine
        self.db = engine.db
        self.cfg = engine.cfg
        self.last_report = self.db.kv_get("learning_report", {})
        self._load_active_model()
        self._apply_mode_overrides()

    # ------------------------------------------------------------------ stato persistente
    def _load_active_model(self):
        r = self.db.query("SELECT params FROM models WHERE status='attivo' ORDER BY id DESC LIMIT 1")
        if r:
            try:
                self.e.model = LogitModel.from_json(r[0]["params"])
            except Exception as ex:  # pragma: no cover
                log.error("modello non caricabile: %s", ex)

    def _apply_mode_overrides(self):
        ov = self.db.kv_get("strategy_modes", {}) or {}
        for k, v in ov.items():
            if hasattr(self.cfg.strategies, k):
                setattr(self.cfg.strategies, k, v)

    def _set_mode(self, name, mode, why):
        old = getattr(self.cfg.strategies, name)
        if old == mode:
            return
        setattr(self.cfg.strategies, name, mode)
        ov = self.db.kv_get("strategy_modes", {}) or {}
        ov[name] = mode
        self.db.kv_set("strategy_modes", ov)
        self.db.log_change(self.e.clock.now(), "strategia", f"{name}: {old} -> {mode}. {why}")
        self.e._note("SYSTEM", f"Strategia {name}: {old} → {mode}", details={"Motivazione": why})

    # ------------------------------------------------------------------ dati
    def _observations(self, horizon):
        rows = self.db.query(
            f"SELECT ts, features, {horizon} FROM observations WHERE kind IN ('scored', 'snapshot') AND {horizon} IS NOT NULL "
            f"ORDER BY ts DESC LIMIT {MAX_ROWS}")[::-1]
        out = []
        for r in rows:
            try:
                r["features"] = json.loads(r["features"] or "{}")
            except Exception:
                continue
            out.append(r)
        return out

    def _signal_returns(self, strategy, horizon, since=0.0):
        rows = self.db.query(f"SELECT {horizon} r FROM observations WHERE kind='signal' AND strategy=? AND ts>=? "
                             f"AND {horizon} IS NOT NULL", (strategy, since))
        return [r["r"] - ROUND_TRIP_COST_PCT for r in rows]

    # ------------------------------------------------------------------ ciclo
    async def run_cycle(self):
        lc = self.cfg.learning
        now = self.e.clock.now()
        rows = self._observations(lc.horizon)
        version = (self.db.query("SELECT COALESCE(MAX(id),0) m FROM models")[0]["m"] or 0) + 1
        # processo separato: l'addestramento non deve bloccare la ricezione dei dati in tempo reale
        loop = asyncio.get_running_loop()
        try:
            with ProcessPoolExecutor(max_workers=1) as ex:
                model, metrics, ok, why = await loop.run_in_executor(
                    ex, train_and_validate, rows, lc, ROUND_TRIP_COST_PCT, version)
        except (OSError, RuntimeError):   # ambienti senza multiprocessing: ripiego su un thread
            model, metrics, ok, why = await asyncio.to_thread(train_and_validate, rows, lc, ROUND_TRIP_COST_PCT, version)
        report = {"ts": now, "modello": {"versione": version, "accettato": ok, "motivo": why, "metriche": metrics}}
        if model is not None:
            self.db.insert("models", {"ts": now, "kind": "logit", "params": model.to_json(), "metrics": metrics,
                                      "status": "attivo" if ok else "scartato"})
            if ok:
                self.db.conn.execute("UPDATE models SET status='ritirato' WHERE status='attivo' AND id<?",
                                     (self.db.query("SELECT MAX(id) m FROM models")[0]["m"],))
                self.e.model = model
                report["modello"]["pesi_principali"] = model.top_weights()
            self.db.log_change(now, "modello", f"v{version} {'ACCETTATO' if ok else 'scartato'}: {why} {metrics}")
            self.e._note("SYSTEM", f"Modello v{version} {'accettato' if ok else 'scartato'}",
                         details={"Motivo": why, "AUC fuori campione": metrics.get("auc_test"),
                                  "Rendimento netto selezionati (test)": metrics.get("mean_net_selected_pct"),
                                  "Rendimento netto medio (test)": metrics.get("mean_net_all_pct")})
        report["strategie"] = self.evaluate_strategies()
        self.db.kv_set("learning_report", report)
        # dati insufficienti: riprova tra un'ora invece di aspettare l'intero intervallo
        self.db.kv_set("learning_last_ts", now if model is not None else now - (lc.retrain_every_h - 1) * 3600)
        self.db.commit()
        self.last_report = report
        return report

    def evaluate_strategies(self):
        lc = self.cfg.learning
        h = lc.horizon
        base = self._signal_returns("random_baseline", h)
        nb, mb, tb = _stats(base)
        out = {"baseline_casuale": {"n": nb, "media_netta_pct": mb and round(mb, 2), "t": tb and round(tb, 2)}}
        for name in self.cfg.strategies.__dict__:
            if name == "random_baseline":
                continue
            mode = getattr(self.cfg.strategies, name)
            sig = self._signal_returns(name, h)
            n, m, t = _stats(sig)
            trades = [r["pnl_pct"] for r in self.db.query("SELECT pnl_pct FROM trades WHERE strategy=?", (name,))]
            nt, mt, tt = _stats(trades)
            row = {"modalita": mode, "segnali_misurati": n, "media_netta_segnali_pct": m and round(m, 2),
                   "t_segnali": t and round(t, 2), "operazioni": nt, "media_operazioni_pct": mt and round(mt, 2),
                   "t_operazioni": tt and round(tt, 2), "decisione": "nessun cambiamento (campione insufficiente)"}
            beats_base = m is not None and (mb is None or m > mb)
            if mode == "shadow" and n >= lc.promote_min_signals:
                if m > 0 and t is not None and t >= lc.promote_min_t and beats_base:
                    row["decisione"] = "PROMOSSA a live"
                    if lc.auto_promote:
                        self._set_mode(name, "live", f"{n} segnali, rendimento netto medio {m:.1f}% "
                                                     f"(t={t:.1f}), baseline {mb if mb is None else round(mb, 1)}%")
                else:
                    row["decisione"] = "resta in shadow: risultati non significativi o non migliori della baseline"
            elif mode == "live":
                if nt >= lc.demote_min_trades and tt is not None and tt <= lc.demote_max_t:
                    row["decisione"] = "RETROCESSA a shadow (perdite significative)"
                    if lc.auto_promote:
                        self._set_mode(name, "shadow", f"{nt} operazioni, media {mt:.1f}% (t={tt:.1f})")
                elif n >= lc.demote_min_signals and m is not None and m < 0 and t is not None and \
                        t <= lc.demote_max_t:
                    row["decisione"] = "RETROCESSA a shadow (segnali in perdita significativa dopo i costi)"
                    if lc.auto_promote:
                        self._set_mode(name, "shadow", f"{n} segnali misurati, rendimento netto medio {m:.1f}% "
                                                       f"(t={t:.1f}): perde in modo statisticamente significativo")
                elif n >= lc.promote_min_signals and mb is not None and nb >= lc.promote_min_signals and \
                        m is not None and m < mb and t is not None and t < 0:
                    row["decisione"] = "RETROCESSA a shadow (peggiore della baseline casuale)"
                    if lc.auto_promote:
                        self._set_mode(name, "shadow", f"segnali {m:.1f}% vs baseline {mb:.1f}%")
                else:
                    row["decisione"] = "resta live"
            out[name] = row
        return out

    async def loop(self):
        lc = self.cfg.learning
        await asyncio.sleep(60)
        while True:
            last = self.db.kv_get("learning_last_ts", 0) or 0
            if lc.enabled and self.e.clock.now() - last >= lc.retrain_every_h * 3600:
                try:
                    await self.run_cycle()
                except Exception:
                    log.exception("ciclo di apprendimento fallito")
            await asyncio.sleep(600)
