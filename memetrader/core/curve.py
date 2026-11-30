"""Matematica della bonding curve di pump.fun (prodotto costante su riserve virtuali).

Prezzo (SOL per token intero) = (vsol / 1e9) / (vtok / 1e6).
Le quotazioni includono la fee della curva. Sono deterministiche e verificabili:
ogni TradeEvent on-chain riporta le riserve aggiornate.
"""
from __future__ import annotations

LAMPORTS = 1_000_000_000
TOKEN_UNIT = 1_000_000
TOTAL_SUPPLY_RAW = 1_000_000_000 * TOKEN_UNIT
INITIAL_VTOK = 1_073_000_000 * TOKEN_UNIT
INITIAL_VSOL = 30 * LAMPORTS
INITIAL_RTOK = 793_100_000 * TOKEN_UNIT


def price_sol(vsol: int, vtok: int) -> float:
    if vtok <= 0:
        return 0.0
    return (vsol / LAMPORTS) / (vtok / TOKEN_UNIT)


def mcap_sol(vsol: int, vtok: int) -> float:
    return price_sol(vsol, vtok) * (TOTAL_SUPPLY_RAW / TOKEN_UNIT)


def progress_pct(rtok: int) -> float:
    return max(0.0, min(100.0, (1 - rtok / INITIAL_RTOK) * 100))


def quote_buy(vsol: int, vtok: int, rtok: int, sol_in_total: float, fee_pct: float):
    """Spendo sol_in_total SOL (fee inclusa). Ritorna (token_raw_out, prezzo_medio, impatto_pct)."""
    net_lamports = int(sol_in_total * LAMPORTS / (1 + fee_pct / 100))
    if net_lamports <= 0 or vtok <= 0:
        return 0, 0.0, 0.0
    out = vtok - (vsol * vtok) // (vsol + net_lamports)
    out = min(out, rtok)
    if out <= 0:
        return 0, 0.0, 0.0
    avg = sol_in_total / (out / TOKEN_UNIT)
    spot = price_sol(vsol, vtok)
    impact = (avg / spot - 1) * 100 if spot > 0 else 0.0
    return out, avg, impact


def quote_sell(vsol: int, vtok: int, rsol: int, token_raw_in: int, fee_pct: float):
    """Vendo token_raw_in. Ritorna (sol_netto, prezzo_medio, impatto_pct)."""
    if token_raw_in <= 0:
        return 0.0, 0.0, 0.0
    gross = (vsol * token_raw_in) // (vtok + token_raw_in)
    gross = min(gross, rsol)  # la curva non puo' pagare piu' SOL reali di quelli che ha
    net = gross * (1 - fee_pct / 100) / LAMPORTS
    avg = net / (token_raw_in / TOKEN_UNIT)
    spot = price_sol(vsol, vtok)
    impact = (1 - avg / spot) * 100 if spot > 0 else 0.0
    return net, avg, impact


def apply_buy(vsol, vtok, rsol, rtok, net_lamports):
    out = vtok - (vsol * vtok) // (vsol + net_lamports)
    return vsol + net_lamports, vtok - out, rsol + net_lamports, rtok - out, out
