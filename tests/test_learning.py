import asyncio
import random
import sys
import os

sys.path.insert(0, os.path.dirname(__file__))
from test_engine import Harness, pump_then_dump  # noqa: E402
from simmarket import SimToken, addr  # noqa: E402

from memetrader.config import LearningConfig  # noqa: E402
from memetrader.core.clusters import CoBuyBook  # noqa: E402
from memetrader.core.creators import CreatorBook  # noqa: E402
from memetrader.learning.model import LogitModel, auc, train_and_validate  # noqa: E402
from memetrader.learning.promotion import LearningManager  # noqa: E402


def synth_rows(n, signal=True, seed=0):
    rnd = random.Random(seed)
    rows = []
    for i in range(n):
        f = {k: rnd.gauss(0, 1) for k in ("ret_60s", "top10_pct", "vol_accel")}
        f["buyers_60s"] = rnd.randint(0, 40)
        edge = (f["buyers_60s"] - 20) * 1.5 if signal else 0
        rows.append({"ts": i, "features": f, "r5m": rnd.gauss(edge, 15)})
    return rows


def test_auc_basic():
    assert auc([0.1, 0.4, 0.35, 0.8], [0, 0, 1, 1]) == 0.75


def test_model_accepted_only_when_real_signal():
    lc = LearningConfig(min_observations=500)
    m, met, ok, why = train_and_validate(synth_rows(1500, True), lc, 3.0, 1)
    assert ok, why
    assert met["auc_test"] > 0.7 and met["mean_net_selected_pct"] > met["mean_net_all_pct"]
    assert m.top_weights()[0]["indicatore"] == "compratori/min"
    m2, met2, ok2, why2 = train_and_validate(synth_rows(1500, False, seed=1), lc, 3.0, 2)
    assert not ok2, "con dati casuali il modello deve essere scartato"


def test_model_insufficient_data():
    m, met, ok, why = train_and_validate(synth_rows(100), LearningConfig(), 3.0, 1)
    assert m is None and not ok and "servono" in why


def test_model_serialization_roundtrip():
    m, *_ = train_and_validate(synth_rows(1200), LearningConfig(min_observations=500), 3.0, 7)
    m2 = LogitModel.from_json(m.to_json())
    f = {"buyers_60s": 35, "ret_60s": 1}
    assert abs(m.predict(f) - m2.predict(f)) < 1e-12 and m2.version == 7


def test_creator_history_vetoes_serial_rugger(tmp_path):
    H = Harness(tmp_path)
    e = H.e

    async def go():
        for i in range(3):    # 3 token dello stesso creatore, tutti dumpati
            tk = SimToken(f"r{i}", creator="badguy", clock=H.clock)
            tk.creator = addr("badguy")
            e.submit(tk.created())
            e.submit(tk.buy(tk.creator, 1.0))
            for j in range(10):
                e.submit(tk.buy(addr(f"v{i}{j}"), 0.3))
            e.submit(tk.sell(tk.creator, 1.0))
            await H.adv(5)
        tk = SimToken("r3", clock=H.clock)
        tk.creator = addr("badguy")
        await pump_then_dump(H, tk)
        return tk
    tk = asyncio.run(go())
    assert e.creators.stats[addr("badguy")].rugs == 3
    st = e.tokens[tk.mint]
    assert st.stage == "filtered_out" and "storico di rug" in st.last_reason
    # persistenza
    cb = CreatorBook(H.db)
    assert cb.stats[addr("badguy")].rugs == 3


def test_cobuy_links_repeated_groups():
    cb = CoBuyBook(warmup_s=0)
    group = [addr(f"g{i}") for i in range(6)]
    for k in range(3):
        cb.register_token(group + [addr(f"other{k}{j}") for j in range(6)])
    f = cb.features(group + [addr("x")], creator="c", ts=10, created_ts=10)
    assert f["linked_early_pairs"] == 15 and f["linked_early_wallets"] == 6
    f2 = cb.features([addr(f"n{i}") for i in range(8)], creator="c", ts=10, created_ts=10)
    assert f2["linked_early_pairs"] == 0


