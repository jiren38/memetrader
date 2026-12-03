"""Orchestratore: Discovery -> Rapid filter -> Deep analysis -> Decision -> Paper execution -> Monitoring -> Learning.

Tutto e' guidato dagli eventi: ogni trade on-chain aggiorna lo stato del token e, se serve,
innesca la valutazione o la gestione della posizione. Un ciclo di 'tick' gestisce gli ordini
in latenza, le uscite temporali, la salute delle fonti e le statistiche.
"""
from __future__ import annotations

import asyncio
import dataclasses
import gzip
import json
import logging
import os
import time
from collections import deque

from .analysis.scoring import rapid_filter, score_token
from .core import curve
from .core.events import CurveComplete, TokenCreated, Trade
from .core.health import Health
from .core.clusters import EARLY_N, CoBuyBook
from .core.creators import CreatorBook
from .core.token_state import TokenState
from .core.wallets import WalletBook
from .learning.tracker import ObservationTracker
from .safety import PAPER_TRADING_ONLY
from .strategies.rules import DEFAULT_PARAMS as STRATEGY_DEFAULTS
from .strategies.rules import STRATEGIES
from .trading.paper import PaperExecutor, Portfolio, Position, RiskManager, exit_decision

log = logging.getLogger("engine")


class EventRecorder:
    """Salva gli eventi grezzi (per backtest/replay futuri), un file .jsonl.gz all'ora."""

    def __init__(self, folder: str):
        self.folder = folder
        os.makedirs(folder, exist_ok=True)
        self.fh = None
        self.hour = None

    def write(self, kind: str, obj):
        d = dataclasses.asdict(obj) if dataclasses.is_dataclass(obj) else obj
        h = time.strftime("%Y%m%d_%H", time.gmtime(d.get("recv_ts") or time.time()))
        if h != self.hour:
            if self.fh:
                self.fh.close()
            self.fh = gzip.open(os.path.join(self.folder, f"events_{h}.jsonl.gz"), "at", encoding="utf-8")
            self.hour = h
        self.fh.write(json.dumps({"k": kind, **d}, separators=(",", ":")) + "\n")

    def close(self):
        if self.fh:
            self.fh.close()

    def cleanup(self, retention_days: float, now: float | None = None) -> int:
        """Cancella le registrazioni piu' vecchie del periodo di conservazione (protegge il disco)."""
        import glob as _glob
        now = now or time.time()
        removed = 0
        for fp in _glob.glob(os.path.join(self.folder, "events_*.jsonl.gz")):
            try:
                if now - os.path.getmtime(fp) > retention_days * 86400:
                    os.remove(fp)
                    removed += 1
            except OSError:
                pass
        return removed


