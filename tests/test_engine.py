import asyncio
import random
import sys
import os

sys.path.insert(0, os.path.dirname(__file__))
from simmarket import FakeRest, SimToken, addr  # noqa: E402

from memetrader.config import AppConfig  # noqa: E402
from memetrader.engine import Engine  # noqa: E402
from memetrader.storage.db import DB  # noqa: E402
from memetrader.util.clock import SimClock  # noqa: E402


class Harness:
    def __init__(self, tmp_path, rest=None, **exec_overrides):
        self.clock = SimClock(1_800_000_000)
        self.cfg = AppConfig()
        self.cfg.execution.random_seed = 3
        for k, v in exec_overrides.items():
            setattr(self.cfg.execution, k, v)
        self.db = DB(str(tmp_path / "t.db"))
        self.e = Engine(self.cfg, self.clock, self.db, rest=rest or FakeRest())
        h = self.e.health.src("solana_pump_logs", True)
        h.connected = True
        self.e.health.set_sol_price(150)
        self.e.init_portfolio(150)
        self.stream_alive = True

    async def adv(self, dt):
        for _ in range(int(dt / 0.25)):
            self.clock.advance(0.25)
            if self.stream_alive:
                self.e.health.on_message("solana_pump_logs")
            self.e.health.set_sol_price(150)
            self.e.step()
            await asyncio.sleep(0)


async def pump_then_dump(H, tk, seed=5, rug_at=None):
    rnd = random.Random(seed)
    e = H.e
    e.submit(tk.created())
    e.submit(tk.buy(tk.creator, 0.5))
    users = [addr(f"u{i}") for i in range(300)]
    k = 0
    for step in range(160):
        t = step * 2.5
        if rug_at is not None and t == rug_at:
            e.submit(tk.sell(tk.creator, 1.0))
        elif t < 200:
            e.submit(tk.buy(users[k], rnd.uniform(0.2, 0.7)))
            k += 1
            if rnd.random() < 0.25 and k > 5:
                ev = tk.sell(users[rnd.randrange(k)], 0.5)
                if ev:
                    e.submit(ev)
        else:
            ev = tk.sell(users[rnd.randrange(k)], 1.0)
            if ev:
                e.submit(ev)
        await H.adv(2.5)
    await H.adv(120)


def accounting_ok(H):
    e = H.e
    pf = e.portfolio
    assert pf.cash >= 0
    if not pf.positions:
        pnl = sum(r["pnl_sol"] for r in H.db.query("SELECT pnl_sol FROM trades"))
        failed_buy_fees = sum(r["fees_sol"] for r in H.db.query(
            "SELECT fees_sol FROM fills WHERE side='buy' AND status='fallito'"))
        assert abs((pf.cash - pf.initial_sol) - (pnl - failed_buy_fees)) < 1e-9


def test_full_cycle_buy_partial_exits_and_accounting(tmp_path):
    H = Harness(tmp_path)
    tk = SimToken("pump", clock=H.clock)
    asyncio.run(pump_then_dump(H, tk))
    c = H.e.counters
    assert c["discovered"] == 1 and c["deep_done"] == 1 and c["buys"] == 1 and c["sells"] >= 1
    tr = H.db.query("SELECT * FROM trades")
    assert len(tr) == 1 and tr[0]["entry_reason"] and tr[0]["exit_reason"] and tr[0]["fees_sol"] > 0
    fills = H.db.query("SELECT * FROM fills WHERE status='eseguito'")
    assert all(f["latency_ms"] >= 400 for f in fills)
    accounting_ok(H)


def test_creator_rug_triggers_emergency_exit(tmp_path):
    H = Harness(tmp_path)
    tk = SimToken("rug", clock=H.clock)
    asyncio.run(pump_then_dump(H, tk, rug_at=100.0))
    tr = H.db.query("SELECT * FROM trades")
    assert tr, "doveva entrare prima del rug"
    assert any("creatore" in t["exit_reason"] or "pressione" in t["exit_reason"] or "stop" in t["exit_reason"]
               for t in tr)
    accounting_ok(H)


