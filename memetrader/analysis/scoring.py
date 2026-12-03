"""Livello 2 (filtro rapido) e Livello 3 (punteggio 0-100 + rischi + spiegazione).

Il punteggio NON e' una media semplice: ogni componente ha una funzione di risposta
non lineare (zone ottimali, penalita' per eccessi), poi si sottraggono penalita' di
rischio, e i rischi critici escludono il token a prescindere dal punteggio.
I pesi iniziali sono a priori e saranno ricalibrati con i dati del tracker (Fase B).
"""
from __future__ import annotations

import math

CLASSES = ["Opportunita' molto interessante", "Opportunita' interessante", "Da monitorare",
           "Rischio elevato", "Da evitare"]


def _clip(x, lo=0.0, hi=1.0):
    return max(lo, min(hi, x))


def _logscale(x, lo, hi):
    if x <= lo:
        return 0.0
    if x >= hi:
        return 1.0
    return math.log(x / lo) / math.log(hi / lo)


def _bump(x, lo, best_lo, best_hi, hi):
    """1 nella zona ottimale [best_lo, best_hi], scende linearmente a 0 verso lo e hi."""
    if x is None:
        return 0.3
    if x <= lo or x >= hi:
        return 0.0
    if x < best_lo:
        return (x - lo) / (best_lo - lo)
    if x > best_hi:
        return (hi - x) / (hi - best_hi)
    return 1.0


def rapid_filter(f: dict, fc) -> tuple[str, list[str]]:
    """Ritorna ('pass'|'wait'|'reject', motivi). 'wait' = troppo presto, ricontrolla piu' tardi."""
    hard = []
    if f["bundle_pct"] > fc.max_bundle_pct:
        hard.append(f"bundle al lancio {f['bundle_pct']:.1f}% della supply (> {fc.max_bundle_pct}%)")
    if f["creator_sold_pct"] > 50:
        hard.append(f"il creatore ha gia' venduto {f['creator_sold_pct']:.0f}% della sua quota")
    if f["age_s"] > fc.max_age_s:
        hard.append("token troppo vecchio per le strategie early")
    if f["progress_pct"] >= 99.9:
        hard.append("curva completata (migrazione)")
    if f.get("creator_prev_rugs", 0) >= 3 and f.get("creator_rug_rate", 0) >= 0.6:
        hard.append(f"creatore con storico di rug ({f['creator_prev_rugs']} su {f['creator_prev_tokens']} token)")
    if hard:
        return "reject", hard
    soft = []
    if f["age_s"] < fc.min_age_s:
        soft.append(f"eta' {f['age_s']:.0f}s < {fc.min_age_s:.0f}s")
    if f["n_trades"] < fc.min_trades:
        soft.append(f"solo {f['n_trades']} trade")
    if f["unique_buyers"] < fc.min_unique_buyers:
        soft.append(f"solo {f['unique_buyers']} compratori unici")
    if f["real_sol"] < fc.min_real_sol:
        soft.append(f"liquidita' reale {f['real_sol']:.2f} SOL < {fc.min_real_sol}")
    if f["progress_pct"] > fc.max_progress_pct:
        soft.append(f"curva al {f['progress_pct']:.0f}% (vicina alla graduation)")
    if f["creator_hold_pct"] > fc.max_creator_hold_pct:
        soft.append(f"creatore detiene {f['creator_hold_pct']:.1f}%")
    if f["top10_pct"] > fc.max_top10_pct:
        soft.append(f"top10 wallet {f['top10_pct']:.1f}%")
    if soft:
        return "wait", soft
    return "pass", ["requisiti minimi superati"]


