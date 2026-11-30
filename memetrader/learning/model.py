"""Modello appreso dai dati: regressione logistica regolarizzata (pura libreria standard).

Domanda a cui risponde: "dato cio' che vedo ora di questo token, qual e' la probabilita' che nei
prossimi N minuti il prezzo salga piu' dei costi + una soglia?"

Scelte per evitare di ingannarsi:
- divisione CRONOLOGICA: si addestra sul passato e si misura sul periodo piu' recente, mai visto;
- regolarizzazione L2 e trasformazione log dei valori estremi (le meme coin hanno code enormi);
- il modello viene accettato solo se, fuori campione, i token che indica rendono piu' della media
  e piu' dei costi. Altrimenti viene scartato e il motivo registrato.
Un modello lineare e' volutamente semplice: con pochi dati, i modelli complessi trovano pattern casuali.
"""
from __future__ import annotations

import json
import math
import random

FEATURES = [
    "age_s", "mcap_sol", "progress_pct", "real_sol", "n_trades", "unique_buyers", "unique_sellers",
    "buyers_60s", "sellers_60s", "buy_sol_30s", "sell_sol_30s", "buy_sol_60s", "sell_sol_60s",
    "net_flow_30s", "net_flow_60s", "buy_sell_ratio_60s", "buy_growth", "vol_accel", "ret_30s", "ret_60s",
    "ret_300s", "drawdown_from_ath_pct", "volatility_pct", "continuity", "higher_lows", "breakout",
    "top10_pct", "top1_pct", "n_holders", "creator_hold_pct", "creator_sold_pct", "bundle_pct",
    "first_buyers_retained_pct", "small_buy_share", "tx_per_wallet", "smart_wallets_holding",
    "creator_prev_tokens", "creator_prev_rugs", "creator_rug_rate", "creator_launches_24h",
    "linked_early_pairs", "fresh_early_share",
]

NAMES_IT = {
    "buyers_60s": "compratori/min", "buy_sell_ratio_60s": "acquisti/vendite", "vol_accel": "accelerazione volume",
    "net_flow_30s": "flusso netto", "ret_60s": "rendimento 1m", "ret_300s": "rendimento 5m",
    "top10_pct": "concentrazione top10", "creator_rug_rate": "storico rug creatore",
    "linked_early_pairs": "wallet coordinati", "fresh_early_share": "wallet nuovi", "real_sol": "liquidita'",
    "smart_wallets_holding": "smart wallet", "age_s": "eta'", "progress_pct": "avanzamento curva",
}


def _tx(v):
    if v is None:
        return None
    if isinstance(v, bool):
        return float(v)
    v = float(v)
    if math.isnan(v) or math.isinf(v):
        return None
    return math.copysign(math.log1p(abs(v)), v)


def auc(scores, labels):
    pos = [s for s, y in zip(scores, labels) if y]
    neg = [s for s, y in zip(scores, labels) if not y]
    if not pos or not neg:
        return None
    order = sorted(range(len(scores)), key=lambda i: scores[i])
    ranks = [0.0] * len(scores)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and scores[order[j + 1]] == scores[order[i]]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k]] = (i + j) / 2 + 1
        i = j + 1
    rp = sum(r for r, y in zip(ranks, labels) if y)
    return (rp - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))


class LogitModel:
    def __init__(self, features=None):
        self.features = list(features or FEATURES)
        self.mean = {}
        self.std = {}
        self.w = {}
        self.b = 0.0
        self.threshold = 0.5
        self.base_rate = 0.0
        self.version = 0
        self.metrics = {}

    # ------------------------------------------------------------------
    def _vec(self, f: dict):
        out = []
        for k in self.features:
            v = _tx(f.get(k))
            if v is None:
                out.append(0.0)  # valore mancante = media
            else:
                out.append((v - self.mean[k]) / self.std[k])
        return out

    def fit(self, X: list[dict], y: list[int], l2: float = 1.0, epochs: int = 300, lr: float = 0.1, seed: int = 0):
        for k in self.features:
            vals = [v for v in (_tx(x.get(k)) for x in X) if v is not None]
            m = sum(vals) / len(vals) if vals else 0.0
            sd = math.sqrt(sum((v - m) ** 2 for v in vals) / len(vals)) if len(vals) > 1 else 1.0
            self.mean[k], self.std[k] = m, (sd if sd > 1e-9 else 1.0)
        Z = [self._vec(x) for x in X]
        n, d = len(Z), len(self.features)
        w = [0.0] * d
        b = math.log((sum(y) + 1) / (n - sum(y) + 1))
        rng = random.Random(seed)
        idx = list(range(n))
        for ep in range(epochs):
            rng.shuffle(idx)
            gw = [0.0] * d
            gb = 0.0
            for i in idx:
                z = b + sum(wj * xj for wj, xj in zip(w, Z[i]))
                p = 1 / (1 + math.exp(-max(-30, min(30, z))))
                e = p - y[i]
                gb += e
                zi = Z[i]
                for j in range(d):
                    gw[j] += e * zi[j]
            step = lr / (1 + ep / 100)
            for j in range(d):
                w[j] -= step * (gw[j] / n + l2 * w[j] / n)
            b -= step * gb / n
        self.w = dict(zip(self.features, w))
        self.b = b
        self.base_rate = sum(y) / n
        return self

    def predict(self, f: dict):
        z = self.b + sum(self.w[k] * v for k, v in zip(self.features, self._vec(f)))
        return 1 / (1 + math.exp(-max(-30, min(30, z))))

    def explain(self, f: dict, k: int = 3):
        contrib = sorted(((self.w[n] * v, n) for n, v in zip(self.features, self._vec(f))), reverse=True)
        return [NAMES_IT.get(n, n) for c, n in contrib[:k] if c > 0] or ["nessun fattore dominante"]

    def top_weights(self, k=12):
        ws = sorted(self.w.items(), key=lambda kv: abs(kv[1]), reverse=True)[:k]
        return [{"indicatore": NAMES_IT.get(n, n), "peso": round(v, 3)} for n, v in ws]

    def to_json(self):
        return json.dumps({"features": self.features, "mean": self.mean, "std": self.std, "w": self.w, "b": self.b,
                           "threshold": self.threshold, "base_rate": self.base_rate, "version": self.version,
                           "metrics": self.metrics})

    @classmethod
    def from_json(cls, s):
        d = json.loads(s)
        m = cls(d["features"])
        for k in ("mean", "std", "w", "b", "threshold", "base_rate", "version", "metrics"):
            setattr(m, k, d[k])
        return m