def test_no_entries_when_stream_is_stale(tmp_path):
    H = Harness(tmp_path)
    H.stream_alive = False
    H.e.health.on_message("solana_pump_logs")  # un solo messaggio, poi silenzio
    tk = SimToken("stale", clock=H.clock)
    asyncio.run(pump_then_dump(H, tk))
    assert H.e.counters["buys"] == 0
    assert not H.e.health.stream_ok()


def test_failed_transactions_cost_fees_and_open_nothing(tmp_path):
    H = Harness(tmp_path, base_fail_prob=1.0)
    tk = SimToken("fail", clock=H.clock)
    asyncio.run(pump_then_dump(H, tk))
    pf = H.e.portfolio
    assert H.e.counters["buys"] == 0 and pf.failed_tx >= 1 and pf.cash < pf.initial_sol
    accounting_ok(H)


def test_freeze_authority_is_vetoed(tmp_path):
    H = Harness(tmp_path, rest=FakeRest(freeze="SomeAuthority111"))
    tk = SimToken("frz", clock=H.clock)
    asyncio.run(pump_then_dump(H, tk))
    assert H.e.counters["buys"] == 0
    st = H.e.tokens[tk.mint]
    assert st.stage == "rejected" and any("freeze" in f for f in st.risk_flags)


def test_no_buy_without_onchain_mint_verification(tmp_path):
    H = Harness(tmp_path, rest=FakeRest(mint_ok=False))
    tk = SimToken("nover", clock=H.clock)
    asyncio.run(pump_then_dump(H, tk))
    assert H.e.counters["buys"] == 0


def test_bundled_launch_rejected(tmp_path):
    H = Harness(tmp_path)
    tk = SimToken("bundle", clock=H.clock)
    e = H.e

    async def go():
        e.submit(tk.created())
        # 6 wallet comprano nello stesso slot della creazione: ~25% della supply
        for i in range(6):
            ev = tk.buy(addr(f"b{i}"), 2.0)
            ev.slot = tk.slot = 1000
            e.submit(ev)
        for i in range(40):
            e.submit(tk.buy(addr(f"x{i}"), 0.3))
            await H.adv(2)
    asyncio.run(go())
    st = e.tokens[tk.mint]
    assert st.stage == "filtered_out" and "bundle" in st.last_reason
    assert e.counters["buys"] == 0


def test_risk_limits_respected_many_tokens(tmp_path):
    H = Harness(tmp_path)
    H.cfg.risk.max_open_positions = 3

    async def go():
        toks = [SimToken(f"m{i}", clock=H.clock) for i in range(8)]
        rnd = random.Random(1)
        for tk in toks:
            H.e.submit(tk.created())
        users = [addr(f"w{i}") for i in range(2000)]
        k = 0
        for step in range(80):
            for tk in toks:
                H.e.submit(tk.buy(users[k], rnd.uniform(0.2, 0.6)))
                k += 1
            await H.adv(2.5)
            assert len(H.e.portfolio.positions) <= 3
            eq = H.e.equity_sol()
            for p in H.e.portfolio.positions.values():
                assert p.cost_sol <= eq * H.cfg.risk.max_position_pct / 100 + 0.01
    asyncio.run(go())
    assert H.e.counters["buys"] >= 1


def test_portfolio_persists_and_restores(tmp_path):
    H = Harness(tmp_path)
    tk = SimToken("persist", clock=H.clock)

    async def go():
        H.e.submit(tk.created())
        users = [addr(f"p{i}") for i in range(100)]
        for i in range(30):
            H.e.submit(tk.buy(users[i], 0.5))
            await H.adv(2.5)
            if H.e.portfolio.positions:
                break
    asyncio.run(go())
    assert H.e.portfolio.positions
    H.e.persist()
    H.db.commit()
    e2 = Engine(H.cfg, H.clock, H.db, rest=FakeRest())
    assert set(e2.portfolio.positions) == set(H.e.portfolio.positions)
    assert abs(e2.portfolio.cash - H.e.portfolio.cash) < 1e-12
    assert e2.tokens[tk.mint].gap_suspected


