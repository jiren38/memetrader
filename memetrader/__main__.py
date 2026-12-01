"""Avvio:  python -m memetrader run        (sistema completo + dashboard)
         python -m memetrader verify --minutes 30   (esegue e produce il rapporto di verifica)
         python -m memetrader report     (statistiche dal database)
         python -m memetrader replay data/events   (riesegue eventi registrati: base per backtest)
"""
from __future__ import annotations

import argparse
import asyncio
import glob
import gzip
import json
import logging
import os
import signal
import sys
import time

from .config import load_config, save_config
from .core.events import CurveComplete, TokenCreated, Trade
from .engine import Engine, EventRecorder
from .safety import assert_paper_only
from .sources.rest import RestSources
from .sources.streams import PumpPortalNewTokenSource, SolanaPumpLogsSource
from .storage.db import DB
from .util.clock import Clock, SimClock
from .web.server import WebServer

log = logging.getLogger("main")


def setup_logging(data_dir):
    os.makedirs(data_dir, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    fh = logging.FileHandler(os.path.join(data_dir, "memetrader.log"), encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    root.handlers = [fh, sh]


class App:
    def __init__(self, config_path: str):
        self.config_path = config_path
        self.cfg = load_config(config_path)
        if not os.path.exists(config_path):
            save_config(self.cfg, config_path)
        assert_paper_only(self.cfg.to_dict())
        setup_logging(self.cfg.data_dir)
        self.clock = Clock()
        self.db = DB(os.path.join(self.cfg.data_dir, "memetrader.db"))
        self.recorder = EventRecorder(os.path.join(self.cfg.data_dir, "events")) if self.cfg.sources.record_events else None
        self.engine = Engine(self.cfg, self.clock, self.db, rest=None, recorder=self.recorder)
        self.rest = RestSources(self.cfg, self.engine.health)
        self.engine.rest = self.rest
        from .learning.promotion import LearningManager
        self.learning = LearningManager(self.engine)
        self.engine.learning = self.learning
        self.sources = [SolanaPumpLogsSource(self.cfg.sources.solana_ws_url, self.engine.submit, self.engine.health,
                                             self.clock, self.cfg.sources.commitment, on_gap=self.engine.mark_gap)]
        if self.cfg.sources.pumpportal_enabled:
            self.sources.append(PumpPortalNewTokenSource(self.cfg.sources.pumpportal_ws_url, self.engine.submit,
                                                         self.engine.health, self.clock))
        self.stop = asyncio.Event()

    async def sol_price_loop(self):
        while not self.stop.is_set():
            p = await self.rest.sol_price()
            if p:
                self.engine.health.set_sol_price(p)
                if self.recorder:
                    self.recorder.write("SolPrice", {"usd": p, "recv_ts": self.clock.now()})
                if self.engine.portfolio is None:
                    self.engine.init_portfolio(p)
            await asyncio.sleep(self.cfg.sources.sol_price_refresh_s if p else 5)

    async def tick_loop(self):
        while not self.stop.is_set():
            try:
                self.engine.step()
            except Exception:
                log.exception("errore nel tick")
            await asyncio.sleep(0.25)

    async def run(self, minutes: float | None = None, web=True):
        if web:
            # se la porta e' occupata, un'altra copia del bot e' gia' accesa: non avviarne una seconda
            import socket
            with socket.socket() as probe:
                if probe.connect_ex(("127.0.0.1", self.cfg.web_port)) == 0:
                    msg = (f"\n  MemeTrader e' GIA' IN ESECUZIONE in un'altra finestra.\n"
                           f"  Apri la dashboard: http://127.0.0.1:{self.cfg.web_port}\n"
                           f"  Per riavviarlo, chiudi prima l'altra finestra (Ctrl+C).\n")
                    print(msg)
                    log.warning("avvio annullato: un'altra copia e' gia' in esecuzione")
                    if self.cfg.open_browser:
                        import webbrowser
                        webbrowser.open(f"http://127.0.0.1:{self.cfg.web_port}")
                    self.shutdown_minimal()
                    return
        tasks = [asyncio.create_task(s.run()) for s in self.sources]
        tasks += [asyncio.create_task(self.sol_price_loop()), asyncio.create_task(self.tick_loop()),
                  asyncio.create_task(self.learning.loop())]
        srv = None
        if web:
            srv = await WebServer(self.engine, self.cfg, self.config_path).start(self.cfg.web_host, self.cfg.web_port)
            print(f"\n  Dashboard: http://{self.cfg.web_host}:{self.cfg.web_port}   (Ctrl+C per fermare)\n")
            if self.cfg.open_browser:
                import webbrowser
                try:
                    webbrowser.open(f"http://127.0.0.1:{self.cfg.web_port}")
                except Exception:
                    pass
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stop.set)
            except (NotImplementedError, RuntimeError):
                pass  # Windows: Ctrl+C arriva come KeyboardInterrupt
        try:
            if minutes:
                try:
                    await asyncio.wait_for(self.stop.wait(), minutes * 60)
                except asyncio.TimeoutError:
                    pass
            else:
                await self.stop.wait()
        finally:
            self.stop.set()
            for s in self.sources:
                s.stop()
            for t in tasks:
                t.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            if srv:
                srv.close()
            self.shutdown()

    def shutdown_minimal(self):
        if self.recorder:
            self.recorder.close()

    def shutdown(self):
        self.engine.persist()
        try:
            self.engine.persist_books()
        except Exception:
            log.exception("salvataggio memoria wallet fallito")
        self.engine.tracker.flush_partial()
        self.db.commit()
        if self.recorder:
            self.recorder.close()
        log.info("Arresto completato, stato salvato.")


def verification_report(app: App, minutes: float) -> str:
    e, db = app.engine, app.db
    h = e.health.to_dict()
    c = e.counters
    t0 = e.started_ts
    src = {s["name"]: s for s in h["sources"]}
    logs = src.get("solana_pump_logs", {})
    toks = db.query("SELECT mint, symbol, first_seen_ts, sources FROM tokens WHERE first_seen_ts>=? "
                    "ORDER BY first_seen_ts DESC LIMIT 5", (t0,))
    n_tok = db.query("SELECT COUNT(*) n FROM tokens WHERE first_seen_ts>=?", (t0,))[0]["n"]
    dec = db.query("SELECT decision, COUNT(*) n FROM decisions WHERE ts>=? GROUP BY decision", (t0,))
    fills = db.query("SELECT side, status, COUNT(*) n FROM fills WHERE ts>=? GROUP BY side, status", (t0,))
    trades = db.query("SELECT COUNT(*) n FROM trades WHERE exit_ts>=?", (t0,))[0]["n"]
    obs = db.query("SELECT COUNT(*) n FROM observations WHERE ts>=?", (t0,))[0]["n"]
    pf = e.portfolio
    eq = e.equity_sol()
    filled = sum(f["n"] for f in fills if f["status"] == "eseguito")
    checks = [
        ("1. Riceve dati effettivi", logs.get("messages", 0) > 0,
         f"{logs.get('messages', 0)} notifiche on-chain da {app.cfg.sources.solana_ws_url}; "
         f"{c['trades_seen']} trade decodificati; lag mediano {round(logs['median_lag_s'], 2) if logs.get('median_lag_s') is not None else '-'}s; "
         f"prezzo SOL {h['sol_usd']}"),
        ("2. Individua nuovi token", n_tok > 0,
         f"{n_tok} nuovi token. Esempi: " + ", ".join(f"{t['symbol']} https://solscan.io/token/{t['mint']}"
                                                      for t in toks)),
        ("3. Li analizza automaticamente", c["deep_done"] > 0 or c["rapid_reject"] > 0,
         f"filtro rapido: {c['rapid_pass']} superati, {c['rapid_reject']} scartati; analisi approfondite: "
         f"{c['deep_done']}; osservazioni registrate: {obs}"),
        ("4. Genera decisioni autonome", sum(d["n"] for d in dec) > 0,
         ", ".join(f"{d['decision']}: {d['n']}" for d in dec) or "nessuna"),
        ("5. Esegue operazioni simulate", filled > 0,
         ", ".join(f"{f['side']} {f['status']}: {f['n']}" for f in fills) or
         "nessun ordine: nessuna opportunita' ha superato tutti i criteri nel periodo (non e' un errore, "
         "ma va verificato con un periodo piu' lungo)"),
        ("6. Aggiorna il portafoglio", pf is not None and (filled > 0 or pf.failed_tx > 0),
         f"equity {eq:.4f} SOL (iniziale {pf.initial_sol:.4f}); cassa {pf.cash:.4f}; posizioni aperte "
         f"{len(pf.positions)}" if pf else "portafoglio non inizializzato (manca prezzo SOL)"),
        ("7. Registra ogni operazione", filled > 0 and (trades > 0 or (pf and pf.positions)),
         f"{trades} operazioni chiuse, {filled} esecuzioni nel database {os.path.join(app.cfg.data_dir, 'memetrader.db')}"),
    ]
    lines = [f"# Rapporto di verifica MemeTrader", "",
             f"Periodo: {time.strftime('%Y-%m-%d %H:%M', time.localtime(t0))} → "
             f"{time.strftime('%H:%M', time.localtime())} ({minutes:.0f} min). Modalita': SOLO PAPER TRADING.", "",
             f"Stato finale: **{h['state']}** {('- ' + '; '.join(h['problems'])) if h['problems'] else ''}", ""]
    for name, ok, detail in checks:
        lines.append(f"- {'✅' if ok else '❌'} **{name}** — {detail}")
    lines += ["", "## Fonti", ""]
    for s in h["sources"]:
        lines.append(f"- {s['name']}: connessa={s['connected']} messaggi={s['messages']} errori={s['errors']} "
                     f"riconnessioni={s['reconnects']} {s['last_error']}")
    return "\n".join(lines)


def replay(cfg_path, folder):
    cfg = load_config(cfg_path)
    cfg.sources.record_events = False
    clock = SimClock(0)
    db = DB(os.path.join(cfg.data_dir, f"replay_{int(time.time())}.db"))
    e = Engine(cfg, clock, db, rest=None)
    e._start_deep = lambda st: None  # in replay le analisi approfondite arrivano dagli eventi "Deep" registrati
    h = e.health.src("solana_pump_logs", True)
    h.connected = True
    files = sorted(glob.glob(os.path.join(folder, "events_*.jsonl.gz")))
    n = 0
    for fp in files:
        with gzip.open(fp, "rt", encoding="utf-8") as fh:
            for line in fh:
                d = json.loads(line)
                k = d.pop("k")
                clock.set(d.get("recv_ts", clock.now()))
                e.health.on_message("solana_pump_logs")
                if k == "Trade":
                    e.submit(Trade(**d))
                elif k == "TokenCreated":
                    e.submit(TokenCreated(**d))
                elif k == "CurveComplete":
                    e.submit(CurveComplete(**d))
                elif k == "SolPrice":
                    e.health.set_sol_price(d["usd"])
                    if e.portfolio is None:
                        e.init_portfolio(d["usd"])
                elif k == "Deep":
                    st = e.tokens.get(d["mint"])
                    if st:
                        st.deep = d["deep"]
                        e.evaluate(st)
                e.step()
                n += 1
    db.commit()
    from .learning.report import trades_report
    print(json.dumps({"eventi": n, "file": len(files), "trades": trades_report(db),
                      "equity_sol": e.equity_sol(), "iniziale_sol": e.portfolio.initial_sol if e.portfolio else None},
                     indent=2, ensure_ascii=False, default=str))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="memetrader", description="Meme coin paper trading (solo simulazione)")
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "verify", "report", "replay", "backtest"])
    ap.add_argument("--grid", default=None, help="file JSON con la griglia di parametri (backtest)")
    ap.add_argument("--folds", type=int, default=4)
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("path", nargs="?", default=None)
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--no-web", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "report":
        cfg = load_config(a.config)
        db = DB(os.path.join(cfg.data_dir, "memetrader.db"))
        from .learning.report import excursion_report, observation_report, trades_report
        print(json.dumps({"operazioni": trades_report(db), "osservazioni_15m": observation_report(db),
                          "escursioni_dopo_i_segnali": excursion_report(db)},
                         indent=2, ensure_ascii=False, default=str))
        return
    if a.cmd == "backtest":
        from .learning.backtest import DEFAULT_GRID, walk_forward
        cfg = load_config(a.config)
        grid = DEFAULT_GRID
        if a.grid:
            with open(a.grid, encoding="utf-8") as fh:
                grid = json.load(fh)
        res = walk_forward(cfg.to_dict(), a.path or os.path.join(cfg.data_dir, "events"), grid, a.folds, a.workers)
        out = os.path.join(cfg.data_dir, f"backtest_{time.strftime('%Y%m%d_%H%M')}.json")
        os.makedirs(cfg.data_dir, exist_ok=True)
        with open(out, "w", encoding="utf-8") as fh:
            json.dump(res, fh, indent=2, ensure_ascii=False, default=str)
        print(json.dumps({"riepilogo": res.get("riepilogo"), "verdetto": res.get("verdetto"),
                          "errore": res.get("errore")}, indent=2, ensure_ascii=False))
        print(f"\nRisultato completo: {out}")
        return
    if a.cmd == "replay":
        replay(a.config, a.path or "data/events")
        return

    async def go():
        app = App(a.config)
        if a.cmd == "verify":
            await app.run(minutes=a.minutes, web=not a.no_web)
            rep = verification_report(app, a.minutes)
            path = os.path.join(app.cfg.data_dir, f"verifica_{time.strftime('%Y%m%d_%H%M')}.md")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(rep)
            print("\n" + rep + f"\n\nRapporto salvato in {path}")
        else:
            await app.run(web=not a.no_web)
    try:
        asyncio.run(go())
    except KeyboardInterrupt:
        print("Fermato.")


if __name__ == "__main__":
    main()
