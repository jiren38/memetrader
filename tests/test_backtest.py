import asyncio
import json
import os
import random
import sys

sys.path.insert(0, os.path.dirname(__file__))
from test_engine import Harness  # noqa: E402
from simmarket import SimToken, addr  # noqa: E402

from memetrader.engine import EventRecorder  # noqa: E402
from memetrader.learning.backtest import expand_grid, scan, to_patch, walk_forward  # noqa: E402


def record_market(tmp_path, hours=2.0, seed=1):
    H = Harness(tmp_path, base_fail_prob=0.0)
    rec = EventRecorder(str(tmp_path / "events"))
    H.e.recorder = rec
    rec.write("SolPrice", {"usd": 150, "recv_ts": H.clock.now()})
    rnd = random.Random(seed)

    async def go():
        users = [addr(f"u{i}") for i in range(20000)]
        k = 0
        live = []
        steps = int(hours * 3600 / 5)
        for step in range(steps):
            if step % 24 == 0:   # un nuovo token ogni 2 minuti
                tk = SimToken(f"t{step}", clock=H.clock)
                tk.born = step
                tk.pumps = rnd.random() < 0.5
                H.e.submit(tk.created())
                live.append(tk)
            for tk in live[-6:]:
                age = step - tk.born
                if age < 40 and (tk.pumps or age < 10):
                    for _ in range(rnd.randint(1, 3)):
                        H.e.submit(tk.buy(users[k % 20000], rnd.uniform(0.1, 0.5)))
                        k += 1
                elif k > 10:
                    ev = tk.sell(users[rnd.randrange(min(k, 20000))], 1.0)
                    if ev:
                        H.e.submit(ev)
            await H.adv(5)
    asyncio.run(go())
    rec.close()
    return H


def test_grid_helpers():
    combos = expand_grid({"a.b": [1, 2], "c": [3, 4, 5]}, max_combos=4)
    assert len(combos) == 4
    assert to_patch({"exits.stop_loss_pct": 10, "x.y.z": 1}) == {"exits": {"stop_loss_pct": 10}, "x": {"y": {"z": 1}}}


def test_walk_forward_end_to_end(tmp_path):
    H = record_market(tmp_path, hours=2.0)
    info = scan(str(tmp_path / "events"))
    assert info["t0"] and info["t1"] - info["t0"] > 3600 and info["prices"]
    res = walk_forward(H.cfg.to_dict(), str(tmp_path / "events"),
                       {"exits.stop_loss_pct": [15.0, 30.0], "exits.trailing_distance_pct": [12.0, 25.0]},
                       folds=3, workers=2, progress=lambda *_: None)
    assert len(res["walk_forward"]) == 2
    for w in res["walk_forward"]:
        assert "fuori_campione" in w and "baseline_casuale_stesso_blocco" in w
    assert res["verdetto"]
    json.dumps(res, default=str)
    total = sum(r["fuori_campione"].get("n", 0) for r in res["walk_forward"])
    assert total >= 1 and res["riepilogo"]["baseline_totale"]["n"] >= 1
