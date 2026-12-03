"""Strategie con soglie esplicite e configurabili (config.strategy_params), quindi ottimizzabili
dal backtest walk-forward.

Modalita' di ogni strategia (config.strategies): live | shadow | off.
- live: opera con il portafoglio virtuale
- shadow: i segnali vengono registrati e misurati (rendimento a 1/5/15/30 min) senza operare;
  serve a confrontare le strategie prima di promuoverle.

random_baseline: entra a caso tra i token che superano filtri e controlli di sicurezza.
Non e' pensata per guadagnare: e' il termine di paragone. Una strategia che non batte
il caso non sta capendo niente.

data_model: usa il modello appreso dai dati (learning/model.py). Senza modello non segnala nulla.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field

DEFAULT_PARAMS = {
    "early_momentum": {"min_age_s": 30, "max_age_s": 900, "min_ret60": 5.0, "max_ret60": 120.0,
                       "min_buyers60": 6, "min_ratio": 1.3, "score_min": "interesting"},
    "volume_acceleration": {"min_accel": 2.5, "min_buy30": 1.0, "score_margin": 7.0, "max_ret30": 60.0,
                            "min_age_s": 45},
    "breakout": {"min_age_s": 180, "max_vol": 20.0},
    "random_baseline": {"prob": 0.2},
    "quiet_early": {"min_age_s": 45, "max_age_s": 180, "min_trades": 5, "max_trades": 16,
                    "max_progress": 14.0, "max_bundle_pct": 5.0},
    "data_model": {"min_score": 35.0},
}


@dataclass
class Signal:
    strategy: str
    confidence: float        # 0..1, usata nel dimensionamento
    reasons: list
    invalidation: list
    exit_overrides: dict = field(default_factory=dict)


def _score_min(sc, v):
    return getattr(sc, v) if isinstance(v, str) else float(v)


def early_momentum(f, s, sc, p, ctx) -> Signal | None:
    if not (p["min_age_s"] <= f["age_s"] <= p["max_age_s"]):
        return None
    smin = _score_min(sc, p["score_min"])
    if s["score"] < smin:
        return None
    r60 = f["ret_60s"]
    if r60 is None or not (p["min_ret60"] <= r60 <= p["max_ret60"]):
        return None
    if f["buyers_60s"] < p["min_buyers60"] or f["buy_sell_ratio_60s"] < p["min_ratio"] or f["net_flow_30s"] <= 0:
        return None
    return Signal(
        "early_momentum", confidence=min(1.0, (s["score"] - smin) / 25 + 0.4),
        reasons=[f"token giovane ({f['age_s'] / 60:.1f} min) con momentum +{r60:.0f}%/60s",
                 f"{f['buyers_60s']} compratori/60s, rapporto acquisti/vendite {f['buy_sell_ratio_60s']:.1f}x"],
        invalidation=["flusso netto negativo persistente", "il creatore vende", "perdita dei minimi crescenti"],
    )


def volume_acceleration(f, s, sc, p, ctx) -> Signal | None:
    if f["vol_accel"] < p["min_accel"] or f["buy_sol_30s"] < p["min_buy30"]:
        return None
    if s["score"] < sc.watch + p["score_margin"]:
        return None
    if f["ret_30s"] is not None and f["ret_30s"] > p["max_ret30"]:
        return None
    if f["net_flow_30s"] <= 0 or f["age_s"] < p["min_age_s"]:
        return None
    return Signal(
        "volume_acceleration",
        confidence=min(1.0, 0.3 + (f["vol_accel"] - p["min_accel"]) / 6 + (s["score"] - sc.watch) / 60),
        reasons=[f"volume acquisti x{f['vol_accel']:.1f} rispetto ai 2 minuti precedenti",
                 f"{f['buy_sol_30s']:.2f} SOL comprati negli ultimi 30s"],
        invalidation=["accelerazione che si esaurisce entro 2 minuti", "vendite > acquisti"],
        exit_overrides={"stall_minutes": 3.0},
    )


def breakout(f, s, sc, p, ctx) -> Signal | None:
    if not (f["breakout"] and f["higher_lows"]):
        return None
    if s["score"] < sc.interesting or f["volatility_pct"] > p["max_vol"] or f["age_s"] < p["min_age_s"]:
        return None
    return Signal("breakout", confidence=0.5,
                  reasons=["rottura del massimo dei 3 minuti precedenti con minimi crescenti"],
                  invalidation=["ritorno sotto il livello rotto"])


def quiet_early_conditions(f, p) -> bool:
    return (p["min_age_s"] <= f["age_s"] <= p["max_age_s"]
            and p["min_trades"] <= f["n_trades"] <= p["max_trades"]
            and f["progress_pct"] < p["max_progress"]
            and f.get("creator_prev_tokens", 0) == 0
            and f.get("linked_early_pairs", 0) == 0
            and f["bundle_pct"] < p["max_bundle_pct"]
            and f["creator_sold_pct"] == 0)


def quiet_early(f, s, sc, p, ctx) -> Signal | None:
    """Idea nata dall'analisi di ~2.000 token osservati: i token 'tranquilli' (pochi scambi, curva quasi
    vuota, creatore alla prima moneta, nessun wallet coordinato) hanno reso meglio della media, mentre
    quelli 'caldi' hanno perso molto. Prova debole (margine d'errore ampio): parte SOLO in shadow e verra'
    promossa solo se si conferma su dati nuovi. Pochi vincenti ma grandi: uscite larghe."""
    if not quiet_early_conditions(f, p):
        return None
    return Signal("quiet_early", confidence=0.35,
                  reasons=[f"token tranquillo ({f['n_trades']} scambi, curva al {f['progress_pct']:.0f}%)",
                           "creatore alla prima moneta, nessun wallet coordinato tra i primi compratori"],
                  invalidation=["il creatore vende", "arrivano wallet coordinati"],
                  exit_overrides={"stop_loss_pct": 35.0, "stall_minutes": 15.0, "trailing_activate_pct": 50.0,
                                  "trailing_distance_pct": 25.0, "max_hold_minutes": 60.0})


def random_baseline(f, s, sc, p, ctx) -> Signal | None:
    h = int(hashlib.sha256(("rb" + ctx["mint"]).encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    if h >= p["prob"]:
        return None
    return Signal("random_baseline", confidence=0.5,
                  reasons=["ingresso casuale di confronto (baseline) tra i token che superano i controlli"],
                  invalidation=["nessuna: serve solo come termine di paragone"])


def data_model(f, s, sc, p, ctx) -> Signal | None:
    m = ctx.get("model")
    if m is None or s["score"] < p["min_score"]:
        return None
    prob = m.predict(f)
    ctx["model_p"] = prob
    if prob is None or prob < m.threshold:
        return None
    top = m.explain(f, 3)
    return Signal("data_model", confidence=min(1.0, 0.4 + (prob - m.threshold) / max(1e-6, 1 - m.threshold)),
                  reasons=[f"modello v{m.version}: probabilita' stimata {prob * 100:.0f}% "
                           f"(soglia {m.threshold * 100:.0f}%, base {m.base_rate * 100:.0f}%)",
                           "fattori principali: " + ", ".join(top)],
                  invalidation=["il modello viene ritirato se smette di battere la baseline fuori campione"])


STRATEGIES = {
    "early_momentum": early_momentum,
    "volume_acceleration": volume_acceleration,
    "breakout": breakout,
    "random_baseline": random_baseline,
    "data_model": data_model,
    "quiet_early": quiet_early,
}
