"""Viste JSON per la dashboard: tutte calcolate dallo stato reale del motore e dal database."""
from __future__ import annotations

from ..core import curve
from ..learning.report import excursion_report, observation_report, trades_report


def _usd(engine, sol):
    return sol * (engine.health.sol_usd or 0)


def summary(engine):
    pf = engine.portfolio
    h = engine.health.to_dict()
    out = {"health": h, "counters": engine.counters, "uptime_s": engine.clock.now() - engine.started_ts,
           "paper_trading_only": True, "wallets": engine.wallets.summary(),
           "tokens_in_memory": len(engine.tokens)}
    if not pf:
        out["portfolio"] = None
        return out
    eq = engine.equity_sol()
    open_val = eq - pf.cash
    today = engine.db.query("SELECT COALESCE(SUM(pnl_sol),0) s FROM trades WHERE exit_ts >= ?",
                            (engine.clock.now() - (engine.clock.now() % 86400),))[0]["s"]
    out["portfolio"] = {
        "equity_sol": eq, "equity_usd": _usd(engine, eq),
        "cash_sol": pf.cash, "cash_usd": _usd(engine, pf.cash),
        "open_value_sol": open_val, "open_value_usd": _usd(engine, open_val),
        "pnl_sol": eq - pf.initial_sol, "pnl_usd_at_current_sol": _usd(engine, eq) - pf.initial_usd,
        "return_pct_sol": (eq / pf.initial_sol - 1) * 100,
        "today_realized_sol": today, "today_realized_usd": _usd(engine, today),
        "initial_usd": pf.initial_usd, "initial_sol": pf.initial_sol,
        "trades_closed": pf.n_closed, "win_rate": (pf.n_wins / pf.n_closed) if pf.n_closed else None,
        "max_drawdown_pct": pf.max_dd_pct, "fees_total_sol": pf.fees_total, "failed_tx": pf.failed_tx,
        "consec_losses": pf.consec_losses, "halted": pf.halted_reason,
        "cooldown_s": max(0, pf.cooldown_until - engine.clock.now()),
        "open_positions": len(pf.positions),
    }
    out["equity_curve"] = engine.db.query(
        "SELECT ts, equity_sol, equity_usd FROM equity ORDER BY ts DESC LIMIT 720")[::-1]
    return out


def scanner(engine, limit=120):
    now = engine.clock.now()
    rows = []
    for st in engine.tokens.values():
        if st.n_trades == 0:
            continue
        rec = [r for r in st.trades if now - r.t <= 300]
        rows.append({
            "mint": st.mint, "symbol": st.symbol, "name": st.name, "age_s": now - st.created_ts,
            "price_sol": st.price, "mcap_usd": _usd(engine, st.mcap_sol), "real_sol": st.real_sol,
            "progress": st.progress, "vol5m_sol": sum(r.sol for r in rec), "buyers": len(st.buyers),
            "sellers": len(st.sellers), "trades": st.n_trades, "score": st.score, "class": st.classification,
            "stage": st.stage, "reason": st.last_reason, "risk_flags": st.risk_flags,
            "last_trade_age_s": now - st.last_trade_ts if st.last_trade_ts else None,
            "sources": sorted(st.sources),
        })
    rows.sort(key=lambda r: (r["score"] is not None, r["score"] or 0, -r["age_s"]), reverse=True)
    return rows[:limit]


def positions(engine):
    pf = engine.portfolio
    out = []
    if not pf:
        return out
    fee = engine.cfg.fees.curve_fee_pct
    for m, p in pf.positions.items():
        st = engine.tokens.get(m)
        net = curve.quote_sell(st.vsol, st.vtok, st.rsol, p.tokens, fee)[0] if st else 0
        value = net + p.rent_sol - engine.executor.tx_fee()
        unreal = p.realized_sol + value - p.cost_sol
        ex = dict(engine.cfg.exits.__dict__)
        ex.update(p.exit_cfg or {})
        nxt = [f"+{l:.0f}%" for i, (l, _) in enumerate(ex["take_profit_levels"]) if i not in p.tp_done]
        out.append({
            "mint": m, "symbol": p.symbol, "strategy": p.strategy, "entry_px": p.entry_px,
            "price": st.price if st else None, "mark_px": p.last_mark_px, "tokens": p.tokens / curve.TOKEN_UNIT,
            "cost_sol": p.cost_sol, "value_sol": value, "pnl_sol": unreal,
            "pnl_pct": unreal / p.cost_sol * 100 if p.cost_sol else 0, "pnl_usd": _usd(engine, unreal),
            "stop_px": p.stop_px, "peak_gain_pct": p.peak_gain_pct, "next_targets": nxt,
            "trailing_active": p.peak_gain_pct >= ex["trailing_activate_pct"],
            "held_min": (engine.clock.now() - p.entry_ts) / 60, "reason": p.entry_reason,
            "invalidation": p.invalidation, "pending_sell": p.pending_sell, "score": p.score,
            "data_gap": bool(st and st.gap_suspected),
        })
    return out


