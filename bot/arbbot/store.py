"""SQLite persistence: status, discovered pools, every opportunity (incl. rejections with a reason) and
executions with realised PnL. The API and dashboard read only from here.

Big integers (token base units, wei) are stored as TEXT to avoid SQLite's 64-bit limit.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS status (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pools (
    address TEXT PRIMARY KEY,
    dex TEXT NOT NULL,
    kind TEXT NOT NULL,
    token0 TEXT NOT NULL,
    token1 TEXT NOT NULL,
    fee INTEGER NOT NULL,
    stable INTEGER NOT NULL,
    label TEXT NOT NULL,
    tracked INTEGER NOT NULL,
    note TEXT
);
CREATE TABLE IF NOT EXISTS opportunities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    block INTEGER NOT NULL,
    cycle_id TEXT NOT NULL,
    pair TEXT NOT NULL,
    route TEXT NOT NULL,
    pools TEXT NOT NULL,
    borrow_token TEXT NOT NULL,
    borrow_symbol TEXT NOT NULL,
    borrow_decimals INTEGER NOT NULL,
    edge_bps REAL,
    amount TEXT,
    gross_profit TEXT,
    premium TEXT,
    gas_cost_token TEXT,
    predicted_net TEXT,
    predicted_net_usd REAL,
    min_profit TEXT,
    simulated_profit TEXT,
    status TEXT NOT NULL,
    reason TEXT,
    detail TEXT,
    tx_hash TEXT
);
CREATE INDEX IF NOT EXISTS idx_opp_status ON opportunities(status);
CREATE TABLE IF NOT EXISTS executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    opportunity_id INTEGER NOT NULL REFERENCES opportunities(id),
    ts REAL NOT NULL,
    tx_hash TEXT NOT NULL UNIQUE,
    block INTEGER,
    status TEXT NOT NULL,
    borrow_token TEXT NOT NULL,
    borrow_symbol TEXT NOT NULL,
    borrow_decimals INTEGER NOT NULL,
    amount TEXT NOT NULL,
    predicted_profit TEXT NOT NULL,
    realized_profit TEXT,
    gas_used INTEGER,
    gas_cost_wei TEXT,
    gas_cost_token TEXT,
    realized_net TEXT,
    realized_usd REAL,
    realized_net_usd REAL,
    error TEXT
);
"""

# Opportunity statuses
EXECUTED = "executed"  # tx mined and succeeded
PENDING = "pending"  # tx sent, receipt not yet seen
REVERTED = "reverted"  # tx mined but reverted (cost = gas only)
REJECTED = "rejected"  # not sent; see `reason`
WOULD_EXECUTE = "would_execute"  # paper mode: passed every check but paper never signs

# Machine-readable rejection reasons
BELOW_MIN_PROFIT = "below_min_profit"
NO_EDGE = "no_edge"
LIQUIDITY_TOO_LOW = "liquidity_too_low"
SIM_REVERTED = "sim_reverted"
STALE_STATE = "stale_state"
NO_PRICE = "no_price"
IN_FLIGHT = "in_flight"
SIM_UNAVAILABLE = "sim_unavailable"
SEND_FAILED = "send_failed"  # the node refused the transaction, or it is above the live cap
TX_DROPPED = "tx_dropped"  # sent, but never mined and no longer known to the node
REJECTION_REASONS = frozenset(
    {
        BELOW_MIN_PROFIT,
        NO_EDGE,
        LIQUIDITY_TOO_LOW,
        SIM_REVERTED,
        STALE_STATE,
        NO_PRICE,
        IN_FLIGHT,
        SIM_UNAVAILABLE,
        SEND_FAILED,
        TX_DROPPED,
    }
)


class WrongChainDatabase(RuntimeError):
    """This database holds another chain's trades. Mixing them would corrupt PnL and the loss kill switch."""


@dataclass
class OpportunityRow:
    id: int
    status: str
    reason: str | None


