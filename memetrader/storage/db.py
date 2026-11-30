"""Database storico SQLite: ogni decisione, esecuzione, operazione e osservazione viene registrata."""
from __future__ import annotations

import json
import os
import sqlite3

SCHEMA = """
CREATE TABLE IF NOT EXISTS tokens(
  mint TEXT PRIMARY KEY, symbol TEXT, name TEXT, creator TEXT, created_ts REAL, first_seen_ts REAL,
  sources TEXT, final_stage TEXT, best_score REAL);
CREATE TABLE IF NOT EXISTS decisions(
  id INTEGER PRIMARY KEY, ts REAL, mint TEXT, symbol TEXT, decision TEXT, strategy TEXT, score REAL,
  class TEXT, reasons TEXT);
CREATE TABLE IF NOT EXISTS fills(
  id INTEGER PRIMARY KEY, ts REAL, mint TEXT, symbol TEXT, side TEXT, status TEXT, sol REAL, tokens INTEGER,
  avg_price REAL, decision_price REAL, impact_pct REAL, latency_ms REAL, fees_sol REAL, slippage_sol REAL,
  note TEXT, position_id INTEGER);
CREATE TABLE IF NOT EXISTS trades(
  id INTEGER PRIMARY KEY, mint TEXT, symbol TEXT, strategy TEXT, entry_ts REAL, exit_ts REAL,
  cost_sol REAL, proceeds_sol REAL, pnl_sol REAL, pnl_usd REAL, pnl_pct REAL, fees_sol REAL, slippage_sol REAL,
  entry_reason TEXT, exit_reason TEXT, score REAL, features TEXT, partials TEXT, sol_usd REAL, approximated INTEGER);
CREATE TABLE IF NOT EXISTS observations(
  id INTEGER PRIMARY KEY, ts REAL, mint TEXT, symbol TEXT, kind TEXT, strategy TEXT, score REAL, class TEXT,
  price0 REAL, features TEXT, r1m REAL, r5m REAL, r15m REAL, r30m REAL, max_up REAL, max_dn REAL, done INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS equity(ts REAL, equity_sol REAL, equity_usd REAL, cash_sol REAL, open_positions INTEGER);
CREATE TABLE IF NOT EXISTS changelog(ts REAL, kind TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS creators(creator TEXT PRIMARY KEY, tokens INTEGER, rugs INTEGER, graduated INTEGER, faded INTEGER);
CREATE TABLE IF NOT EXISTS models(id INTEGER PRIMARY KEY, ts REAL, kind TEXT, params TEXT, metrics TEXT, status TEXT);
CREATE TABLE IF NOT EXISTS wallet_stats(wallet TEXT PRIMARY KEY, closed INTEGER, wins INTEGER, pnl_sol REAL, last_ts REAL);
CREATE TABLE IF NOT EXISTS wallet_pairs(a TEXT, b TEXT, n INTEGER, PRIMARY KEY(a, b));
CREATE TABLE IF NOT EXISTS wallet_seen(wallet TEXT PRIMARY KEY, ts REAL);
CREATE TABLE IF NOT EXISTS kv(k TEXT PRIMARY KEY, v TEXT);
CREATE INDEX IF NOT EXISTS ix_dec_ts ON decisions(ts);
CREATE INDEX IF NOT EXISTS ix_obs_done ON observations(done);
"""


class DB:
    def __init__(self, path: str):
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self.conn = sqlite3.connect(path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def insert(self, table: str, row: dict) -> int:
        row = {k: (json.dumps(v, ensure_ascii=False, default=str) if isinstance(v, (dict, list)) else v)
               for k, v in row.items()}
        cols = ",".join(row)
        q = ",".join("?" for _ in row)
        cur = self.conn.execute(f"INSERT INTO {table}({cols}) VALUES({q})", list(row.values()))
        return cur.lastrowid

    def upsert_token(self, row: dict):
        self.conn.execute(
            "INSERT INTO tokens(mint,symbol,name,creator,created_ts,first_seen_ts,sources,final_stage,best_score) "
            "VALUES(:mint,:symbol,:name,:creator,:created_ts,:first_seen_ts,:sources,:final_stage,:best_score) "
            "ON CONFLICT(mint) DO UPDATE SET final_stage=excluded.final_stage, sources=excluded.sources, "
            "best_score=MAX(COALESCE(tokens.best_score,0),COALESCE(excluded.best_score,0)), "
            "symbol=COALESCE(NULLIF(excluded.symbol,''),tokens.symbol)", row)

    def update(self, table: str, id_: int, row: dict):
        sets = ",".join(f"{k}=?" for k in row)
        self.conn.execute(f"UPDATE {table} SET {sets} WHERE id=?", [*row.values(), id_])

    def query(self, sql: str, args=()):
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def kv_get(self, k, default=None):
        r = self.conn.execute("SELECT v FROM kv WHERE k=?", (k,)).fetchone()
        return json.loads(r[0]) if r else default

    def kv_set(self, k, v):
        self.conn.execute("INSERT INTO kv(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v",
                          (k, json.dumps(v, default=str)))

    def log_change(self, ts, kind, detail):
        self.insert("changelog", {"ts": ts, "kind": kind, "detail": detail})

    def commit(self):
        self.conn.commit()
