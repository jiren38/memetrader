"""Backtest walk-forward sugli eventi on-chain registrati (data/events/*.jsonl.gz).

Procedura (evita di "imparare il passato a memoria"):
1. Il periodo registrato viene diviso in K blocchi cronologici.
2. Su ogni blocco si provano tutte le combinazioni di parametri della griglia.
3. Per ogni blocco k >= 2 si prende la combinazione migliore del blocco k-1 (in campione) e si
   misura il suo risultato sul blocco k (FUORI campione). Solo questi numeri contano.
4. Stesso confronto per la configurazione attuale e per la baseline casuale.

Limiti dichiarati:
- I controlli approfonditi (RPC/RugCheck) esistono solo per i token analizzati dal vivo; per gli altri
  il replay assume "nessuna autorita' attiva", vero per costruzione sui token pump.fun standard.
- Il replay usa lo stesso modello di esecuzione realistico del paper trading (latenza, fee, fallimenti).
"""
from __future__ import annotations

import calendar
import copy
import glob
import gzip
import itertools
import json
import os
import random
import time
import re
from concurrent.futures import ProcessPoolExecutor

from ..config import AppConfig, update_config
from ..core.events import CurveComplete, TokenCreated, Trade


_TS = re.compile(r'"recv_ts":\s*([0-9.eE+-]+)')


def _files(folder):
    return sorted(glob.glob(os.path.join(folder, "events_*.jsonl.gz")))


def _file_hour(fp):
    base = os.path.basename(fp)[7:-9]          # YYYYMMDD_HH (UTC)
    return calendar.timegm(time.strptime(base, "%Y%m%d_%H"))


