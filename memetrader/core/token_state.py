"""Stato in tempo reale di ogni token, ricostruito dagli eventi on-chain.

Durante la fase di bonding curve tutti i token partono dalla curva, quindi seguendo
ogni trade dalla creazione si ricostruiscono esattamente i saldi dei wallet.
Limite dichiarato: i trasferimenti diretti tra wallet (non trade) non sono visibili.
"""
from __future__ import annotations

import math
from collections import deque
from dataclasses import dataclass, field

from . import curve
from .events import Trade, TokenCreated


@dataclass
class TradeRec:
    t: float
    is_buy: bool
    sol: float
    tokens: int
    user: str
    price: float
    slot: int | None


@dataclass
class TokenState:
    mint: str
    name: str = ""
    symbol: str = ""
    uri: str = ""
    creator: str = ""
    created_ts: float = 0.0
    create_slot: int | None = None
    sources: set = field(default_factory=set)
    vsol: int = curve.INITIAL_VSOL
    vtok: int = curve.INITIAL_VTOK
    rsol: int = 0
    rtok: int = curve.INITIAL_RTOK
    last_trade_ts: float = 0.0
    trades: deque = field(default_factory=lambda: deque(maxlen=6000))
    n_trades: int = 0
    n_buys: int = 0
    n_sells: int = 0
    buyers: set = field(default_factory=set)
    sellers: set = field(default_factory=set)
    balances: dict = field(default_factory=dict)
    creator_max_hold: int = 0
    creator_sold: int = 0
    creator_sells: int = 0
    bundle_tokens: int = 0
    first_buyers: list = field(default_factory=list)
    ath_price: float = 0.0
    complete: bool = False
    gap_suspected: bool = False
    # stato decisionale
    stage: str = "discovered"   # discovered | filtered_out | analyzing | candidate | rejected | held | closed
    last_reason: str = ""
    score: float | None = None
    classification: str = ""
    explanation: list = field(default_factory=list)
    risk_flags: list = field(default_factory=list)
    deep: dict = field(default_factory=dict)
    deep_requested: bool = False
    last_eval_ts: float = 0.0
    shadow_logged: bool = False
    snapshot_logged: bool = False
    outcome_recorded: bool = False
    cobuy_registered: bool = False
    model_p: float | None = None

    # ------------------------------------------------------------------
    @classmethod
    def from_created(cls, ev: TokenCreated) -> "TokenState":
        st = cls(mint=ev.mint, name=ev.name, symbol=ev.symbol, uri=ev.uri, creator=ev.creator,
                 created_ts=ev.block_ts or ev.recv_ts, create_slot=ev.slot)
        st.sources.add(ev.source)
        if ev.vsol and ev.vtok:
            st.vsol, st.vtok = ev.vsol, ev.vtok
        return st

    @property
    def price(self) -> float:
        return curve.price_sol(self.vsol, self.vtok)

    @property
    def mcap_sol(self) -> float:
        return curve.mcap_sol(self.vsol, self.vtok)

    @property
    def progress(self) -> float:
        return curve.progress_pct(self.rtok)

    @property
    def real_sol(self) -> float:
        return self.rsol / curve.LAMPORTS

    def apply_trade(self, tr: Trade):
        if not self.creator and tr.creator:
            self.creator = tr.creator
        self.vsol, self.vtok, self.rsol, self.rtok = tr.vsol, tr.vtok, tr.rsol, tr.rtok
        t = tr.block_ts if tr.block_ts else tr.recv_ts
        self.last_trade_ts = tr.recv_ts
        p = self.price
        sol = tr.sol_amount / curve.LAMPORTS
        self.trades.append(TradeRec(t=tr.recv_ts, is_buy=tr.is_buy, sol=sol, tokens=tr.token_amount,
                                    user=tr.user, price=p, slot=tr.slot))
        self.n_trades += 1
        bal = self.balances.get(tr.user, 0)
        if tr.is_buy:
            self.n_buys += 1
            self.buyers.add(tr.user)
            bal += tr.token_amount
            if len(self.first_buyers) < 20 and tr.user not in self.first_buyers:
                self.first_buyers.append(tr.user)
            if self.create_slot is not None and tr.slot is not None and tr.slot <= self.create_slot + 1 \
                    and tr.user != self.creator:
                self.bundle_tokens += tr.token_amount
        else:
            self.n_sells += 1
            self.sellers.add(tr.user)
            bal = max(0, bal - tr.token_amount)
            if tr.user == self.creator:
                self.creator_sold += tr.token_amount
                self.creator_sells += 1
        self.balances[tr.user] = bal
        if tr.user == self.creator:
            self.creator_max_hold = max(self.creator_max_hold, bal)
        self.ath_price = max(self.ath_price, p)
        if tr.rtok <= 0:
            self.complete = True

    # ------------------------------------------------------------------
    def _window(self, now: float, start: float, end: float = 0.0):
        lo, hi = now - start, now - end
        return [r for r in self.trades if lo < r.t <= hi]

    def _price_at(self, ts: float):
        last = None
        for r in self.trades:
            if r.t <= ts:
                last = r.price
            else:
                break
        return last

    def features(self, now: float, wallet_book=None) -> dict:
        p = self.price
        w30 = self._window(now, 30)
        w60 = self._window(now, 60)
        w60_120 = self._window(now, 120, 60)
        w150 = self._window(now, 150, 30)

        def s(recs, buy):
            return sum(r.sol for r in recs if r.is_buy == buy)

        buy30, sell30 = s(w30, True), s(w30, False)
        buy60, sell60 = s(w60, True), s(w60, False)
        prev_buy = s(w60_120, True)
        base_rate = s(w150, True) / 4.0  # SOL acquistati per 30s, media dei 120s precedenti
        vol_accel = buy30 / base_rate if base_rate > 0.05 else (3.0 if buy30 > 0.5 else 0.0)

        def ret(sec):
            old = self._price_at(now - sec)
            return (p / old - 1) * 100 if old else None

        # volatilita' dei log-rendimenti per trade negli ultimi 120s
        w120 = self._window(now, 120)
        lr = []
        for a, b in zip(w120, w120[1:]):
            if a.price > 0 and b.price > 0:
                lr.append(math.log(b.price / a.price))
        vol = (sum(x * x for x in lr) / len(lr)) ** 0.5 * 100 if len(lr) > 3 else 0.0

        # continuita': frazione di bucket da 10s con almeno un trade negli ultimi 120s
        age = max(0.0, now - self.created_ts)
        horizon = min(120.0, age) or 1.0
        buckets = set(int((now - r.t) // 10) for r in w120)
        continuity = len(buckets) / max(1, math.ceil(horizon / 10))

        lows_recent = [r.price for r in w60]
        lows_prev = [r.price for r in self._window(now, 180, 60)]
        higher_lows = bool(lows_recent and lows_prev and min(lows_recent) > min(lows_prev))
        prev_high = max(lows_prev) if lows_prev else None
        breakout = bool(prev_high and p > prev_high * 1.02)

        holders = sorted((b for u, b in self.balances.items() if b > 0), reverse=True)
        tot = curve.TOTAL_SUPPLY_RAW
        top10 = sum(holders[:10]) / tot * 100
        top1 = (holders[0] / tot * 100) if holders else 0.0
        creator_hold = self.balances.get(self.creator, 0) / tot * 100 if self.creator else 0.0
        creator_sold_pct = (self.creator_sold / self.creator_max_hold * 100) if self.creator_max_hold else 0.0
        first_held = sum(self.balances.get(u, 0) for u in self.first_buyers)
        n_holders = sum(1 for b in holders if b > 0)

        buyers60 = {r.user for r in w60 if r.is_buy}
        sellers60 = {r.user for r in w60 if not r.is_buy}
        small_buys = sum(1 for r in w60 if r.is_buy and r.sol < 0.01)
        n_buys60 = sum(1 for r in w60 if r.is_buy)
        sellers_non_creator = len(self.sellers - {self.creator})
        tx_per_wallet = self.n_trades / max(1, len(self.buyers | self.sellers))

        smart = 0
        if wallet_book is not None:
            smart = sum(1 for u in self.buyers if wallet_book.is_smart(u) and self.balances.get(u, 0) > 0)

        return {
            "age_s": age,
            "price_sol": p,
            "mcap_sol": self.mcap_sol,
            "progress_pct": self.progress,
            "real_sol": self.real_sol,
            "n_trades": self.n_trades,
            "n_buys": self.n_buys,
            "n_sells": self.n_sells,
            "unique_buyers": len(self.buyers),
            "unique_sellers": len(self.sellers),
            "buyers_60s": len(buyers60),
            "sellers_60s": len(sellers60),
            "buy_sol_30s": buy30,
            "sell_sol_30s": sell30,
            "buy_sol_60s": buy60,
            "sell_sol_60s": sell60,
            "net_flow_30s": buy30 - sell30,
            "net_flow_60s": buy60 - sell60,
            "buy_sell_ratio_60s": (buy60 / sell60) if sell60 > 0 else (10.0 if buy60 > 0 else 0.0),
            "buy_growth": (buy60 / prev_buy) if prev_buy > 0 else (3.0 if buy60 > 0.5 else 0.0),
            "vol_accel": vol_accel,
            "ret_30s": ret(30),
            "ret_60s": ret(60),
            "ret_300s": ret(300),
            "drawdown_from_ath_pct": (1 - p / self.ath_price) * 100 if self.ath_price else 0.0,
            "volatility_pct": vol,
            "continuity": continuity,
            "higher_lows": higher_lows,
            "breakout": breakout,
            "top10_pct": top10,
            "top1_pct": top1,
            "n_holders": n_holders,
            "creator_hold_pct": creator_hold,
            "creator_sold_pct": creator_sold_pct,
            "creator_sells": self.creator_sells,
            "bundle_pct": self.bundle_tokens / tot * 100,
            "first_buyers_retained_pct": first_held / tot * 100,
            "small_buy_share": small_buys / n_buys60 if n_buys60 else 0.0,
            "tx_per_wallet": tx_per_wallet,
            "sellers_non_creator": sellers_non_creator,
            "smart_wallets_holding": smart,
            "gap_suspected": self.gap_suspected,
        }