class Store:
    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        if str(path) != ":memory:":
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript(SCHEMA)

    @classmethod
    def open_readonly(cls, path: Path | str) -> Store:
        """A read-only handle (SQLite ``mode=ro``): the API can never write, by construction."""
        self = cls.__new__(cls)
        self.path = Path(path)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(f"file:{self.path}?mode=ro", uri=True, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        return self

    def claim_chain(self, chain_key: str) -> None:
        """One database per chain, so profits on a fork can never offset losses on a real network."""
        owner = self.status().get("chain_key")
        if owner is not None and owner != chain_key:
            raise WrongChainDatabase(
                f"{self.path.name} belongs to {owner}, not {chain_key}; use another --db / ARBBOT_DB_PATH"
            )
        self.set_status(chain_key=chain_key)

    def has_schema(self) -> bool:
        """True once every table exists (``executions`` is created last)."""
        try:
            q = "SELECT 1 FROM sqlite_master WHERE type='table' AND name='executions'"
            return self._db.execute(q).fetchone() is not None
        except sqlite3.OperationalError:
            return False

    def realized_summary(self) -> list[dict[str, Any]]:
        """Per borrow token: successful trades, reverted trades, realised profit (raw units, as text) and net USD."""
        rows = self._db.execute(
            "SELECT borrow_token, borrow_symbol, borrow_decimals, status, realized_profit, realized_net_usd "
            "FROM executions WHERE status IN ('success','reverted')"
        ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            d = out.setdefault(
                r["borrow_token"],
                {
                    "token": r["borrow_token"],
                    "symbol": r["borrow_symbol"],
                    "decimals": r["borrow_decimals"],
                    "success": 0,
                    "reverted": 0,
                    "realized_profit": 0,
                    "net_usd": 0.0,
                },
            )
            d["success" if r["status"] == "success" else "reverted"] += 1
            if r["status"] == "success":
                d["realized_profit"] += int(r["realized_profit"] or 0)
            d["net_usd"] += float(r["realized_net_usd"] or 0.0)
        for d in out.values():
            d["realized_profit"] = str(d["realized_profit"])
        return sorted(out.values(), key=lambda d: d["symbol"])

    def close(self) -> None:
        self._db.close()

    # ---------------------------------------------------------------- status
    def set_status(self, **values: Any) -> None:
        with self._lock:
            for k, v in values.items():
                self._db.execute(
                    "INSERT INTO status(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (k, json.dumps(v)),
                )

    def status(self) -> dict[str, Any]:
        rows = self._db.execute("SELECT key, value FROM status").fetchall()
        return {r["key"]: json.loads(r["value"]) for r in rows}

    # ---------------------------------------------------------------- pools
    def upsert_pool(self, pool: Any, tracked: bool, note: str | None = None) -> None:
        with self._lock:
            self._db.execute(
                """INSERT INTO pools(address, dex, kind, token0, token1, fee, stable, label, tracked, note)
                   VALUES(?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(address) DO UPDATE SET tracked=excluded.tracked, note=excluded.note, fee=excluded.fee""",
                (
                    pool.address,
                    pool.dex,
                    pool.kind,
                    pool.token0,
                    pool.token1,
                    pool.fee,
                    int(pool.stable),
                    pool.label,
                    int(tracked),
                    note,
                ),
            )

    def pools(self) -> list[dict[str, Any]]:
        return [dict(r) for r in self._db.execute("SELECT * FROM pools ORDER BY tracked DESC, dex, address")]

    # ---------------------------------------------------------------- opportunities
    def add_opportunity(self, **f: Any) -> int:
        f.setdefault("ts", time.time())
        for k in (
            "amount",
            "gross_profit",
            "premium",
            "gas_cost_token",
            "predicted_net",
            "min_profit",
            "simulated_profit",
        ):
            if f.get(k) is not None:
                f[k] = str(int(f[k]))
        if isinstance(f.get("pools"), list):
            f["pools"] = json.dumps(f["pools"])
        cols = ", ".join(f)
        qs = ", ".join("?" for _ in f)
        with self._lock:
            cur = self._db.execute(f"INSERT INTO opportunities({cols}) VALUES({qs})", tuple(f.values()))
            return int(cur.lastrowid or 0)

    def update_opportunity(self, opp_id: int, **f: Any) -> None:
        if not f:
            return
        sets = ", ".join(f"{k}=?" for k in f)
        with self._lock:
            self._db.execute(f"UPDATE opportunities SET {sets} WHERE id=?", (*f.values(), opp_id))

    def opportunities(
        self, limit: int = 200, after_id: int = 0, status: str | None = None
    ) -> list[dict[str, Any]]:
        q = "SELECT * FROM opportunities WHERE id > ?"
        args: list[Any] = [after_id]
        if status:
            q += " AND status = ?"
            args.append(status)
        q += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._db.execute(q, args)]

    def count_opportunities(self) -> dict[str, int]:
        rows = self._db.execute("SELECT status, COUNT(*) AS n FROM opportunities GROUP BY status")
        return {r["status"]: int(r["n"]) for r in rows}

    def rejection_reasons(self) -> dict[str, int]:
        rows = self._db.execute(
            "SELECT reason, COUNT(*) AS n FROM opportunities WHERE status='rejected' GROUP BY reason"
        )
        return {r["reason"]: int(r["n"]) for r in rows}

    # ---------------------------------------------------------------- executions
    def add_execution(self, **f: Any) -> int:
        f.setdefault("ts", time.time())
        for k in (
            "amount",
            "predicted_profit",
            "realized_profit",
            "gas_cost_wei",
            "gas_cost_token",
            "realized_net",
        ):
            if f.get(k) is not None:
                f[k] = str(int(f[k]))
        cols = ", ".join(f)
        qs = ", ".join("?" for _ in f)
        with self._lock:
            cur = self._db.execute(f"INSERT INTO executions({cols}) VALUES({qs})", tuple(f.values()))
            return int(cur.lastrowid or 0)

    def update_execution(self, tx_hash: str, **f: Any) -> None:
        for k in ("realized_profit", "gas_cost_wei", "gas_cost_token", "realized_net"):
            if f.get(k) is not None:
                f[k] = str(int(f[k]))
        sets = ", ".join(f"{k}=?" for k in f)
        with self._lock:
            self._db.execute(f"UPDATE executions SET {sets} WHERE tx_hash=?", (*f.values(), tx_hash))

    def executions(
        self, limit: int = 200, after_id: int = 0, status: str | None = None
    ) -> list[dict[str, Any]]:
        """Newest first, with the route of the opportunity each execution came from."""
        q = (
            "SELECT e.*, o.route AS route FROM executions e LEFT JOIN opportunities o ON o.id = e.opportunity_id "
            "WHERE e.id > ?"
        )
        args: list[Any] = [after_id]
        if status:
            q += " AND e.status = ?"
            args.append(status)
        q += " ORDER BY e.id DESC LIMIT ?"
        args.append(limit)
        return [dict(r) for r in self._db.execute(q, args)]

    def pending_executions(self) -> list[dict[str, Any]]:
        """Sent but not yet settled, with the block it was detected at (``sent_block``) and its pools."""
        q = (
            "SELECT e.*, o.block AS sent_block, o.pools AS pools FROM executions e LEFT JOIN opportunities o "
            "ON o.id = e.opportunity_id WHERE e.status='pending' ORDER BY e.id"
        )
        return [dict(r) for r in self._db.execute(q)]

    def pnl_series(self) -> list[dict[str, Any]]:
        """Cumulative realised net PnL (USD) over mined executions, oldest first."""
        rows = self._db.execute(
            "SELECT id, ts, block, tx_hash, status, realized_net_usd FROM executions "
            "WHERE status IN ('success','reverted') ORDER BY id"
        ).fetchall()
        total = 0.0
        out = []
        for r in rows:
            total += float(r["realized_net_usd"] or 0.0)
            out.append(
                {
                    "id": r["id"],
                    "ts": r["ts"],
                    "block": r["block"],
                    "tx_hash": r["tx_hash"],
                    "status": r["status"],
                    "net_usd": r["realized_net_usd"],
                    "cumulative_usd": total,
                }
            )
        return out

    def realized_by_token(self) -> dict[str, int]:
        """Sum of realised profit (token units, before gas) per borrow token over successful executions."""
        out: dict[str, int] = {}
        for r in self._db.execute(
            "SELECT borrow_token, realized_profit FROM executions WHERE status='success'"
        ):
            out[r["borrow_token"]] = out.get(r["borrow_token"], 0) + int(r["realized_profit"] or 0)
        return out

    def cumulative_net_usd(self) -> float:
        row = self._db.execute(
            "SELECT COALESCE(SUM(realized_net_usd), 0) AS s FROM executions WHERE status IN ('success','reverted')"
        ).fetchone()
        return float(row["s"])