def test_learning_cycle_promotes_and_demotes(tmp_path):
    H = Harness(tmp_path)
    H.cfg.learning.min_observations = 500
    H.cfg.learning.promote_min_signals = 50
    db = H.db
    rnd = random.Random(3)
    for r in synth_rows(1200):
        db.insert("observations", {"ts": r["ts"], "mint": "m", "kind": "scored", "features": r["features"],
                                   "r5m": r["r5m"], "done": 1})
    for i in range(80):   # breakout (shadow) va molto bene, baseline casuale no
        db.insert("observations", {"ts": i, "mint": "m", "kind": "signal", "strategy": "breakout", "r5m": 20 + rnd.gauss(0, 5), "done": 1})
        db.insert("observations", {"ts": i, "mint": "m", "kind": "signal", "strategy": "random_baseline", "r5m": rnd.gauss(0, 10), "done": 1})
    for i in range(45):   # early_momentum (live) perde in modo significativo
        db.insert("trades", {"mint": "m", "symbol": "X", "strategy": "early_momentum", "pnl_pct": -15 + rnd.gauss(0, 5),
                             "pnl_sol": -0.01, "entry_ts": i, "exit_ts": i})
    lm = LearningManager(H.e)
    rep = asyncio.run(lm.run_cycle())
    assert rep["modello"]["accettato"], rep["modello"]
    assert H.e.model is not None
    assert H.cfg.strategies.breakout == "live"
    assert H.cfg.strategies.early_momentum == "shadow"
    assert H.cfg.strategies.random_baseline == "shadow"
    # le modifiche sopravvivono al riavvio
    H.cfg.strategies.breakout = "shadow"
    LearningManager(H.e)
    assert H.cfg.strategies.breakout == "live"
    assert db.query("SELECT COUNT(*) n FROM changelog WHERE kind='strategia'")[0]["n"] == 2


def test_data_model_strategy_trades_with_explanation(tmp_path):
    H = Harness(tmp_path)
    m, *_ = train_and_validate(synth_rows(1500), LearningConfig(min_observations=500), 3.0, 4)
    m.threshold = 0.3   # solo per il test: lo scenario sintetico ha meno compratori dei dati di addestramento
    H.e.model = m
    for k in ("early_momentum", "volume_acceleration"):
        setattr(H.cfg.strategies, k, "off")
    H.cfg.strategies.data_model = "live"
    tk = SimToken("dm", clock=H.clock)
    asyncio.run(pump_then_dump(H, tk))
    tr = H.db.query("SELECT * FROM trades")
    assert tr and tr[0]["strategy"] == "data_model" and "modello v4" in tr[0]["entry_reason"]
    assert H.e.tokens[tk.mint].model_p is not None


def test_live_strategy_with_significantly_losing_signals_is_demoted(tmp_path):
    H = Harness(tmp_path)
    rnd = random.Random(5)
    for i in range(100):
        H.db.insert("observations", {"ts": i, "mint": "m", "kind": "signal", "strategy": "volume_acceleration",
                                     "r5m": -10 + rnd.gauss(0, 8), "done": 1})
    lm = LearningManager(H.e)
    rep = lm.evaluate_strategies()
    assert H.cfg.strategies.volume_acceleration == "shadow"
    assert "RETROCESSA" in rep["volume_acceleration"]["decisione"]


def test_quiet_early_shadow_signal_recorded(tmp_path):
    H = Harness(tmp_path)
    tk = SimToken("quiet", clock=H.clock)

    async def go():
        H.e.submit(tk.created())
        for i in range(8):
            H.e.submit(tk.buy(addr(f"q{i}"), 0.05))
            await H.adv(8)
        await H.adv(20)
    asyncio.run(go())
    rows = H.db.query("SELECT strategy FROM observations WHERE kind='signal' AND strategy='quiet_early'")
    assert len(rows) == 1 and H.e.counters["buys"] == 0
