"""Every model call the app makes, with what the provider said it used.

Kept apart from the sessions: Enhance, routing and web search spend without one,
and the totals have to outlive a deleted history. No prompt or answer text is
stored here.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import closing, contextmanager
from contextvars import ContextVar
from datetime import datetime
from pathlib import Path
from typing import Iterable, Optional

from pydantic import BaseModel

ENHANCE, ROUTING, WEB_SEARCH = "Enhance", "routing", "web search"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS model_usage (
    at REAL NOT NULL, run_id TEXT NOT NULL, purpose TEXT NOT NULL,
    seat TEXT NOT NULL, model TEXT, ok INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL, output_tokens INTEGER NOT NULL,
    estimated INTEGER NOT NULL, cost_usd REAL, billed INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS model_usage_run ON model_usage (run_id);
CREATE INDEX IF NOT EXISTS model_usage_at ON model_usage (at);
"""

_run: ContextVar[str] = ContextVar("gangof8_usage_run", default="")


class Usage(BaseModel):
    """One call. ``cost_usd`` is only ever a figure the provider gave."""

    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: Optional[float] = None
    # False: the figure is the API list price (the Claude CLI reports that even
    # when a subscription covers the call), not necessarily money charged.
    billed: bool = False
    # True: the provider reported nothing, so this is text length / 4.
    estimated: bool = False


@contextmanager
def for_run(run_id: str):
    """Attribute calls made below this point, outside an agent call, to a run."""
    token = _run.set(run_id)
    try:
        yield
    finally:
        _run.reset(token)


def _connect(data_dir: Path) -> sqlite3.Connection:
    Path(data_dir).mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(Path(data_dir) / "usage.db", timeout=10)
    conn.executescript(_SCHEMA)
    return conn


def record(data_dir: Path, *, seat: str, purpose: str, run_id: str = "",
           model: Optional[str] = None, usage: Optional[Usage] = None,
           ok: bool = True) -> None:
    """A failed write is logged, never raised: the call has already been paid for."""
    used = usage or Usage()
    try:
        with closing(_connect(data_dir)) as conn, conn:
            conn.execute(
                "INSERT INTO model_usage VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (time.time(), run_id or _run.get(), purpose, seat, model, int(ok),
                 used.input_tokens, used.output_tokens, int(used.estimated),
                 used.cost_usd, int(used.billed)))
    except (OSError, sqlite3.Error):
        logging.getLogger(__name__).exception("model usage was not recorded")


def midnight() -> float:
    """The start of today on the user's own clock."""
    return datetime.now().astimezone().replace(
        hour=0, minute=0, second=0, microsecond=0).timestamp()


def summary(data_dir: Path, *, run_ids: Optional[Iterable[str]] = None,
            since: float = 0.0) -> dict:
    """Totals, and the same figures per seat and kind of call."""
    where, args = "at >= ?", [since]
    if run_ids is not None:
        ids = sorted(set(run_ids))
        where += f" AND run_id IN ({','.join('?' * len(ids))})"
        args += ids
    kinds = f"CASE WHEN purpose IN ('{ENHANCE}','{ROUTING}','{WEB_SEARCH}') THEN purpose ELSE '' END"
    with closing(_connect(data_dir)) as conn:
        rows = conn.execute(
            f"SELECT seat, {kinds} AS kind, COUNT(*), SUM(1 - ok), SUM(input_tokens),"
            " SUM(output_tokens), MAX(estimated),"
            " SUM(CASE WHEN billed THEN cost_usd END),"
            " SUM(CASE WHEN billed THEN NULL ELSE cost_usd END),"
            " SUM(cost_usd IS NULL)"
            f" FROM model_usage WHERE {where} GROUP BY seat, kind ORDER BY COUNT(*) DESC, seat",
            args).fetchall()
    seats = [{
        "seat": r[0], "kind": r[1], "calls": r[2], "failed": r[3], "input_tokens": r[4],
        "output_tokens": r[5], "estimated": bool(r[6]), "billed_usd": r[7] or 0.0,
        "list_price_usd": r[8] or 0.0, "calls_without_cost": r[9],
    } for r in rows]
    totals = {key: sum(s[key] for s in seats) for key in (
        "calls", "failed", "input_tokens", "output_tokens", "billed_usd",
        "list_price_usd", "calls_without_cost")}
    return {**totals, "estimated": any(s["estimated"] for s in seats), "seats": seats}