class Engine:
    def __init__(self, cfg, clock, db, rest=None, recorder: EventRecorder | None = None, executor=None):
        assert PAPER_TRADING_ONLY is True
        self.cfg = cfg
        self.clock = clock
        self.db = db
        self.rest = rest
        self.recorder = recorder
        self.health = Health(clock, cfg.sources.stream_stale_after_s, cfg.sources.sol_price_stale_after_s,
                             cfg.sources.max_data_lag_s)
        self.tokens: dict[str, TokenState] = {}
        self.wallets = WalletBook()
        self.creators = CreatorBook(db)
        self.cobuy = CoBuyBook()
        self._load_books()
        self.model = None   # modello appreso (learning/model.py), caricato dal gestore promozioni
        self.tracker = ObservationTracker(db, clock)
        self.executor = executor or PaperExecutor(cfg, clock)
        self.risk = RiskManager(cfg)
        self.portfolio: Portfolio | None = None
        self.feed: deque = deque(maxlen=400)
        self.counters = {"discovered": 0, "trades_seen": 0, "rapid_pass": 0, "rapid_reject": 0, "deep_done": 0,
                         "signals": 0, "shadow_signals": 0, "buys": 0, "sells": 0, "failed_tx": 0, "skipped": 0}
        self.started_ts = clock.now()
        self._last = {"tick1": 0.0, "equity": 0.0, "tracker": 0.0, "prune": 0.0, "persist": 0.0, "commit": 0.0}
        self._deep_tasks: set = set()
        self.liq_alerts: deque = deque(maxlen=100)
        self._restore()

    # ------------------------------------------------------------------ stato persistente
    def _restore(self):
        d = self.db.kv_get("portfolio")
        if d:
            try:
                self.portfolio = Portfolio.from_dict(d)
                for m, pos in self.portfolio.positions.items():
                    snap = self.db.kv_get(f"posstate:{m}") or {}
                    st = TokenState(mint=m, symbol=pos.symbol, created_ts=snap.get("created_ts", 0))
                    for k in ("vsol", "vtok", "rsol", "rtok", "creator"):
                        if k in snap:
                            setattr(st, k, snap[k])
                    st.gap_suspected = True
                    st.stage = "held"
                    self.tokens[m] = st
                    pos.pending_sell = False
                self._note("SYSTEM", f"Portafoglio ripristinato: {len(self.portfolio.positions)} posizioni aperte "
                                     "(prezzi riallineati al prossimo trade on-chain)")
            except Exception as e:
                log.error("ripristino portafoglio fallito: %s", e)
                self.portfolio = None

    def init_portfolio(self, sol_usd: float):
        if self.portfolio is None:
            usd = self.cfg.risk.initial_capital_usd
            self.portfolio = Portfolio(initial_sol=usd / sol_usd, initial_usd=usd)
            self.db.log_change(self.clock.now(), "portfolio_init",
                               f"capitale iniziale {usd} USD = {usd / sol_usd:.4f} SOL @ {sol_usd:.2f}")
            self._note("SYSTEM", f"Portafoglio virtuale creato: {usd:.0f} $ = {usd / sol_usd:.4f} SOL")
            self.persist()

    def reset_portfolio(self, sol_usd: float):
        self.portfolio = None
        self.db.kv_set("portfolio", None)
        self.init_portfolio(sol_usd)

    def persist(self):
        if self.portfolio:
            self.db.kv_set("portfolio", self.portfolio.to_dict())
            for m in self.portfolio.positions:
                st = self.tokens.get(m)
                if st:
                    self.db.kv_set(f"posstate:{m}", {"vsol": st.vsol, "vtok": st.vtok, "rsol": st.rsol,
                                                     "rtok": st.rtok, "creator": st.creator,
                                                     "created_ts": st.created_ts})

    # ------------------------------------------------------------------ memoria tra sessioni
    def _load_books(self):
        """Ricarica smart wallet, coppie di wallet coordinati e prime apparizioni dei wallet,
        cosi' anche sessioni brevi accumulano conoscenza nel tempo."""
        from .core.wallets import WalletStats
        for r in self.db.query("SELECT * FROM wallet_stats"):
            self.wallets.stats[r["wallet"]] = WalletStats(r["closed"], r["wins"], r["pnl_sol"], r["last_ts"])
        for r in self.db.query("SELECT a, b, n FROM wallet_pairs"):
            self.cobuy.pairs[(r["a"], r["b"])] = r["n"]
        rows = self.db.query("SELECT wallet, ts FROM wallet_seen")
        for r in rows:
            self.cobuy.first_seen[r["wallet"]] = r["ts"]
        if rows:
            self.cobuy.started = min(r["ts"] for r in rows)
        self._seen_saved = set(self.cobuy.first_seen)

    def persist_books(self):
        c = self.db.conn
        c.executemany("INSERT INTO wallet_stats(wallet,closed,wins,pnl_sol,last_ts) VALUES(?,?,?,?,?) "
                      "ON CONFLICT(wallet) DO UPDATE SET closed=excluded.closed, wins=excluded.wins, "
                      "pnl_sol=excluded.pnl_sol, last_ts=excluded.last_ts",
                      [(w, s.closed, s.wins, s.pnl_sol, s.last_ts) for w, s in self.wallets.stats.items()
                       if s.closed >= 2])
        c.executemany("INSERT INTO wallet_pairs(a,b,n) VALUES(?,?,?) ON CONFLICT(a,b) DO UPDATE SET n=excluded.n",
                      [(a, b, n) for (a, b), n in self.cobuy.pairs.items() if n >= 2])
        new = [(w, t) for w, t in self.cobuy.first_seen.items() if w not in self._seen_saved]
        c.executemany("INSERT OR IGNORE INTO wallet_seen(wallet, ts) VALUES(?,?)", new)
        self._seen_saved.update(w for w, _ in new)
        c.execute("DELETE FROM wallet_seen WHERE ts < ?", (self.clock.now() - 7 * 86400,))
        self.db.commit()

    # ------------------------------------------------------------------ notifiche
    def _note(self, kind: str, text: str, **details):
        item = {"ts": self.clock.now(), "type": kind, "text": text, **details}
        self.feed.appendleft(item)
        log.info("[%s] %s", kind, text)

    # ------------------------------------------------------------------ eventi
    def submit(self, ev):
        if self.recorder and self.cfg.sources.record_events:
            try:
                self.recorder.write(type(ev).__name__, ev)
            except Exception:
                pass
        if isinstance(ev, Trade):
            self.on_trade(ev)
        elif isinstance(ev, TokenCreated):
            self.on_created(ev)
        elif isinstance(ev, CurveComplete):
            self.on_complete(ev)

    def on_created(self, ev: TokenCreated):
        st = self.tokens.get(ev.mint)
        if st:
            st.sources.add(ev.source)
            return
        st = TokenState.from_created(ev)
        st.created_ts = min(st.created_ts, ev.recv_ts) if st.created_ts else ev.recv_ts
        self.tokens[ev.mint] = st
        self.counters["discovered"] += 1
        self.creators.on_launch(st.creator, st.created_ts)
        self.db.upsert_token({"mint": ev.mint, "symbol": ev.symbol, "name": ev.name, "creator": ev.creator,
                              "created_ts": st.created_ts, "first_seen_ts": ev.recv_ts, "sources": ev.source,
                              "final_stage": "discovered", "best_score": None})

    def on_trade(self, tr: Trade):
        self.counters["trades_seen"] += 1
        self.wallets.on_trade(tr.user, tr.mint, tr.is_buy, tr.sol_amount / curve.LAMPORTS, tr.token_amount,
                              tr.recv_ts)
        self.cobuy.seen(tr.user, tr.recv_ts)
        st = self.tokens.get(tr.mint)
        if st is None:
            return  # token nato prima dell'avvio: storia incompleta, non lo valutiamo
        prev_rsol = st.rsol
        st.apply_trade(tr)
        self._track_outcome(st)
        if not st.cobuy_registered and len(st.first_buyers) >= EARLY_N:
            st.cobuy_registered = True
            self.cobuy.register_token([u for u in st.first_buyers if u != st.creator])
        if prev_rsol > 2 * curve.LAMPORTS and st.rsol < prev_rsol * 0.7:
            self.liq_alerts.appendleft({"ts": self.clock.now(), "mint": st.mint, "symbol": st.symbol,
                                        "text": f"liquidita' reale scesa da {prev_rsol / 1e9:.1f} a "
                                                f"{st.rsol / 1e9:.1f} SOL in un solo trade"})
        pf = self.portfolio
        if pf and tr.mint in pf.positions:
            self.manage_position(st)
        elif st.stage in ("discovered", "analyzing", "candidate") and \
                self.clock.now() - st.last_eval_ts >= 1.0:
            self.evaluate(st)

    def on_complete(self, ev: CurveComplete):
        st = self.tokens.get(ev.mint)
        if not st:
            return
        st.complete = True
        self._track_outcome(st)
        if self.portfolio and ev.mint in self.portfolio.positions:
            self._close_migrated(st)

    # ------------------------------------------------------------------ storico creatori
    def _track_outcome(self, st: TokenState, final: bool = False):
        if st.outcome_recorded:
            return
        sold_pct = st.creator_sold / st.creator_max_hold * 100 if st.creator_max_hold else 0
        crashed = st.ath_price > 2 * curve.price_sol(curve.INITIAL_VSOL, curve.INITIAL_VTOK) and \
            st.price < st.ath_price * 0.15
        outcome = None
        if sold_pct > 50 or crashed:
            outcome = "rug"
        elif st.complete:
            outcome = "graduated"
        elif final:
            outcome = "faded"
        if outcome:
            st.outcome_recorded = True
            self.creators.on_outcome(st.creator, outcome)

    def features(self, st: TokenState, now: float | None = None) -> dict:
        now = self.clock.now() if now is None else now
        f = st.features(now, self.wallets)
        f.update(self.creators.features(st.creator, now))
        f.update(self.cobuy.features(st.first_buyers, st.creator, now, st.created_ts, st.cobuy_registered))
        return f

    # ------------------------------------------------------------------ valutazione
    def evaluate(self, st: TokenState):
        now = self.clock.now()
        st.last_eval_ts = now
        f = self.features(st, now)
        self._snapshot(st, f)
        quiet_live = self._quiet_early_check(st, f)
        status, reasons = rapid_filter(f, self.cfg.filters)
        if quiet_live and status == "wait":
            status = "pass"   # il token tranquillo e' interessante proprio perche' ancora poco attivo
        if status == "reject":
            st.stage = "filtered_out"
            st.last_reason = "; ".join(reasons)
            self.counters["rapid_reject"] += 1
            self._decision(st, "SCARTATO (filtro rapido)", None, reasons)
            return
        if status == "wait":
            st.last_reason = "in osservazione: " + "; ".join(reasons)
            return
        if not st.deep_requested:
            st.deep_requested = True
            st.stage = "analyzing"
            self.counters["rapid_pass"] += 1
            self._start_deep(st)
            return
        if not st.deep.get("done"):
            return
        self._score_and_decide(st, f)

    def _quiet_early_check(self, st: TokenState, f: dict) -> bool:
        mode = getattr(self.cfg.strategies, "quiet_early", "off")
        if mode == "off":
            return False
        from .strategies.rules import quiet_early_conditions
        p = {**STRATEGY_DEFAULTS["quiet_early"], **(self.cfg.strategy_params.get("quiet_early") or {})}
        if not quiet_early_conditions(f, p):
            return False
        if mode == "shadow":
            key = ("quiet_early", st.mint)
            seen = self.__dict__.setdefault("_shadow_seen", set())
            if key not in seen:
                seen.add(key)
                self.counters["shadow_signals"] += 1
                self.tracker.record(st, "signal", "quiet_early", {"score": st.score, "class": st.classification}, f)
            return False
        return True

    def _snapshot(self, st: TokenState, f: dict):
        """Una 'fotografia' per ogni token con un minimo di attivita', anche se poi viene scartato:
        per imparare cosa distingue i token che salgono servono anche quelli che muoiono."""
        if st.snapshot_logged or f["age_s"] < 45 or st.n_trades < 5:
            return
        st.snapshot_logged = True
        self.counters["snapshots"] = self.counters.get("snapshots", 0) + 1
        self.tracker.record(st, "snapshot", None, score_token(f, st.deep or {}, self.cfg.scoring), f)

    def _start_deep(self, st: TokenState):
        if self.rest is None:
            st.deep = {"done": True, "mint_check": {"ok": False, "error": "fonte REST non configurata"}}
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            st.deep = {"done": True}
            return
        t = loop.create_task(self._deep(st))
        self._deep_tasks.add(t)
        t.add_done_callback(self._deep_tasks.discard)

    async def _deep(self, st: TokenState):
        async def guard(coro, timeout=12):
            try:
                return await asyncio.wait_for(coro, timeout)
            except Exception as e:
                return {"ok": False, "error": f"{type(e).__name__}"}
        mc, rc, dx, md = await asyncio.gather(
            guard(self.rest.mint_check(st.mint)), guard(self.rest.rugcheck(st.mint)),
            guard(self.rest.dex_token(st.mint)), guard(self.rest.metadata(st.uri), 6))
        if not mc.get("ok"):
            await asyncio.sleep(3)
            mc = await guard(self.rest.mint_check(st.mint))
        st.deep = {"done": True, "mint_check": mc, "rugcheck": rc, "dex": dx, "metadata": md,
                   "ts": self.clock.now()}
        self.counters["deep_done"] += 1
        if self.recorder and self.cfg.sources.record_events:
            try:
                self.recorder.write("Deep", {"mint": st.mint, "recv_ts": self.clock.now(), "deep": st.deep})
            except Exception:
                pass
        self.evaluate(st)

    def _score_and_decide(self, st: TokenState, f: dict):
        s = score_token(f, st.deep, self.cfg.scoring)
        first = st.score is None
        st.score, st.classification = s["score"], s["class"]
        st.risk_flags = s["critical"]
        st.explanation = s["positives"] + [f"⚠ {n}" for n in s["negatives"]]
        if first:
            self.tracker.record(st, "scored", None, s, f)
            self.db.upsert_token({"mint": st.mint, "symbol": st.symbol, "name": st.name, "creator": st.creator,
                                  "created_ts": st.created_ts, "first_seen_ts": st.created_ts,
                                  "sources": ",".join(sorted(st.sources)), "final_stage": "analyzed",
                                  "best_score": s["score"]})
        if s["critical"]:
            st.stage = "rejected"
            st.last_reason = "rischi critici: " + "; ".join(s["critical"])
            self._decision(st, "SCARTATO (rischio critico)", None, s["critical"], s)
            return
        mc = st.deep.get("mint_check") or {}
        if self.cfg.filters.require_onchain_mint_check and not mc.get("ok"):
            st.last_reason = "verifica on-chain del mint non disponibile: nessun acquisto senza verifica"
            if first:
                self._decision(st, "ATTESA", None, [st.last_reason], s)
            return
        st.stage = "candidate"
        signals = []
        ctx = {"mint": st.mint, "model": self.model}
        for name, fn in STRATEGIES.items():
            mode = getattr(self.cfg.strategies, name, "off")
            if mode == "off":
                continue
            params = {**STRATEGY_DEFAULTS.get(name, {}), **(self.cfg.strategy_params.get(name) or {})}
            sig = fn(f, s, self.cfg.scoring, params, ctx)
            if "model_p" in ctx:
                st.model_p = ctx["model_p"]
            if sig is None:
                continue
            if mode == "shadow":
                if (name, st.mint) not in getattr(self, "_shadow_seen", set()):
                    self.__dict__.setdefault("_shadow_seen", set()).add((name, st.mint))
                    self.counters["shadow_signals"] += 1
                    self.tracker.record(st, "signal", name, s, f)
                continue
            signals.append(sig)
        if not signals:
            st.last_reason = f"punteggio {s['score']:.0f} ({s['class']}): nessuna strategia attiva soddisfatta"
            return
        sig = max(signals, key=lambda x: x.confidence)
        self.counters["signals"] += 1
        for sg in signals:
            key = (sg.strategy, st.mint)
            if key not in self.__dict__.setdefault("_live_seen", set()):
                self._live_seen.add(key)
                self.tracker.record(st, "signal", sg.strategy, s, f)
        self._try_buy(st, f, s, sig)

    def _decision(self, st, decision, strategy, reasons, s=None):
        self.db.insert("decisions", {"ts": self.clock.now(), "mint": st.mint, "symbol": st.symbol,
                                     "decision": decision, "strategy": strategy,
                                     "score": s["score"] if s else None, "class": s["class"] if s else None,
                                     "reasons": reasons})

    # ------------------------------------------------------------------ acquisti
    def data_ok(self) -> bool:
        return self.health.stream_ok() and self.health.sol_price_ok() and self.health.lag_ok()

    def equity_sol(self) -> float:
        pf = self.portfolio
        if not pf:
            return 0.0
        eq = pf.cash
        fee = self.cfg.fees.curve_fee_pct
        for m, pos in pf.positions.items():
            st = self.tokens.get(m)
            if st:
                net, _, _ = curve.quote_sell(st.vsol, st.vtok, st.rsol, pos.tokens, fee)
                eq += max(0.0, net - self.executor.tx_fee()) + pos.rent_sol
        return eq

    def _try_buy(self, st, f, s, sig):
        pf = self.portfolio
        now = self.clock.now()
        if pf is None or not self.health.sol_price_ok():
            return
        if st.mint in pf.positions or any(o.mint == st.mint and o.side == "buy" for o in self.executor.pending):
            return
        eq = self.equity_sol()
        pend = [o for o in self.executor.pending if o.side == "buy"]
        pend_sol = sum(o.sol_in for o in pend)
        ok, why = self.risk.can_open(pf, st.mint, now, eq, self.data_ok(), len(pend), pend_sol)
        if not ok:
            self.counters["skipped"] += 1
            if st.last_reason != f"segnale {sig.strategy} non eseguito: {why}":
                st.last_reason = f"segnale {sig.strategy} non eseguito: {why}"
                self._decision(st, "SEGNALE NON ESEGUITO", sig.strategy, [why], s)
            return
        size = self.risk.size(pf, eq, sig.confidence, self.health.sol_usd, pend_sol)
        if size <= 0:
            st.last_reason = "dimensione posizione sotto il minimo"
            return
        fee = self.cfg.fees.curve_fee_pct
        out, avg, impact = curve.quote_buy(st.vsol, st.vtok, st.rtok, size, fee)
        price_impact = impact - fee  # impatto puro, separato dalla fee
        if price_impact > self.cfg.risk.max_entry_impact_pct:
            st.last_reason = f"impatto stimato {price_impact:.1f}% troppo alto per la liquidita' disponibile"
            self._decision(st, "SEGNALE NON ESEGUITO", sig.strategy, [st.last_reason], s)
            return
        pf.entries_ts.append(now)
        self.executor.new_order(mint=st.mint, side="buy", sol_in=size, decision_px=avg,
                                decision_value=size, reason="; ".join(sig.reasons),
                                meta={"strategy": sig.strategy, "score": s, "features": f, "spot": st.price,
                                      "invalidation": sig.invalidation, "exit_overrides": sig.exit_overrides,
                                      "confidence": sig.confidence})
        st.last_reason = f"ordine di acquisto inviato ({sig.strategy})"
        self._decision(st, "ACQUISTO", sig.strategy, sig.reasons + s["positives"], s)

    # ------------------------------------------------------------------ esecuzione ordini
    def process_orders(self):
        now = self.clock.now()
        for o in self.executor.due(now):
            if o.side == "buy":
                self._exec_buy(o)
            else:
                self._exec_sell(o)

    def _fill(self, o, st, status, sol=0.0, tokens=0, avg=0.0, impact=0.0, fees=0.0, slip=0.0, note="", pos_id=None):
        self.db.insert("fills", {"ts": self.clock.now(), "mint": o.mint, "symbol": st.symbol if st else "",
                                 "side": o.side, "status": status, "sol": sol, "tokens": tokens, "avg_price": avg,
                                 "decision_price": o.decision_px, "impact_pct": impact,
                                 "latency_ms": (self.clock.now() - o.decision_ts) * 1000, "fees_sol": fees,
                                 "slippage_sol": slip, "note": note, "position_id": pos_id})

    def _exec_buy(self, o):
        pf, st = self.portfolio, self.tokens.get(o.mint)
        fee_tx = self.executor.tx_fee()
        cfg = self.cfg
        if st is None or st.complete:
            self._fill(o, st, "annullato", note="token non piu' disponibile sulla curva")
            return
        if self.executor.fail_roll(self.health.event_rate):
            pf.cash -= fee_tx
            pf.fees_total += fee_tx
            pf.failed_tx += 1
            self.counters["failed_tx"] += 1
            self._fill(o, st, "fallito", fees=fee_tx, note="transazione fallita (simulazione rete)")
            st.last_reason = "acquisto fallito (tx non confermata)"
            self._note("FAIL", f"Acquisto {st.symbol} fallito (tx non confermata). Fee di rete persa.",
                       mint=st.mint)
            return
        out, avg, impact = curve.quote_buy(st.vsol, st.vtok, st.rtok, o.sol_in, cfg.fees.curve_fee_pct)
        tol = cfg.execution.slippage_tolerance_pct
        if out <= 0 or avg > o.decision_px * (1 + tol / 100):
            pf.cash -= fee_tx
            pf.fees_total += fee_tx
            pf.failed_tx += 1
            self.counters["failed_tx"] += 1
            moved = (avg / o.decision_px - 1) * 100 if out > 0 else 0
            self._fill(o, st, "fallito", fees=fee_tx, note=f"slippage {moved:.1f}% oltre la tolleranza {tol}%")
            self._note("FAIL", f"Acquisto {st.symbol} fallito: il prezzo e' salito del {moved:.1f}% durante "
                               f"la latenza (tolleranza {tol}%).", mint=st.mint)
            return
        rent = cfg.fees.ata_rent_sol
        cost = o.sol_in + fee_tx + rent
        if cost > pf.cash:
            self._fill(o, st, "annullato", note="liquidita' insufficiente")
            return
        pf.cash -= cost
        curve_fee = o.sol_in - o.sol_in / (1 + cfg.fees.curve_fee_pct / 100)
        spot0 = o.meta["spot"]
        slip = (o.sol_in - curve_fee) - (out / curve.TOKEN_UNIT) * spot0
        pf.fees_total += fee_tx + curve_fee
        f = o.meta["features"]
        pos = Position(
            id=int(self.clock.now() * 1000) % 10**12, mint=o.mint, symbol=st.symbol, strategy=o.meta["strategy"],
            entry_ts=self.clock.now(), tokens=out, tokens_initial=out, cost_sol=cost,
            entry_px=(o.sol_in + fee_tx) / (out / curve.TOKEN_UNIT), entry_reason=o.reason,
            invalidation=o.meta["invalidation"], score=o.meta["score"]["score"],
            features={k: v for k, v in f.items() if isinstance(v, (int, float, bool)) or v is None},
            exit_cfg=o.meta["exit_overrides"], rent_sol=rent, fees_sol=fee_tx + curve_fee, slippage_sol=slip,
            creator_sold_at_entry=f["creator_sold_pct"],
        )
        pos.peak_mark_px = pos.entry_px
        pf.positions[o.mint] = pos
        st.stage = "held"
        st.last_reason = f"posizione aperta ({pos.strategy})"
        self.counters["buys"] += 1
        sol_usd = self.health.sol_usd or 0
        self._fill(o, st, "eseguito", sol=o.sol_in, tokens=out, avg=avg, impact=impact,
                   fees=fee_tx + curve_fee, slip=slip, pos_id=pos.id)
        ex = dict(cfg.exits.__dict__)
        ex.update(pos.exit_cfg)
        self._note("BUY", f"BUY {st.symbol}", mint=st.mint, details={
            "Token": f"{st.symbol} ({st.mint[:6]}…)",
            "Prezzo di ingresso": f"{avg:.10f} SOL (impatto+fee {impact:.2f}%)",
            "Capitale virtuale": f"{o.sol_in:.4f} SOL ≈ {o.sol_in * sol_usd:.2f} $",
            "Quantita'": f"{out / curve.TOKEN_UNIT:,.0f} token",
            "Punteggio": f"{pos.score:.0f}/100 ({o.meta['score']['class']})",
            "Strategia": pos.strategy,
            "Rischio": f"stop -{ex['stop_loss_pct']:.0f}% ≈ {o.sol_in * ex['stop_loss_pct'] / 100 * sol_usd:.2f} $",
            "Obiettivi": ", ".join(f"+{l:.0f}% ({fr * 100:.0f}%)" for l, fr in ex["take_profit_levels"]) +
                         f"; trailing {ex['trailing_distance_pct']:.0f}% dopo +{ex['trailing_activate_pct']:.0f}%",
            "Motivazione": o.reason,
            "Invalidazione": "; ".join(pos.invalidation),
            "Latenza simulata": f"{(self.clock.now() - o.decision_ts) * 1000:.0f} ms",
        })

    def manage_position(self, st: TokenState):
        pf = self.portfolio
        pos = pf.positions.get(st.mint)
        if pos is None or pos.pending_sell:
            return
        if st.complete:
            self._close_migrated(st)
            return
        if not self.health.stream_ok():
            return  # nessuna decisione su dati obsoleti
        f = self.features(st)
        d = exit_decision(pos, st, f, self.cfg, self.clock.now())
        if d is None:
            return
        frac, reason, urgent = d[0], d[1], d[2]
        tp_idx = d[3] if len(d) > 3 else None
        tokens = pos.tokens if frac >= 0.999 else int(pos.tokens * frac)
        if tokens <= 0:
            return
        net, avg, _ = curve.quote_sell(st.vsol, st.vtok, st.rsol, tokens, self.cfg.fees.curve_fee_pct)
        pos.pending_sell = True
        self.executor.new_order(mint=st.mint, side="sell", tokens=tokens, decision_px=avg, decision_value=net,
                                reason=reason, urgent=urgent, meta={"spot": st.price, "tp_idx": tp_idx})

    def _exec_sell(self, o):
        pf, st = self.portfolio, self.tokens.get(o.mint)
        pos = pf.positions.get(o.mint) if pf else None
        if pos is None or st is None:
            return
        cfg = self.cfg
        fee_tx = self.executor.tx_fee()
        if st.complete:
            pos.pending_sell = False
            self._close_migrated(st)
            return
        tol = 50.0 if o.urgent else cfg.execution.slippage_tolerance_pct
        tokens = min(o.tokens, pos.tokens)
        net, avg, impact = curve.quote_sell(st.vsol, st.vtok, st.rsol, tokens, cfg.fees.curve_fee_pct)
        failed_reason = None
        if self.executor.fail_roll(self.health.event_rate):
            failed_reason = "transazione fallita (simulazione rete)"
        elif net < o.decision_value * (1 - tol / 100):
            failed_reason = f"prezzo sceso oltre la tolleranza ({tol:.0f}%) durante la latenza"
        if failed_reason:
            pf.cash -= fee_tx
            pf.fees_total += fee_tx
            pos.cost_sol += fee_tx
            pos.fees_sol += fee_tx
            pf.failed_tx += 1
            self.counters["failed_tx"] += 1
            self._fill(o, st, "fallito", fees=fee_tx, note=failed_reason, pos_id=pos.id)
            if o.retries < cfg.execution.max_sell_retries:
                o.retries += 1
                o.exec_at = self.clock.now() + self.executor.latency()
                o.decision_value = curve.quote_sell(st.vsol, st.vtok, st.rsol, tokens, cfg.fees.curve_fee_pct)[0]
                self.executor.pending.append(o)
                self._note("FAIL", f"Vendita {st.symbol} fallita ({failed_reason}). Nuovo tentativo "
                                   f"{o.retries}/{cfg.execution.max_sell_retries}.", mint=st.mint)
            else:
                pos.pending_sell = False
                pos.sell_failures += 1
                self._note("ALERT", f"Impossibile vendere {st.symbol} dopo {o.retries + 1} tentativi: "
                                    "la posizione resta aperta e verra' rivalutata.", mint=st.mint)
            return
        gross = net / (1 - cfg.fees.curve_fee_pct / 100)
        curve_fee = gross - net
        slip = (tokens / curve.TOKEN_UNIT) * o.meta["spot"] - gross
        proceeds = net - fee_tx
        pf.cash += proceeds
        pf.fees_total += fee_tx + curve_fee
        pos.realized_sol += proceeds
        pos.fees_sol += fee_tx + curve_fee
        pos.slippage_sol += slip
        pos.tokens -= tokens
        pos.pending_sell = False
        if o.meta.get("tp_idx") is not None:
            pos.tp_done.append(o.meta["tp_idx"])
        pos.partials.append({"ts": self.clock.now(), "tokens": tokens, "sol": proceeds, "reason": o.reason})
        self.counters["sells"] += 1
        self._fill(o, st, "eseguito", sol=proceeds, tokens=tokens, avg=avg, impact=impact,
                   fees=fee_tx + curve_fee, slip=slip, pos_id=pos.id)
        if pos.tokens <= pos.tokens_initial * 0.001:
            self._close_position(pos, st, o.reason)
        else:
            self._note("SELL", f"Vendita parziale {st.symbol}: {proceeds:.4f} SOL", mint=st.mint,
                       details={"Motivazione": o.reason, "Token rimanenti": f"{pos.tokens / 1e6:,.0f}"})

    def _close_position(self, pos: Position, st: TokenState, reason: str, approximated=False):
        pf = self.portfolio
        pf.cash += pos.rent_sol  # chiusura account token: affitto rimborsato
        pos.realized_sol += pos.rent_sol
        pnl = pos.realized_sol - pos.cost_sol
        pnl_pct = pnl / pos.cost_sol * 100 if pos.cost_sol else 0
        sol_usd = self.health.sol_usd or 0
        pf.realized_pnl += pnl
        pf.n_closed += 1
        if pnl > 0:
            pf.n_wins += 1
            pf.consec_losses = 0
        else:
            pf.consec_losses += 1
            if pf.consec_losses >= self.cfg.risk.consecutive_loss_limit:
                pf.cooldown_until = self.clock.now() + self.cfg.risk.cooldown_minutes * 60
                self._note("ALERT", f"{pf.consec_losses} perdite consecutive: pausa di "
                                    f"{self.cfg.risk.cooldown_minutes:.0f} min e taglie ridotte")
        self.db.insert("trades", {
            "mint": pos.mint, "symbol": pos.symbol, "strategy": pos.strategy, "entry_ts": pos.entry_ts,
            "exit_ts": self.clock.now(), "cost_sol": pos.cost_sol, "proceeds_sol": pos.realized_sol,
            "pnl_sol": pnl, "pnl_usd": pnl * sol_usd, "pnl_pct": pnl_pct, "fees_sol": pos.fees_sol,
            "slippage_sol": pos.slippage_sol, "entry_reason": pos.entry_reason, "exit_reason": reason,
            "score": pos.score, "features": pos.features, "partials": pos.partials, "sol_usd": sol_usd,
            "approximated": int(approximated)})
        del pf.positions[pos.mint]
        self.db.kv_set(f"posstate:{pos.mint}", None)
        st.stage = "closed"
        st.last_reason = f"posizione chiusa ({pnl_pct:+.1f}%): {reason}"
        self._note("SELL", f"SELL {pos.symbol}", mint=pos.mint, details={
            "Token": f"{pos.symbol} ({pos.mint[:6]}…)",
            "Prezzo di vendita": f"{pos.last_mark_px:.10f} SOL" if pos.last_mark_px else "-",
            "Profitto/perdita": f"{pnl:+.4f} SOL ({pnl_pct:+.1f}%) ≈ {pnl * sol_usd:+.2f} $",
            "Fee totali": f"{pos.fees_sol:.4f} SOL", "Slippage+impatto": f"{pos.slippage_sol:.4f} SOL",
            "Durata": f"{(self.clock.now() - pos.entry_ts) / 60:.1f} min",
            "Motivazione": reason + (" [USCITA APPROSSIMATA]" if approximated else ""),
        })
        self.persist()

    def _close_migrated(self, st: TokenState):
        """La curva e' migrata a PumpSwap: questo MVP non segue il pool AMM.
        L'uscita viene stimata all'ultimo prezzo della curva con uno sconto del 5% e marcata come approssimata."""
        pf = self.portfolio
        pos = pf.positions.get(st.mint)
        if not pos:
            return
        px = st.price * 0.95 * (1 - self.cfg.fees.curve_fee_pct / 100)
        proceeds = pos.tokens / curve.TOKEN_UNIT * px - self.executor.tx_fee()
        pf.cash += proceeds
        pos.realized_sol += proceeds
        pos.tokens = 0
        pos.last_mark_px = px
        self._close_position(pos, st, "migrazione a PumpSwap: uscita stimata", approximated=True)

    # ------------------------------------------------------------------ tick
    def step(self):
        """Chiamato ogni ~250ms (live) o ad ogni evento (replay/test)."""
        now = self.clock.now()
        self.process_orders()
        if now - self._last["tick1"] >= 1.0:
            self._last["tick1"] = now
            if self.portfolio:
                eq = self.equity_sol()
                self.risk.check_day(self.portfolio, now, eq)
                self.risk.update_drawdown(self.portfolio, eq)
                for m in list(self.portfolio.positions):
                    st = self.tokens.get(m)
                    if st:
                        self.manage_position(st)
            # ri-valuta token in attesa anche senza nuovi trade (es. eta' minima raggiunta)
            for st in list(self.tokens.values()):
                if st.stage in ("discovered", "candidate", "analyzing") and now - st.last_eval_ts >= 5 \
                        and st.n_trades > 0 and now - st.created_ts < self.cfg.filters.max_age_s:
                    self.evaluate(st)
        if now - self._last["tracker"] >= 5:
            self._last["tracker"] = now
            self.tracker.tick(self.tokens)
        if now - self._last["equity"] >= 60 and self.portfolio:
            self._last["equity"] = now
            eq = self.equity_sol()
            self.db.insert("equity", {"ts": now, "equity_sol": eq, "equity_usd": eq * (self.health.sol_usd or 0),
                                      "cash_sol": self.portfolio.cash,
                                      "open_positions": len(self.portfolio.positions)})
        if now - self._last["prune"] >= 60:
            self._last["prune"] = now
            self.prune(now)
        if self.recorder and now - self._last.get("cleanup", 0) >= 3600:
            self._last["cleanup"] = now
            n = self.recorder.cleanup(self.cfg.sources.events_retention_days)
            if n:
                log.info("rimosse %d registrazioni oltre %s giorni", n, self.cfg.sources.events_retention_days)
        if now - self._last["persist"] >= 10:
            self._last["persist"] = now
            self.persist()
        if now - self._last.get("books", now) >= 300:
            self._last["books"] = now
            self.persist_books()
        self._last.setdefault("books", now)
        if now - self._last["commit"] >= 2:
            self._last["commit"] = now
            self.db.commit()

    def prune(self, now):
        held = set(self.portfolio.positions) if self.portfolio else set()
        tracked = {o["mint"] for o in self.tracker.active.values()}
        limit = self.cfg.filters.max_age_s + 1800
        for m in [m for m, st in self.tokens.items()
                  if m not in held and m not in tracked and now - st.created_ts > limit]:
            st = self.tokens.pop(m)
            self._track_outcome(st, final=True)
            if st.score is not None:
                self.db.upsert_token({"mint": m, "symbol": st.symbol, "name": st.name, "creator": st.creator,
                                      "created_ts": st.created_ts, "first_seen_ts": st.created_ts,
                                      "sources": ",".join(sorted(st.sources)), "final_stage": st.stage,
                                      "best_score": st.score})
        self.wallets.prune(now)
        self.cobuy.prune(now)

    def mark_gap(self):
        for st in self.tokens.values():
            st.gap_suspected = True
        self._note("ALERT", "Stream on-chain riconnesso: possibili eventi persi. Le riserve si riallineano "
                            "al prossimo trade; i conteggi possono essere incompleti.")