def scan(folder):
    """Primo passaggio: intervallo temporale, analisi approfondite registrate, prezzi SOL."""
    deep, prices, t0, t1 = {}, [], None, None
    for fp in _files(folder):
        with gzip.open(fp, "rt", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith('{"k":"Deep"'):
                    d = json.loads(line)
                    deep[d["mint"]] = d["deep"]
                elif line.startswith('{"k":"SolPrice"'):
                    d = json.loads(line)
                    prices.append((d["recv_ts"], d["usd"]))
                m = _TS.search(line)
                if m:
                    v = float(m.group(1))
                    t0 = v if t0 is None else min(t0, v)
                    t1 = v if t1 is None else max(t1, v)
    return {"deep": deep, "prices": prices, "t0": t0, "t1": t1}


def run_window(cfg_dict, folder, t_start, t_end, deep, prices, seed=7):
    """Esegue il motore sugli eventi in [t_start, t_end). Ritorna statistiche delle operazioni."""
    from ..engine import Engine
    from ..learning.report import trades_report
    from ..storage.db import DB
    from ..util.clock import SimClock
    cfg = update_config(AppConfig(), copy.deepcopy(cfg_dict))
    cfg.sources.record_events = False
    cfg.execution.random_seed = seed
    clock = SimClock(t_start)
    db = DB(":memory:")
    e = Engine(cfg, clock, db, rest=None)
    assumed = {"done": True, "assunto_nel_replay": True,
               "mint_check": {"ok": True, "mint_authority": None, "freeze_authority": None, "dangerous_extensions": []}}

    def start_deep(st):
        st.deep = deep.get(st.mint) or assumed
    e._start_deep = start_deep
    h = e.health.src("solana_pump_logs", True)
    h.connected = True
    p0 = [p for t, p in prices if t <= t_start]
    sol = p0[-1] if p0 else (prices[0][1] if prices else 150.0)
    e.health.set_sol_price(sol)
    e.init_portfolio(sol)
    pi = 0
    n = 0
    for fp in _files(folder):
        hstart = _file_hour(fp)
        if hstart + 3600 < t_start or hstart >= t_end:
            continue
        with gzip.open(fp, "rt", encoding="utf-8") as fh:
            for line in fh:
                d = json.loads(line)
                k = d.pop("k")
                ts = d.get("recv_ts")
                if ts is None or ts < t_start or ts >= t_end:
                    continue
                clock.set(ts)
                while pi < len(prices) and prices[pi][0] <= ts:
                    e.health.set_sol_price(prices[pi][1])
                    pi += 1
                e.health.sol_usd_ts = ts
                e.health.on_message("solana_pump_logs")
                if k == "Trade":
                    e.submit(Trade(**d))
                elif k == "TokenCreated":
                    e.submit(TokenCreated(**d))
                elif k == "CurveComplete":
                    e.submit(CurveComplete(**d))
                else:
                    continue
                e.step()
                n += 1
    # chiude le posizioni rimaste al valore realizzabile, per confrontare in modo equo
    for m in list(e.portfolio.positions):
        st = e.tokens.get(m)
        if st:
            e._close_migrated(st)
    rep = trades_report(db).get("totale", {"n": 0, "pnl_sol": 0.0, "max_drawdown_sol": 0.0})
    rep["eventi"] = n
    rep["rendimento_pct"] = (e.portfolio.cash / e.portfolio.initial_sol - 1) * 100
    return rep


def objective(rep, min_trades=5):
    if rep.get("n", 0) < min_trades:
        return float("-inf")
    return rep["pnl_sol"] - 0.5 * rep.get("max_drawdown_sol", 0.0)


def expand_grid(grid: dict, max_combos=24, seed=0):
    keys = list(grid)
    combos = [dict(zip(keys, vals)) for vals in itertools.product(*(grid[k] for k in keys))]
    if len(combos) > max_combos:
        combos = random.Random(seed).sample(combos, max_combos)
    return combos


def to_patch(flat: dict) -> dict:
    out = {}
    for k, v in flat.items():
        cur = out
        parts = k.split(".")
        for p in parts[:-1]:
            cur = cur.setdefault(p, {})
        cur[parts[-1]] = v
    return out


def deep_merge(a: dict, b: dict) -> dict:
    r = copy.deepcopy(a)
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(r.get(k), dict):
            r[k] = deep_merge(r[k], v)
        else:
            r[k] = v
    return r


def walk_forward(base_cfg: dict, folder: str, grid: dict, folds: int = 4, workers: int | None = None,
                 max_combos: int = 24, progress=print):
    info = scan(folder)
    if info["t0"] is None:
        return {"errore": "nessun evento registrato"}
    t0, t1 = info["t0"], info["t1"]
    edges = [t0 + (t1 - t0) * i / folds for i in range(folds + 1)]
    combos = expand_grid(grid, max_combos)
    variants = {"attuale": base_cfg,
                "baseline_casuale": deep_merge(base_cfg, {"strategies": {k: "off" for k in base_cfg["strategies"]} |
                                                          {"random_baseline": "live"}})}
    for i, c in enumerate(combos):
        variants[f"combo_{i}"] = deep_merge(base_cfg, to_patch(c))
    jobs = [(name, f) for f in range(folds) for name in variants]
    progress(f"Periodo: {(t1 - t0) / 3600:.1f} ore, {folds} blocchi, {len(variants)} configurazioni, "
             f"{len(jobs)} simulazioni")
    results = {}
    workers = workers or max(1, (os.cpu_count() or 2) - 1)
    with ProcessPoolExecutor(max_workers=workers) as ex:
        futs = {ex.submit(run_window, variants[name], folder, edges[f], edges[f + 1], info["deep"],
                          info["prices"]): (name, f) for name, f in jobs}
        for i, fu in enumerate(futs):
            name, f = futs[fu]
            results[(name, f)] = fu.result()
            progress(f"  {i + 1}/{len(jobs)} completate")
    wf = []
    oos_total = {"pnl_sol": 0.0, "n": 0}
    for f in range(1, folds):
        cands = [(objective(results[(n, f - 1)]), n) for n in variants if n.startswith("combo_")]
        best_obj, best = max(cands) if cands else (float("-inf"), "attuale")
        if best_obj == float("-inf"):
            best = "attuale"
        oos = results[(best, f)]
        oos_total["pnl_sol"] += oos.get("pnl_sol", 0)
        oos_total["n"] += oos.get("n", 0)
        wf.append({"blocco": f + 1, "scelta_su_blocco_precedente": best,
                   "parametri": combos[int(best.split("_")[1])] if best.startswith("combo_") else "configurazione attuale",
                   "in_campione": results[(best, f - 1)], "fuori_campione": oos,
                   "attuale_stesso_blocco": results[("attuale", f)],
                   "baseline_casuale_stesso_blocco": results[("baseline_casuale", f)]})
    summary = {
        "fuori_campione_totale": oos_total,
        "attuale_totale": {"pnl_sol": sum(results[("attuale", f)].get("pnl_sol", 0) for f in range(1, folds)),
                           "n": sum(results[("attuale", f)].get("n", 0) for f in range(1, folds))},
        "baseline_totale": {"pnl_sol": sum(results[("baseline_casuale", f)].get("pnl_sol", 0) for f in range(1, folds)),
                            "n": sum(results[("baseline_casuale", f)].get("n", 0) for f in range(1, folds))},
    }
    for v in summary.values():
        v["media_per_operazione_sol"] = round(v["pnl_sol"] / v["n"], 5) if v["n"] else None
    oos_m = summary["fuori_campione_totale"]["media_per_operazione_sol"]
    base_m = summary["baseline_totale"]["media_per_operazione_sol"]
    verdict = []
    if oos_total["n"] < 30:
        verdict.append("Troppe poche operazioni fuori campione per conclusioni: registra piu' ore di mercato.")
    if oos_m is None or (base_m is not None and oos_m <= base_m):
        verdict.append("Per operazione, l'ottimizzazione NON batte la baseline casuale fuori campione: "
                       "nessun vantaggio dimostrato.")
    elif summary["fuori_campione_totale"]["pnl_sol"] <= 0:
        verdict.append("Meglio della baseline ma ancora in perdita dopo i costi.")
    else:
        verdict.append("Positivo fuori campione e migliore della baseline: indizio di vantaggio, da confermare "
                       "su altri periodi prima di fidarsi.")
    return {"periodo_ore": round((t1 - t0) / 3600, 2), "blocchi": folds, "griglia": grid,
            "walk_forward": wf, "riepilogo": summary, "verdetto": verdict,
            "nota": "Token senza analisi approfondita registrata: controlli di sicurezza assunti superati."}


DEFAULT_GRID = {
    "exits.stop_loss_pct": [15.0, 22.0, 30.0],
    "exits.trailing_distance_pct": [12.0, 18.0, 25.0],
    "exits.stall_minutes": [3.0, 6.0],
    "strategy_params.volume_acceleration.min_accel": [2.0, 3.0],
    "strategy_params.early_momentum.min_buyers60": [6, 10],
}
