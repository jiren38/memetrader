"""Configurazione. Tutti i parametri sono modificabili da config.json o dalla dashboard.

Nota onesta: i valori di default delle soglie e dei pesi sono PRIORI ragionati,
non ancora calibrati sui dati. La calibrazione avviene nella Fase B usando il
tracker delle osservazioni (vedi learning/).
"""
from __future__ import annotations

import copy
import json
import os
from dataclasses import asdict, dataclass, field, fields, is_dataclass

PUMP_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
WSOL_MINT = "So11111111111111111111111111111111111111112"


@dataclass
class SourcesConfig:
    # RPC Solana in sola lettura. Il default pubblico e' gratuito ma con limiti;
    # puoi sostituirlo con un endpoint di un provider (Helius, QuickNode, Triton...).
    solana_ws_url: str = "wss://api.mainnet-beta.solana.com"
    solana_http_url: str = "https://api.mainnet-beta.solana.com"
    commitment: str = "confirmed"
    # PumpPortal: solo lo stream GRATUITO dei nuovi token (fonte di discovery ridondante).
    pumpportal_enabled: bool = True
    pumpportal_ws_url: str = "wss://pumpportal.fun/api/data"
    dexscreener_enabled: bool = True
    rugcheck_enabled: bool = True
    rugcheck_min_interval_s: float = 2.0
    rpc_min_interval_s: float = 0.25
    sol_price_refresh_s: float = 30.0
    # Se lo stream on-chain tace per piu' di N secondi il sistema entra in DEGRADED
    stream_stale_after_s: float = 20.0
    # Ritardo mediano massimo tra blocco on-chain e ricezione: oltre, nessun nuovo ingresso
    max_data_lag_s: float = 15.0
    sol_price_stale_after_s: float = 300.0
    record_events: bool = True
    events_retention_days: float = 14.0   # registrazioni grezze piu' vecchie vengono cancellate


@dataclass
class FeesConfig:
    curve_fee_pct: float = 1.25          # pump.fun bonding curve: 0.95% protocollo + 0.30% creator
    base_fee_sol: float = 0.000005       # firma
    priority_fee_sol: float = 0.0003     # priority fee per transazione
    ata_rent_sol: float = 0.0021         # affitto account token (rimborsato alla chiusura totale)


@dataclass
class ExecutionConfig:
    min_latency_ms: int = 400
    max_latency_ms: int = 1800
    base_fail_prob: float = 0.05         # transazioni che falliscono comunque (congestione, blockhash...)
    congestion_fail_bonus: float = 0.07  # extra quando il flusso eventi e' molto alto
    slippage_tolerance_pct: float = 12.0 # oltre questa variazione la tx fallisce (come nella realta')
    max_sell_retries: int = 3
    random_seed: int | None = None


@dataclass
class RiskConfig:
    initial_capital_usd: float = 1000.0
    base_position_pct: float = 2.5       # % dell'equity per posizione standard
    max_position_pct: float = 4.0        # tetto per singola moneta
    min_position_usd: float = 5.0
    max_open_positions: int = 8
    cash_reserve_pct: float = 35.0       # liquidita' virtuale mai investita
    daily_loss_limit_pct: float = 8.0
    max_drawdown_pct: float = 30.0       # oltre: stop nuovi ingressi finche' non resetti
    consecutive_loss_limit: int = 5
    cooldown_minutes: float = 30.0
    max_entry_impact_pct: float = 2.5    # impatto prezzo massimo accettato all'ingresso
    max_new_entries_per_hour: int = 30   # freno di sicurezza, non un limite "di poche operazioni"


@dataclass
class FilterConfig:
    min_age_s: float = 20.0
    max_age_s: float = 3600.0
    min_trades: int = 12
    min_unique_buyers: int = 8
    min_real_sol: float = 3.0
    max_progress_pct: float = 85.0       # vicino alla graduation il comportamento cambia
    max_creator_hold_pct: float = 12.0
    max_top10_pct: float = 40.0
    max_bundle_pct: float = 20.0         # % supply comprata nello stesso slot della creazione
    require_onchain_mint_check: bool = True   # nessun acquisto senza verifica RPC del mint


