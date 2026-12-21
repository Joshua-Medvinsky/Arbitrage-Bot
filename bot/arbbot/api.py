"""Read-only HTTP + WebSocket API over the bot's SQLite store (replaces both old socket.io servers).

The engine writes the database; this process only reads it (SQLite ``mode=ro``), so nothing here can change
what the bot does. There are deliberately no write endpoints: no start/stop, no config edits, and the live
opt-in can only be set in the engine's environment, never from the dashboard.

    GET  /api/health          liveness
    GET  /api/status          engine status (mode, chain id, block, RPC health), counts, realised PnL summary
    GET  /api/opportunities   newest first; ?limit=&after_id=&status=
    GET  /api/executions      newest first; ?limit=&after_id=&status=
    GET  /api/pnl             cumulative realised net PnL (USD) series + per-token totals
    GET  /api/config          the engine's effective non-secret settings
    WS   /ws                  pushes a snapshot on connect and whenever the database changes

Big integers (token amounts in raw units) are JSON strings, with the token's decimals alongside.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from arbbot.store import Store

log = logging.getLogger(__name__)

DEFAULT_PAGE = 100
MAX_PAGE = 1_000


def create_app(
    db_path: Path | str, static_dir: Path | str | None = None, ws_interval_s: float = 1.0
) -> FastAPI:
    db = Path(db_path)
    app = FastAPI(title="arbbot", version="2.0.0", docs_url="/api/docs", openapi_url="/api/openapi.json")

    def ready() -> bool:
        """The engine has created the database AND its tables (the file appears a moment before them)."""
        if not db.exists():
            return False
        try:
            st = Store.open_readonly(db)
        except sqlite3.OperationalError:
            return False
        try:
            return st.has_schema()
        finally:
            st.close()

    @contextlib.contextmanager
    def reader() -> Iterator[Store]:
        if not ready():
            raise HTTPException(503, f"no database yet at {db.name}: start the engine first")
        st = Store.open_readonly(db)
        try:
            yield st
        finally:
            st.close()

    def status_payload(st: Store) -> dict[str, Any]:
        status = st.status()
        status.pop("config", None)
        return {
            "status": status,
            "counts": st.count_opportunities(),
            "rejections": st.rejection_reasons(),
            "realized": st.realized_summary(),
            "cumulative_net_usd": st.cumulative_net_usd(),
        }

    def pnl_payload(st: Store) -> dict[str, Any]:
        return {
            "series": st.pnl_series(),
            "cumulative_net_usd": st.cumulative_net_usd(),
            "realized": st.realized_summary(),
        }

    def snapshot(st: Store) -> dict[str, Any]:
        return {
            "type": "snapshot",
            **status_payload(st),
            "opportunities": st.opportunities(limit=DEFAULT_PAGE),
            "executions": st.executions(limit=DEFAULT_PAGE),
            "pnl": pnl_payload(st),
            "config": st.status().get("config", {}),
        }

    def fingerprint(st: Store) -> tuple[Any, ...]:
        row = st._db.execute(
            "SELECT (SELECT COALESCE(MAX(id),0) FROM opportunities), (SELECT COALESCE(MAX(id),0) FROM executions),"
            " (SELECT COUNT(*) FROM executions WHERE status='pending'),"
            " (SELECT value FROM status WHERE key='last_update')"
        ).fetchone()
        return tuple(row)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {"ok": True, "db": ready()}

    @app.get("/api/status")
    def status() -> dict[str, Any]:
        with reader() as st:
            return status_payload(st)

    @app.get("/api/opportunities")
    def opportunities(
        limit: int = Query(DEFAULT_PAGE, ge=1, le=MAX_PAGE),
        after_id: int = Query(0, ge=0),
        status: str | None = None,
    ) -> dict[str, Any]:
        with reader() as st:
            return {"items": st.opportunities(limit=limit, after_id=after_id, status=status)}

    @app.get("/api/executions")
    def executions(
        limit: int = Query(DEFAULT_PAGE, ge=1, le=MAX_PAGE),
        after_id: int = Query(0, ge=0),
        status: str | None = None,
    ) -> dict[str, Any]:
        with reader() as st:
            return {"items": st.executions(limit=limit, after_id=after_id, status=status)}

    @app.get("/api/pnl")
    def pnl() -> dict[str, Any]:
        with reader() as st:
            return pnl_payload(st)

    @app.get("/api/config")
    def config() -> dict[str, Any]:
        with reader() as st:
            return {"config": st.status().get("config", {}), "read_only": True}

    @app.websocket("/ws")
    async def ws(socket: WebSocket) -> None:
        await socket.accept()
        last: tuple[Any, ...] | None = None
        try:
            while True:
                if last is not None or ready():
                    st = Store.open_readonly(db)
                    try:
                        fp = fingerprint(st)
                        if fp != last:
                            await socket.send_json(snapshot(st))
                            last = fp
                    finally:
                        st.close()
                else:
                    await socket.send_json({"type": "waiting", "detail": "no database yet"})
                await asyncio.sleep(ws_interval_s)
        except (WebSocketDisconnect, RuntimeError):
            return

    if static_dir is not None and Path(static_dir).is_dir():
        static = Path(static_dir)
        if (static / "assets").is_dir():
            app.mount("/assets", StaticFiles(directory=static / "assets"), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str) -> FileResponse:
            target = (static / path).resolve()
            if path and target.is_file() and static.resolve() in target.parents:
                return FileResponse(target)
            return FileResponse(static / "index.html")

    return app