def critical_risks(f: dict, deep: dict) -> list[str]:
    out = []
    mc = deep.get("mint_check") or {}
    if mc.get("ok"):
        if mc.get("mint_authority"):
            out.append("mint authority attiva: si possono creare nuovi token")
        if mc.get("freeze_authority"):
            out.append("freeze authority attiva: i tuoi token possono essere congelati")
        for d in mc.get("dangerous_extensions") or []:
            out.append(f"estensione Token-2022 pericolosa: {d}")
    rc = deep.get("rugcheck") or {}
    for d in rc.get("danger") or []:
        out.append(f"RugCheck danger: {d}")
    if f["creator_sold_pct"] > 50:
        out.append("dump del creatore")
    if f["n_trades"] > 30 and f["sellers_non_creator"] == 0:
        out.append("nessuna vendita riuscita da wallet terzi: possibile honeypot")
    if f["bundle_pct"] > 20:
        out.append(f"acquisti coordinati al lancio ({f['bundle_pct']:.1f}% supply)")
    if f.get("creator_prev_rugs", 0) >= 3 and f.get("creator_rug_rate", 0) >= 0.6:
        out.append(f"creatore con storico di rug ({f['creator_prev_rugs']} su {f['creator_prev_tokens']})")
    if f.get("linked_early_wallets", 0) >= 6:
        out.append(f"{f['linked_early_wallets']} dei primi compratori operano insieme abitualmente (gruppo coordinato)")
    return out


