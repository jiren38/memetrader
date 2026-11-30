"""Analisi statistica dei risultati. Nessuna modifica automatica dei parametri:
le conclusioni sono emesse solo con un campione sufficiente, e ogni modifica va
validata fuori campione (walk-forward) prima di diventare principale.
"""
from __future__ import annotations

import json
import math

ROUND_TRIP_COST_PCT = 3.0   # stima: 2 x 1.25% fee curva + fee di rete/impatto per taglie piccole
MIN_N = 100


def _mean(xs):
    return sum(xs) / len(xs) if xs else None


def _std(xs):
    if len(xs) < 2:
        return None
    m = _mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def _tstat(xs):
    s = _std(xs)
    if not s:
        return None
    return _mean(xs) / (s / math.sqrt(len(xs)))


def _rank(xs):
    order = sorted(range(len(xs)), key=lambda i: xs[i])
    r = [0.0] * len(xs)
    for k, i in enumerate(order):
        r[i] = k
    return r


def spearman(a, b):
    if len(a) < 10:
        return None
    ra, rb = _rank(a), _rank(b)
    ma, mb = _mean(ra), _mean(rb)
    num = sum((x - ma) * (y - mb) for x, y in zip(ra, rb))
    den = math.sqrt(sum((x - ma) ** 2 for x in ra) * sum((y - mb) ** 2 for y in rb))
    return num / den if den else None


def group_stats(rows, key="r15m"):
    xs = [r[key] for r in rows if r.get(key) is not None]
    if not xs:
        return {"n": 0}
    net = [x - ROUND_TRIP_COST_PCT for x in xs]
    m = _mean(net)
    return {
        "n": len(xs),
        "mean_net_pct": round(m, 2),
        "median_pct": round(sorted(xs)[len(xs) // 2], 2),
        "hit_rate": round(sum(1 for x in net if x > 0) / len(net), 3),
        "t_stat": round(_tstat(net), 2) if _tstat(net) is not None else None,
        "affidabile": len(xs) >= MIN_N,
    }


def observation_report(db, horizon="r15m"):
    rows = db.query(f"SELECT kind, strategy, score, features, {horizon} FROM observations WHERE {horizon} IS NOT NULL")
    out = {"orizzonte": horizon, "costo_round_trip_stimato_pct": ROUND_TRIP_COST_PCT, "min_campione": MIN_N}
    base = [r for r in rows if r["kind"] == "scored"]
    out["baseline_tutti_i_token_analizzati"] = group_stats(base, horizon)
    strat = {}
    for r in rows:
        if r["kind"] == "signal":
            strat.setdefault(r["strategy"], []).append(r)
    out["strategie_vs_baseline"] = {k: group_stats(v, horizon) for k, v in strat.items()}
    buckets = {}
    for r in base:
        if r["score"] is None:
            continue
        b = f"{int(r['score'] // 10) * 10}-{int(r['score'] // 10) * 10 + 9}"
        buckets.setdefault(b, []).append(r)
    out["per_fascia_di_punteggio"] = {k: group_stats(v, horizon) for k, v in sorted(buckets.items())}
    # potere predittivo dei singoli indicatori (correlazione di rango con il rendimento futuro)
    feats = {}
    for r in base:
        try:
            f = json.loads(r["features"] or "{}")
        except Exception:
            continue
        for k, v in f.items():
            if isinstance(v, bool):
                v = int(v)
            if isinstance(v, (int, float)):
                feats.setdefault(k, ([], []))
                feats[k][0].append(v)
                feats[k][1].append(r[horizon])
    pred = []
    for k, (xs, ys) in feats.items():
        rho = spearman(xs, ys)
        if rho is not None:
            pred.append({"indicatore": k, "spearman": round(rho, 3), "n": len(xs), "affidabile": len(xs) >= MIN_N})
    pred.sort(key=lambda d: abs(d["spearman"]), reverse=True)
    out["indicatori_per_capacita_predittiva"] = pred[:25]
    if len(base) < MIN_N:
        out["avviso"] = (f"Solo {len(base)} osservazioni complete: troppo poche per conclusioni. "
                         "I numeri sono descrittivi, non prova di un vantaggio statistico.")
    return out


def trades_report(db):
    rows = db.query("SELECT * FROM trades ORDER BY exit_ts")
    out = {"n": len(rows)}
    if not rows:
        return out
    by = {}
    for r in rows:
        by.setdefault(r["strategy"], []).append(r)

    def stats(rs):
        pnl = [r["pnl_sol"] for r in rs]
        wins = [p for p in pnl if p > 0]
        losses = [-p for p in pnl if p <= 0]
        eq, peak, mdd = 0.0, 0.0, 0.0
        for p in pnl:
            eq += p
            peak = max(peak, eq)
            mdd = max(mdd, peak - eq)
        return {
            "n": len(rs), "pnl_sol": round(sum(pnl), 4), "win_rate": round(len(wins) / len(rs), 3),
            "expectancy_sol": round(sum(pnl) / len(rs), 5),
            "profit_factor": round(sum(wins) / sum(losses), 2) if losses and sum(losses) > 0 else None,
            "avg_pnl_pct": round(_mean([r["pnl_pct"] for r in rs]), 2),
            "max_drawdown_sol": round(mdd, 4),
            "fees_sol": round(sum(r["fees_sol"] or 0 for r in rs), 4),
            "slippage_sol": round(sum(r["slippage_sol"] or 0 for r in rs), 4),
            "approssimate": sum(1 for r in rs if r["approximated"]),
            "affidabile": len(rs) >= 50,
        }
    out["totale"] = stats(rows)
    out["per_strategia"] = {k: stats(v) for k, v in by.items()}
    reasons = {}
    for r in rows:
        k = (r["exit_reason"] or "").split(":")[0].split("(")[0].strip()
        reasons.setdefault(k, []).append(r["pnl_sol"])
    out["per_motivo_di_uscita"] = {k: {"n": len(v), "pnl_sol": round(sum(v), 4)} for k, v in reasons.items()}
    return out


def _pct(xs, q):
    xs = sorted(xs)
    return round(xs[min(len(xs) - 1, int(len(xs) * q))], 1) if xs else None


def excursion_report(db):
    """Quanto sale (max_up) e quanto scende (max_dn) il prezzo nei 30 minuti dopo un segnale.
    Serve a scegliere stop e trailing sui dati: uno stop piu' stretto del ribasso tipico dei
    segnali vincenti li butta fuori prima della salita."""
    out = {}
    rows = db.query("SELECT kind, strategy, max_up, max_dn, r15m FROM observations WHERE done=1")
    groups = {}
    for r in rows:
        groups.setdefault(r["strategy"] or "tutti_i_token_analizzati", []).append(r)
    for k, rs in groups.items():
        win = [r for r in rs if (r["r15m"] or 0) > ROUND_TRIP_COST_PCT]
        out[k] = {
            "n": len(rs),
            "max_rialzo_mediano_pct": _pct([r["max_up"] for r in rs], 0.5),
            "max_rialzo_p75_pct": _pct([r["max_up"] for r in rs], 0.75),
            "max_ribasso_mediano_pct": _pct([r["max_dn"] for r in rs], 0.5),
            "ribasso_dei_vincenti_p20_pct": _pct([r["max_dn"] for r in win], 0.2),
            "nota": "ordine temporale di rialzo/ribasso non noto: valori indicativi",
        }
    return out