def label(row, horizon, cost, target):
    r = row.get(horizon)
    if r is None:
        return None
    return 1 if (r - cost) > target else 0


def train_and_validate(rows: list[dict], lcfg, cost_pct: float, version: int):
    """rows: osservazioni ordinate per tempo con 'features' (dict) e il rendimento all'orizzonte.
    Ritorna (modello_o_None, metriche, accettato: bool, motivo)."""
    data = [(r["features"], label(r, lcfg.horizon, cost_pct, lcfg.target_net_pct), r[lcfg.horizon]) for r in rows]
    data = [d for d in data if d[1] is not None]
    n = len(data)
    if n < lcfg.min_observations:
        return None, {"n": n}, False, f"servono almeno {lcfg.min_observations} osservazioni complete (ora {n})"
    cut = int(n * (1 - lcfg.test_fraction))
    train, test = data[:cut], data[cut:]
    if sum(d[1] for d in train) < 20:
        return None, {"n": n}, False, "troppo pochi casi positivi nel periodo di addestramento"
    m = LogitModel().fit([d[0] for d in train], [d[1] for d in train])
    ptr = sorted(m.predict(d[0]) for d in train)
    thr = ptr[int(len(ptr) * 0.9)]
    pte = [m.predict(d[0]) for d in test]
    yte = [d[1] for d in test]
    rte = [d[2] - cost_pct for d in test]
    a = auc(pte, yte)
    sel = [r for p, r in zip(pte, rte) if p >= thr]
    mean_all = sum(rte) / len(rte)
    mean_sel = sum(sel) / len(sel) if sel else None
    t = None
    if len(sel) > 2:
        mu = mean_sel
        sd = math.sqrt(sum((x - mu) ** 2 for x in sel) / (len(sel) - 1))
        t = mu / (sd / math.sqrt(len(sel))) if sd > 0 else None
    metrics = {"n_train": len(train), "n_test": len(test), "auc_test": round(a, 3) if a is not None else None,
               "base_rate_test": round(sum(yte) / len(yte), 3), "selected_test": len(sel),
               "mean_net_selected_pct": round(mean_sel, 2) if mean_sel is not None else None,
               "mean_net_all_pct": round(mean_all, 2), "t_selected": round(t, 2) if t is not None else None,
               "horizon": lcfg.horizon, "target_net_pct": lcfg.target_net_pct}
    reasons = []
    if a is None or a < lcfg.min_auc:
        reasons.append(f"capacita' di distinguere insufficiente fuori campione (AUC {a and round(a, 3)} < {lcfg.min_auc})")
    if len(sel) < 30:
        reasons.append(f"troppi pochi token selezionati nel test ({len(sel)})")
    if mean_sel is None or mean_sel <= mean_all:
        reasons.append("i token scelti non rendono piu' della media")
    if mean_sel is None or mean_sel <= 0:
        reasons.append("i token scelti non coprono i costi")
    accepted = not reasons
    # modello finale: stessi iperparametri, addestrato su tutti i dati, soglia ricalcolata
    final = LogitModel().fit([d[0] for d in data], [d[1] for d in data])
    pall = sorted(final.predict(d[0]) for d in data)
    final.threshold = pall[int(len(pall) * 0.9)]
    final.version = version
    final.metrics = metrics
    return final, metrics, accepted, "; ".join(reasons) or "superati tutti i controlli fuori campione"
