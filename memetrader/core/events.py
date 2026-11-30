from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class TokenCreated:
    mint: str
    name: str
    symbol: str
    uri: str
    creator: str
    bonding_curve: str | None
    recv_ts: float
    slot: int | None = None
    signature: str | None = None
    source: str = "onchain"
    block_ts: float | None = None
    # riserve iniziali se disponibili (lamports / unita' raw)
    vsol: int | None = None
    vtok: int | None = None


@dataclass
class Trade:
    mint: str
    sol_amount: int          # lamports
    token_amount: int        # unita' raw (6 decimali)
    is_buy: bool
    user: str
    block_ts: float
    vsol: int
    vtok: int
    rsol: int
    rtok: int
    recv_ts: float
    slot: int | None = None
    signature: str | None = None
    creator: str | None = None
    source: str = "onchain"


@dataclass
class CurveComplete:
    mint: str
    recv_ts: float
    slot: int | None = None
    source: str = "onchain"


@dataclass
class SourceStatus:
    name: str
    connected: bool
    detail: str = ""
    extra: dict = field(default_factory=dict)
