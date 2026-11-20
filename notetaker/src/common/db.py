"""Engine construction shared by both services."""

from __future__ import annotations

from pathlib import Path

from sqlalchemy import Engine, create_engine, event


def _prepare_sqlite_path(url: str) -> None:
    """sqlite will not create intermediate directories for us."""
    if not url.startswith("sqlite"):
        return
    _, _, path = url.partition("///")
    if path and path != ":memory:":
        Path(path).expanduser().parent.mkdir(parents=True, exist_ok=True)


def make_engine(url: str) -> Engine:
    _prepare_sqlite_path(url)
    kwargs: dict = {"pool_pre_ping": True, "future": True}
    if url.startswith("sqlite"):
        kwargs["connect_args"] = {"check_same_thread": False}
    engine = create_engine(url, **kwargs)
    if url.startswith("sqlite"):

        @event.listens_for(engine, "connect")
        def _sqlite_pragmas(dbapi_connection, _record):  # pragma: no cover - driver glue
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine
