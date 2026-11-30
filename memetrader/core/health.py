"""Stato di salute delle fonti. Il motore NON apre nuove posizioni se i dati sono obsoleti."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class SourceHealth:
    name: str
    critical: bool
    connected: bool = False
    last_msg_ts: float = 0.0
    messages: int = 0
    reconnects: int = 0
    errors: int = 0
    last_error: str = ""
    lag_samples: list = field(default_factory=list)
    # diagnostica: quanto tempo il programma passa a elaborare i messaggi di questa fonte
    proc_accum_s: float = 0.0
    proc_count: int = 0
    proc_window_t0: float = 0.0
    busy_pct: float | None = None
    proc_ms_avg: float | None = None

    def add_proc(self, dt: float, now_mono: float):
        if not self.proc_window_t0:
            self.proc_window_t0 = now_mono
        self.proc_accum_s += dt
        self.proc_count += 1
        el = now_mono - self.proc_window_t0
        if el >= 10:
            self.busy_pct = self.proc_accum_s / el * 100
            self.proc_ms_avg = self.proc_accum_s / max(1, self.proc_count) * 1000
            self.proc_accum_s, self.proc_count, self.proc_window_t0 = 0.0, 0, now_mono

    def lag_s(self, recent: int = 200):
        if not self.lag_samples:
            return None
        s = sorted(self.lag_samples[-recent:])
        return s[len(s) // 2]


class Health:
    def __init__(self, clock, stale_after_s: float, sol_stale_after_s: float, max_lag_s: float = 15.0):
        self.clock = clock
        self.max_lag = max_lag_s
        self.stale_after = stale_after_s
        self.sol_stale_after = sol_stale_after_s
        self.sources: dict[str, SourceHealth] = {}
        self.sol_usd: float | None = None
        self.sol_usd_ts: float = 0.0
        self.event_rate: float = 0.0
        self._rate_count = 0
        self._rate_t0 = None

    def src(self, name: str, critical: bool = False) -> SourceHealth:
        if name not in self.sources:
            self.sources[name] = SourceHealth(name=name, critical=critical)
        return self.sources[name]

    def on_message(self, name: str, block_ts: float | None = None):
        h = self.sources[name]
        now = self.clock.now()
        h.last_msg_ts = now
        h.messages += 1
        if block_ts:
            h.lag_samples.append(max(0.0, now - block_ts))
            if len(h.lag_samples) > 1000:
                del h.lag_samples[:500]
        self._rate_count += 1
        if self._rate_t0 is None:
            self._rate_t0 = now
        elif now - self._rate_t0 >= 10:
            self.event_rate = self._rate_count / (now - self._rate_t0)
            self._rate_count, self._rate_t0 = 0, now

    def set_sol_price(self, usd: float):
        self.sol_usd = usd
        self.sol_usd_ts = self.clock.now()

    def sol_price_ok(self) -> bool:
        return self.sol_usd is not None and self.clock.now() - self.sol_usd_ts < self.sol_stale_after

    def stream_ok(self) -> bool:
        now = self.clock.now()
        crit = [h for h in self.sources.values() if h.critical]
        if not crit:
            return False
        return all(h.connected and now - h.last_msg_ts < self.stale_after for h in crit)

    def lag_ok(self) -> bool:
        for h in self.sources.values():
            if h.critical:
                lag = h.lag_s(recent=40)
                if lag is not None and lag > self.max_lag:
                    return False
        return True

    def status(self) -> tuple[str, list[str]]:
        problems = []
        now = self.clock.now()
        for h in self.sources.values():
            if h.critical and not h.connected:
                problems.append(f"{h.name}: disconnesso")
            elif h.critical and now - h.last_msg_ts >= self.stale_after:
                problems.append(f"{h.name}: nessun dato da {now - h.last_msg_ts:.0f}s")
        if not self.sol_price_ok():
            problems.append("prezzo SOL/USD non aggiornato")
        if not self.lag_ok():
            busy = max((h.busy_pct or 0) for h in self.sources.values())
            causa = ("il programma e' saturo nell'elaborazione" if busy > 80 else
                     "il ritardo viene dalla fonte dati (nodo RPC), non dal programma")
            problems.append(f"dati on-chain in ritardo (> {self.max_lag:.0f}s): nuovi ingressi sospesi; {causa}")
        if not problems:
            return "OPERATIVO", []
        if self.stream_ok() and not self.lag_ok():
            return "DATI IN RITARDO - INGRESSI SOSPESI", problems
        return ("DEGRADATO" if self.stream_ok() else "DATI NON AFFIDABILI - INGRESSI BLOCCATI"), problems

    def to_dict(self):
        state, problems = self.status()
        now = self.clock.now()
        return {
            "state": state,
            "problems": problems,
            "sol_usd": self.sol_usd,
            "sol_usd_age_s": (now - self.sol_usd_ts) if self.sol_usd_ts else None,
            "event_rate_per_s": round(self.event_rate, 2),
            "sources": [{
                "name": h.name, "critical": h.critical, "connected": h.connected,
                "last_msg_age_s": round(now - h.last_msg_ts, 1) if h.last_msg_ts else None,
                "messages": h.messages, "reconnects": h.reconnects, "errors": h.errors,
                "last_error": h.last_error, "median_lag_s": h.lag_s(), "recent_lag_s": h.lag_s(40),
                "busy_pct": h.busy_pct and round(h.busy_pct, 1), "proc_ms_avg": h.proc_ms_avg and round(h.proc_ms_avg, 2),
            } for h in self.sources.values()],
        }