def trades(engine, limit=300):
    return engine.db.query("SELECT * FROM trades ORDER BY exit_ts DESC LIMIT ?", (limit,))


def analysis(engine):
    best = [s for s in scanner(engine, 400) if s["score"] is not None and not s["risk_flags"]
            and s["stage"] in ("candidate", "analyzing", "held")][:15]
    for b in best:
        st = engine.tokens.get(b["mint"])
        b["explanation"] = st.explanation if st else []
        b["components"] = None
    decisions = engine.db.query("SELECT * FROM decisions ORDER BY ts DESC LIMIT 80")
    strat_modes = dict(engine.cfg.strategies.__dict__)
    return {
        "best": best, "decisions": decisions, "strategies": strat_modes,
        "trades_report": trades_report(engine.db),
        "observations": observation_report(engine.db, "r15m"),
        "excursions": excursion_report(engine.db),
        "smart_wallets": engine.wallets.top(10),
        "changelog": engine.db.query("SELECT * FROM changelog ORDER BY ts DESC LIMIT 30"),
        "learning": engine.db.kv_get("learning_report", {}) or {},
        "model": ({"versione": engine.model.version, "soglia": engine.model.threshold,
                   "metriche": engine.model.metrics, "pesi": engine.model.top_weights()}
                  if engine.model else None),
        "creators": engine.creators.summary(), "clusters": engine.cobuy.summary(),
        "learning_status": ("Ogni token analizzato e ogni segnale vengono misurati a 1/5/15/30 minuti. Ogni "
                            f"{engine.cfg.learning.retrain_every_h:.0f}h il modello viene riaddestrato e validato sul "
                            "periodo piu' recente (mai visto in addestramento); le strategie vengono promosse o "
                            "retrocesse solo con campioni sufficienti e confronto con la baseline casuale."),
    }


def risk(engine):
    now = engine.clock.now()
    danger = []
    for st in engine.tokens.values():
        if st.risk_flags or (st.creator_sells and now - st.last_trade_ts < 600):
            danger.append({"mint": st.mint, "symbol": st.symbol, "flags": st.risk_flags or [],
                           "creator_sold_pct": (st.creator_sold / st.creator_max_hold * 100)
                           if st.creator_max_hold else 0, "score": st.score})
    danger.sort(key=lambda d: len(d["flags"]), reverse=True)
    pf = engine.portfolio
    expo = {}
    if pf:
        eq = engine.equity_sol()
        vals = [p for p in positions(engine)]
        expo = {
            "exposure_pct": sum(v["value_sol"] for v in vals) / eq * 100 if eq else 0,
            "largest_position_pct": max([v["value_sol"] for v in vals], default=0) / eq * 100 if eq else 0,
            "positions": len(vals), "max_positions": engine.cfg.risk.max_open_positions,
            "cash_reserve_pct": engine.cfg.risk.cash_reserve_pct, "drawdown_max_pct": pf.max_dd_pct,
            "drawdown_limit_pct": engine.cfg.risk.max_drawdown_pct, "halted": pf.halted_reason,
            "daily_loss_limit_pct": engine.cfg.risk.daily_loss_limit_pct,
        }
    alerts = [f for f in engine.feed if f["type"] in ("ALERT", "FAIL")][:40]
    return {"dangerous_tokens": danger[:60], "liquidity_alerts": list(engine.liq_alerts)[:40],
            "portfolio": expo, "alerts": alerts}
