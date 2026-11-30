"""Livelli 5-6: esecuzione simulata realistica, portafoglio virtuale, gestione del rischio e delle uscite.

SOLO SIMULAZIONE. Nessuna transazione viene creata, firmata o inviata.

Realismo:
- Prezzo eseguito calcolato sulle riserve REALI della curva al momento dell'esecuzione
  (dopo una latenza casuale), non sul prezzo mostrato al momento della decisione.
- Fee della curva (1.25%), fee di rete (base + priority), affitto dell'account token.
- Impatto dell'ordine sul prezzo (formula a prodotto costante).
- Transazioni fallite (probabilita' base + congestione) e fallimento per slippage oltre tolleranza:
  in entrambi i casi la fee di rete viene comunque pagata.
- La vendita non puo' incassare piu' SOL reali di quelli presenti nella curva.
- Se la curva migra durante una posizione, l'uscita viene stimata e marcata come APPROSSIMATA.
"""
from __future__ import annotations

import random
import time
from dataclasses import dataclass, field

from ..core import curve
from ..safety import PAPER_TRADING_ONLY


@dataclass
class Position:
    id: int
    mint: str
    symbol: str
    strategy: str
    entry_ts: float
    tokens: int                 # raw rimanenti
    tokens_initial: int
    cost_sol: float             # costo totale (fee incluse)
    entry_px: float             # SOL per token, fee incluse
    entry_reason: str
    invalidation: list
    score: float
    features: dict
    exit_cfg: dict
    rent_sol: float
    realized_sol: float = 0.0
    fees_sol: float = 0.0
    slippage_sol: float = 0.0
    peak_mark_px: float = 0.0
    peak_gain_pct: float = 0.0
    tp_done: list = field(default_factory=list)
    partials: list = field(default_factory=list)
    creator_sold_at_entry: float = 0.0
    pending_sell: bool = False
    sell_failures: int = 0
    stop_px: float = 0.0
    last_mark_px: float = 0.0
    approximated: bool = False


@dataclass
class Order:
    id: int
    mint: str
    side: str                  # buy | sell
    decision_ts: float
    exec_at: float
    sol_in: float = 0.0        # per buy
    tokens: int = 0            # per sell
    decision_px: float = 0.0   # prezzo medio quotato alla decisione
    decision_value: float = 0.0
    reason: str = ""
    urgent: bool = False
    retries: int = 0
    meta: dict = field(default_factory=dict)


class Portfolio:
    def __init__(self, initial_sol: float, initial_usd: float):
        self.initial_sol = initial_sol
        self.initial_usd = initial_usd
        self.cash = initial_sol
        self.positions: dict[str, Position] = {}
        self.peak_equity = initial_sol
        self.max_dd_pct = 0.0
        self.realized_pnl = 0.0
        self.fees_total = 0.0
        self.n_closed = 0
        self.n_wins = 0
        self.consec_losses = 0
        self.day = None
        self.day_start_equity = initial_sol
        self.cooldown_until = 0.0
        self.halted_reason = ""
        self.entries_ts: list[float] = []
        self.failed_tx = 0

    def to_dict(self):
        d = dict(self.__dict__)
        d["positions"] = {k: v.__dict__ for k, v in self.positions.items()}
        return d

    @classmethod
    def from_dict(cls, d):
        p = cls(d["initial_sol"], d["initial_usd"])
        for k, v in d.items():
            if k != "positions":
                setattr(p, k, v)
        p.positions = {k: Position(**v) for k, v in d.get("positions", {}).items()}
        return p


