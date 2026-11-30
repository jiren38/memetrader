"""Paper-trading-only guard.

Questo progetto NON contiene alcun codice capace di firmare o inviare transazioni.
Non esistono dipendenze crittografiche per wallet, non vengono lette chiavi private
e il solo esecutore esistente e' PaperExecutor (simulazione).

Questo modulo aggiunge controlli difensivi all'avvio: se nella configurazione o nelle
variabili d'ambiente compaiono segreti di wallet, il programma si rifiuta di partire.
"""
from __future__ import annotations

import os
import re

# Costante di modulo, non esposta in config ne' nell'interfaccia.
PAPER_TRADING_ONLY: bool = True

_FORBIDDEN_KEY_PATTERNS = re.compile(
    r"(private[_-]?key|secret[_-]?key|seed[_-]?phrase|mnemonic|keypair|wallet[_-]?secret)",
    re.IGNORECASE,
)


class SafetyViolation(RuntimeError):
    pass


def _scan(obj, path="config"):
    if isinstance(obj, dict):
        for k, v in obj.items():
            if _FORBIDDEN_KEY_PATTERNS.search(str(k)):
                raise SafetyViolation(f"Campo vietato nella configurazione: {path}.{k}")
            _scan(v, f"{path}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _scan(v, f"{path}[{i}]")


def assert_paper_only(config_dict: dict) -> None:
    if PAPER_TRADING_ONLY is not True:  # pragma: no cover - difesa contro modifiche
        raise SafetyViolation("PAPER_TRADING_ONLY deve essere True")
    _scan(config_dict)
    for name in os.environ:
        if _FORBIDDEN_KEY_PATTERNS.search(name) and name.upper().startswith(("MEMETRADER", "SOLANA", "WALLET")):
            raise SafetyViolation(
                f"Variabile d'ambiente vietata trovata: {name}. Il sistema lavora solo in paper trading."
            )