@dataclass
class ExitConfig:
    stop_loss_pct: float = 22.0
    trailing_activate_pct: float = 30.0
    trailing_distance_pct: float = 18.0
    take_profit_levels: list = field(default_factory=lambda: [[50.0, 0.35], [100.0, 0.30]])
    breakeven_after_pct: float = 25.0
    stall_minutes: float = 6.0
    stall_min_gain_pct: float = 8.0
    max_hold_minutes: float = 45.0
    exit_progress_pct: float = 92.0
    creator_dump_pct: float = 25.0        # creator vende >25% della sua quota -> uscita
    sell_pressure_ratio: float = 2.5      # vendite/acquisti (SOL) ultimi 30s
    sell_pressure_min_sol: float = 2.0


@dataclass
class ScoringConfig:
    # Pesi a priori (somma 1). Verranno ricalibrati sui dati osservati (Fase B).
    weights: dict = field(default_factory=lambda: {
        "momentum": 0.22,
        "buyers": 0.20,
        "liquidity": 0.14,
        "wallets": 0.20,
        "flow": 0.14,
        "sentiment": 0.05,
        "timing": 0.05,
    })
    very_interesting: float = 75.0
    interesting: float = 62.0
    watch: float = 45.0
    high_risk: float = 30.0


@dataclass
class StrategyToggle:
    early_momentum: str = "live"        # live | shadow | off
    volume_acceleration: str = "live"
    breakout: str = "shadow"
    random_baseline: str = "shadow"     # termine di paragone: entra a caso
    data_model: str = "shadow"          # modello appreso dai dati; promosso a live solo se supera i test
    quiet_early: str = "shadow"         # token tranquilli (dall'analisi dei dati): in prova


def _default_strategy_params():
    from .strategies.rules import DEFAULT_PARAMS
    import copy as _c
    return _c.deepcopy(DEFAULT_PARAMS)


@dataclass
class LearningConfig:
    enabled: bool = True
    retrain_every_h: float = 6.0
    min_observations: int = 800          # minimo per addestrare un modello
    test_fraction: float = 0.3           # ultima parte cronologica tenuta fuori per il test
    horizon: str = "r5m"                 # rendimento futuro da prevedere
    target_net_pct: float = 5.0          # "successo" = rendimento netto (dopo costi) > questa soglia
    min_auc: float = 0.56
    promote_min_signals: int = 120       # segnali shadow misurati prima di passare a live
    promote_min_t: float = 2.0
    demote_min_trades: int = 40
    demote_min_signals: int = 80         # segnali misurati per retrocedere una strategia in perdita
    demote_max_t: float = -2.0
    auto_promote: bool = True


@dataclass
class AppConfig:
    sources: SourcesConfig = field(default_factory=SourcesConfig)
    fees: FeesConfig = field(default_factory=FeesConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    filters: FilterConfig = field(default_factory=FilterConfig)
    exits: ExitConfig = field(default_factory=ExitConfig)
    scoring: ScoringConfig = field(default_factory=ScoringConfig)
    strategies: StrategyToggle = field(default_factory=StrategyToggle)
    strategy_params: dict = field(default_factory=_default_strategy_params)
    learning: LearningConfig = field(default_factory=LearningConfig)
    data_dir: str = "data"
    web_host: str = "127.0.0.1"
    web_port: int = 8787
    open_browser: bool = True     # apre la dashboard nel browser all'avvio
    web_password: str = ""        # obbligatoria se web_host non e' 127.0.0.1 (server remoto)

    def to_dict(self) -> dict:
        return asdict(self)


def _merge(dc, data: dict):
    for f in fields(dc):
        if f.name not in data:
            continue
        cur = getattr(dc, f.name)
        val = data[f.name]
        if is_dataclass(cur) and isinstance(val, dict):
            _merge(cur, val)
        else:
            setattr(dc, f.name, copy.deepcopy(val))
    return dc


def load_config(path: str | None) -> AppConfig:
    cfg = AppConfig()
    if path and os.path.exists(path):
        with open(path, "r", encoding="utf-8") as fh:
            _merge(cfg, json.load(fh))
    return cfg


def save_config(cfg: AppConfig, path: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(cfg.to_dict(), fh, indent=2, ensure_ascii=False)


def update_config(cfg: AppConfig, patch: dict) -> AppConfig:
    """Applica una patch parziale (usata dalla dashboard)."""
    return _merge(cfg, patch)