class PaperExecutor:
    """L'unico esecutore esistente. Simula, non trasmette nulla."""

    def __init__(self, cfg, clock, rng: random.Random | None = None):
        assert PAPER_TRADING_ONLY is True
        self.cfg = cfg
        self.clock = clock
        seed = cfg.execution.random_seed
        self.rng = rng or random.Random(seed if seed is not None else time.time_ns())
        self.pending: list[Order] = []
        self._oid = 0

    def latency(self) -> float:
        e = self.cfg.execution
        return self.rng.uniform(e.min_latency_ms, e.max_latency_ms) / 1000.0

    def tx_fee(self) -> float:
        f = self.cfg.fees
        return f.base_fee_sol + f.priority_fee_sol

    def new_order(self, **kw) -> Order:
        self._oid += 1
        o = Order(id=self._oid, exec_at=self.clock.now() + self.latency(), decision_ts=self.clock.now(), **kw)
        self.pending.append(o)
        return o

    def due(self, now: float) -> list[Order]:
        ready = [o for o in self.pending if o.exec_at <= now]
        self.pending = [o for o in self.pending if o.exec_at > now]
        return ready

    def fail_roll(self, event_rate: float) -> bool:
        e = self.cfg.execution
        p = e.base_fail_prob + (e.congestion_fail_bonus if event_rate > 40 else 0.0)
        return self.rng.random() < p


class RiskManager:
    def __init__(self, cfg):
        self.cfg = cfg

    def check_day(self, pf: Portfolio, now: float, equity: float):
        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if pf.day != day:
            pf.day = day
            pf.day_start_equity = equity
            if pf.halted_reason.startswith("limite di perdita giornaliera"):
                pf.halted_reason = ""

    def update_drawdown(self, pf: Portfolio, equity: float):
        pf.peak_equity = max(pf.peak_equity, equity)
        dd = (1 - equity / pf.peak_equity) * 100 if pf.peak_equity > 0 else 0
        pf.max_dd_pct = max(pf.max_dd_pct, dd)
        r = self.cfg.risk
        if dd >= r.max_drawdown_pct and not pf.halted_reason:
            pf.halted_reason = f"drawdown {dd:.1f}% >= {r.max_drawdown_pct}%: nuovi ingressi sospesi (reset manuale)"
        day_loss = (1 - equity / pf.day_start_equity) * 100 if pf.day_start_equity else 0
        if day_loss >= r.daily_loss_limit_pct and not pf.halted_reason:
            pf.halted_reason = f"limite di perdita giornaliera raggiunto ({day_loss:.1f}%)"
        return dd

    def can_open(self, pf: Portfolio, mint: str, now: float, equity: float, data_ok: bool,
                 pending_buys: int = 0, pending_sol: float = 0.0) -> tuple[bool, str]:
        """pending_*: ordini di acquisto gia' inviati ma non ancora eseguiti (in latenza)."""
        r = self.cfg.risk
        if not data_ok:
            return False, "dati non affidabili/obsoleti: nessun nuovo ingresso"
        if pf.halted_reason:
            return False, pf.halted_reason
        if now < pf.cooldown_until:
            return False, f"pausa dopo {r.consecutive_loss_limit} perdite consecutive"
        if mint in pf.positions:
            return False, "posizione gia' aperta su questo token"
        if len(pf.positions) + pending_buys >= r.max_open_positions:
            return False, f"massimo {r.max_open_positions} posizioni contemporanee"
        pf.entries_ts = [t for t in pf.entries_ts if now - t < 3600]
        if len(pf.entries_ts) >= r.max_new_entries_per_hour:
            return False, "limite di sicurezza ingressi/ora"
        reserve = equity * r.cash_reserve_pct / 100
        if pf.cash - pending_sol - reserve <= 0:
            return False, "liquidita' disponibile sotto la riserva"
        return True, ""

    def size(self, pf: Portfolio, equity: float, confidence: float, sol_usd: float, pending_sol: float = 0.0) -> float:
        r = self.cfg.risk
        pct = r.base_position_pct * (0.6 + 0.8 * confidence)
        dd = (1 - equity / pf.peak_equity) * 100 if pf.peak_equity else 0
        pct *= max(0.4, 1 - dd / max(1e-9, r.max_drawdown_pct) * 0.6)
        if pf.consec_losses >= 3:
            pct *= 0.5
        pct = min(pct, r.max_position_pct)
        sol = equity * pct / 100
        reserve = equity * r.cash_reserve_pct / 100
        sol = min(sol, pf.cash - pending_sol - reserve - 0.01)
        if sol * sol_usd < r.min_position_usd:
            return 0.0
        return sol