def test_recording_and_replay_reproduce_trades(tmp_path, capsys):
    import json as _json
    from memetrader.__main__ import replay
    from memetrader.config import save_config
    from memetrader.engine import EventRecorder
    H = Harness(tmp_path, base_fail_prob=0.0)
    rec = EventRecorder(str(tmp_path / "events"))
    H.e.recorder = rec
    rec.write("SolPrice", {"usd": 150, "recv_ts": H.clock.now()})
    tk = SimToken("rep", clock=H.clock)
    asyncio.run(pump_then_dump(H, tk))
    rec.close()
    live_trades = H.db.query("SELECT COUNT(*) n FROM trades")[0]["n"]
    H.cfg.data_dir = str(tmp_path / "replaydata")
    H.cfg.execution.random_seed = 3
    save_config(H.cfg, str(tmp_path / "c.json"))
    replay(str(tmp_path / "c.json"), str(tmp_path / "events"))
    out = _json.loads(capsys.readouterr().out)
    assert live_trades >= 1 and out["trades"]["n"] >= 1 and out["eventi"] > 100


def test_no_entries_when_data_lag_too_high(tmp_path):
    H = Harness(tmp_path)
    h = H.e.health.sources["solana_pump_logs"]
    H.e.health.on_message("solana_pump_logs")
    h.lag_samples = [40.0] * 50
    assert not H.e.data_ok()
    assert "RITARDO" in H.e.health.status()[0]
    h.lag_samples = [2.0] * 50
    assert H.e.data_ok()


def test_snapshots_and_memory_survive_restart(tmp_path):
    H = Harness(tmp_path)
    tk = SimToken("snap", clock=H.clock)
    asyncio.run(pump_then_dump(H, tk))
    snaps = H.db.query("SELECT COUNT(*) n FROM observations WHERE kind='snapshot'")[0]["n"]
    assert snaps == 1
    # simula conoscenza accumulata e riavvio
    H.e.cobuy.pairs[("a", "b")] = 4
    from memetrader.core.wallets import WalletStats
    H.e.wallets.stats["smart"] = WalletStats(6, 5, 2.0, H.clock.now())
    H.e.persist_books()
    e2 = Engine(H.cfg, H.clock, H.db, rest=FakeRest())
    assert e2.cobuy.pairs[("a", "b")] == 4 and e2.wallets.is_smart("smart")
    assert len(e2.cobuy.first_seen) == len(H.e.cobuy.first_seen) and e2.cobuy.started is not None


def test_event_recordings_retention(tmp_path):
    import time as _t
    from memetrader.engine import EventRecorder
    rec = EventRecorder(str(tmp_path / "ev"))
    old = tmp_path / "ev" / "events_20200101_00.jsonl.gz"
    new = tmp_path / "ev" / "events_20991231_00.jsonl.gz"
    old.write_bytes(b"x")
    new.write_bytes(b"x")
    os.utime(old, (_t.time() - 20 * 86400,) * 2)
    assert rec.cleanup(14) == 1 and not old.exists() and new.exists()


def test_observation_horizons_saved_progressively(tmp_path):
    H = Harness(tmp_path)
    tk = SimToken("prog", clock=H.clock)

    async def go():
        H.e.submit(tk.created())
        for i in range(40):
            H.e.submit(tk.buy(addr(f"pg{i}"), 0.3))
            await H.adv(2.5)
        await H.adv(320)   # oltre 5 minuti, meno di 15
    asyncio.run(go())
    rows = H.db.query("SELECT r1m, r5m, r15m, done FROM observations WHERE kind='snapshot'")
    assert rows and rows[0]["r1m"] is not None and rows[0]["r5m"] is not None
    assert rows[0]["r15m"] is None and not rows[0]["done"]