def score_token(f: dict, deep: dict, sc) -> dict:
    pos, neg = [], []
    comp = {}

    # MOMENTUM
    r60, r300 = f["ret_60s"], f["ret_300s"]
    m = 0.55 * _bump(r60, -10, 8, 60, 200) + 0.25 * _bump(r300, -20, 15, 150, 500)
    m += 0.12 if f["higher_lows"] else 0
    m += 0.08 if f["breakout"] else 0
    comp["momentum"] = _clip(m)
    if r60 is not None and r60 > 120:
        neg.append(f"prezzo gia' +{r60:.0f}% nell'ultimo minuto: rischio di comprare sul massimo")
    elif r60 is not None and r60 > 8:
        pos.append(f"momentum positivo (+{r60:.0f}% in 60s)")
    if f["higher_lows"]:
        pos.append("minimi crescenti")

    # COMPRATORI
    b = 0.5 * _logscale(f["buyers_60s"], 3, 40) + 0.3 * _logscale(f["unique_buyers"], 8, 150) + \
        0.2 * _clip((f["buy_growth"] - 1) / 2)
    comp["buyers"] = _clip(b)
    if f["buyers_60s"] >= 10:
        pos.append(f"{f['buyers_60s']} compratori unici nell'ultimo minuto")

    # LIQUIDITA'
    liq = _logscale(f["real_sol"], 3, 60)
    comp["liquidity"] = liq
    if f["real_sol"] < 5:
        neg.append(f"liquidita' sottile ({f['real_sol']:.1f} SOL reali)")

    # WALLET / DISTRIBUZIONE
    wl = 1.0
    wl -= _clip((f["top10_pct"] - 15) / 30) * 0.35
    wl -= _clip((f["creator_hold_pct"] - 3) / 10) * 0.2
    wl -= _clip(f["bundle_pct"] / 20) * 0.25
    wl -= _clip((f["tx_per_wallet"] - 2.5) / 4) * 0.1
    wl -= _clip((f["small_buy_share"] - 0.4) / 0.5) * 0.1
    wl += _clip(f["smart_wallets_holding"] / 4) * 0.3
    wl -= _clip(f.get("linked_early_pairs", 0) / 6) * 0.25
    fresh = f.get("fresh_early_share")
    if fresh is not None:
        wl -= _clip((fresh - 0.4) / 0.4) * 0.15
    wl -= _clip(f.get("creator_rug_rate", 0) * min(1, f.get("creator_prev_tokens", 0) / 3)) * 0.25
    if f.get("creator_prev_tokens", 0) >= 3:   # dai dati osservati: -15% medio in 5 minuti
        wl -= 0.2
    comp["wallets"] = _clip(wl)
    if f.get("linked_early_pairs", 0) >= 2:
        neg.append(f"{f['linked_early_pairs']} coppie di primi compratori gia' viste operare insieme")
    if fresh is not None and fresh > 0.6:
        neg.append(f"{fresh * 100:.0f}% dei primi compratori sono wallet nuovi")
    if f.get("creator_prev_tokens", 0) >= 1:
        msg = (f"creatore: {f['creator_prev_tokens']} token precedenti, {f.get('creator_prev_rugs', 0)} rug, "
               f"{f.get('creator_prev_graduated', 0)} completati")
        (neg if f.get("creator_prev_rugs", 0) else pos).append(msg)
    if f.get("creator_launches_24h", 0) >= 5:
        neg.append(f"creatore seriale: {f['creator_launches_24h']} lanci in 24h")
    if f["smart_wallets_holding"]:
        pos.append(f"{f['smart_wallets_holding']} wallet con storico positivo detengono il token")
    if f["top10_pct"] > 30:
        neg.append(f"concentrazione alta: top10 = {f['top10_pct']:.0f}%")
    if f["tx_per_wallet"] > 5:
        neg.append("molte transazioni per wallet: possibile volume artificiale")
    if f["small_buy_share"] > 0.6:
        neg.append("molti micro-acquisti: possibili bot di volume")

    # FLUSSO
    fl = 0.45 * _clip((f["buy_sell_ratio_60s"] - 1) / 2) + 0.35 * _clip(f["net_flow_30s"] / 3) + \
        0.2 * _clip((f["vol_accel"] - 1) / 3)
    comp["flow"] = _clip(fl)
    if f["buy_sell_ratio_60s"] >= 1.5:
        pos.append(f"acquisti/vendite = {f['buy_sell_ratio_60s']:.1f}x")
    if f["net_flow_30s"] < 0:
        neg.append(f"flusso netto negativo ({f['net_flow_30s']:.2f} SOL in 30s)")

    # SENTIMENT (minimo nell'MVP: link social dichiarati, profilo DexScreener)
    md = deep.get("metadata") or {}
    dx = deep.get("dex") or {}
    s = 0.3
    if md.get("ok"):
        s = 0.2 + 0.3 * md.get("twitter", False) + 0.25 * md.get("telegram", False) + 0.25 * md.get("website", False)
    if dx.get("socials"):
        s += 0.1
    comp["sentiment"] = _clip(s)
    if dx.get("boosts"):
        neg.append("boost a pagamento su DexScreener: promozione artificiale")

    # TIMING
    t = _bump(f["age_s"] / 60, 0.2, 1.0, 12, 60) * 0.5 + _clip(1 - f["drawdown_from_ath_pct"] / 40) * 0.3 + \
        _clip(f["continuity"]) * 0.2
    comp["timing"] = _clip(t)
    if f["drawdown_from_ath_pct"] > 35:
        neg.append(f"{f['drawdown_from_ath_pct']:.0f}% sotto il massimo")

    w = sc.weights
    raw = sum(w.get(k, 0) * v for k, v in comp.items()) / max(1e-9, sum(w.values()))
    penalty = 0.0
    if r60 is not None and r60 > 150:
        penalty += 0.12
    if f["volatility_pct"] > 25:
        penalty += 0.06
        neg.append("volatilita' estrema")
    if f["creator_sells"] > 0:
        penalty += 0.05
        neg.append(f"il creatore ha venduto ({f['creator_sold_pct']:.0f}% della quota)")
    rc = deep.get("rugcheck") or {}
    if rc.get("warn"):
        penalty += 0.02 * min(5, len(rc["warn"]))
    if f.get("creator_launches_24h", 0) >= 5:
        penalty += 0.05
    if f.get("gap_suspected"):
        penalty += 0.03
        neg.append("possibile buco nei dati dopo una riconnessione")
    score = round(_clip(raw - penalty) * 100, 1)

    crit = critical_risks(f, deep)
    if crit:
        cls = CLASSES[4]
    elif score >= sc.very_interesting:
        cls = CLASSES[0]
    elif score >= sc.interesting:
        cls = CLASSES[1]
    elif score >= sc.watch:
        cls = CLASSES[2]
    elif score >= sc.high_risk:
        cls = CLASSES[3]
    else:
        cls = CLASSES[4]
    return {"score": score, "class": cls, "components": {k: round(v, 3) for k, v in comp.items()},
            "critical": crit, "positives": pos, "negatives": neg}