def mark(pos: Position, st, fee_pct: float):
    """Valore realizzabile (vendendo tutto ora) per token rimanente, al netto della fee curva."""
    net, avg, _ = curve.quote_sell(st.vsol, st.vtok, st.rsol, pos.tokens, fee_pct)
    return net, avg


def exit_decision(pos: Position, st, f: dict, cfg, now: float):
    """Ritorna (frazione_da_vendere, motivo, urgente[, indice_take_profit]) oppure None."""
    ex = dict(cfg.exits.__dict__)
    ex.update(pos.exit_cfg or {})
    fee = cfg.fees.curve_fee_pct
    _, px = mark(pos, st, fee)
    if px <= 0:
        return None
    pos.last_mark_px = px
    gain = (px / pos.entry_px - 1) * 100
    pos.peak_mark_px = max(pos.peak_mark_px, px)
    pos.peak_gain_pct = max(pos.peak_gain_pct, gain)
    held_min = (now - pos.entry_ts) / 60

    # 1) uscite di emergenza
    creator_sold_since = f["creator_sold_pct"] - pos.creator_sold_at_entry
    if creator_sold_since >= ex["creator_dump_pct"]:
        return 1.0, f"il creatore sta vendendo ({creator_sold_since:.0f}% della sua quota dopo l'ingresso)", True
    if f["sell_sol_30s"] >= ex["sell_pressure_min_sol"] and \
            f["sell_sol_30s"] >= ex["sell_pressure_ratio"] * max(0.01, f["buy_sol_30s"]):
        return 1.0, (f"pressione di vendita: {f['sell_sol_30s']:.2f} SOL venduti vs "
                     f"{f['buy_sol_30s']:.2f} comprati in 30s"), True
    if f["progress_pct"] >= ex["exit_progress_pct"]:
        return 1.0, f"curva al {f['progress_pct']:.0f}%: uscita prima della migrazione", False

    # 2) stop loss (portato a breakeven dopo un guadagno sufficiente)
    stop = -ex["stop_loss_pct"]
    if pos.peak_gain_pct >= ex["breakeven_after_pct"]:
        stop = max(stop, -2.0)
    pos.stop_px = pos.entry_px * (1 + stop / 100)
    # 3) trailing stop
    if pos.peak_gain_pct >= ex["trailing_activate_pct"]:
        trail_px = pos.peak_mark_px * (1 - ex["trailing_distance_pct"] / 100)
        pos.stop_px = max(pos.stop_px, trail_px)
        if px <= trail_px:
            return 1.0, (f"trailing stop: -{ex['trailing_distance_pct']:.0f}% dal massimo "
                         f"(picco +{pos.peak_gain_pct:.0f}%, ora {gain:+.0f}%)"), False
    if gain <= stop:
        return 1.0, f"stop loss ({gain:+.1f}%)", True

    # 4) prese di profitto progressive
    for i, (lvl, frac) in enumerate(ex["take_profit_levels"]):
        if i not in pos.tp_done and gain >= lvl:
            sell_tokens = int(pos.tokens_initial * frac)
            return min(1.0, sell_tokens / max(1, pos.tokens)), f"presa di profitto parziale a +{lvl:.0f}%", False, i

    # 5) uscite temporali
    if held_min >= ex["stall_minutes"] and pos.peak_gain_pct < ex["stall_min_gain_pct"]:
        return 1.0, f"nessun progresso dopo {held_min:.1f} min (picco {pos.peak_gain_pct:+.0f}%)", False
    if held_min >= ex["max_hold_minutes"]:
        return 1.0, f"tempo massimo di detenzione ({ex['max_hold_minutes']:.0f} min)", False
    return None
