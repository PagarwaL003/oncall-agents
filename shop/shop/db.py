"""Database engine with a small, strict connection pool, its gauges, and the leak fault."""

import threading
from collections.abc import Callable

from prometheus_client import Gauge
from sqlalchemy import Connection, Engine, create_engine

from . import settings

POOL_IN_USE = Gauge("db_pool_connections_in_use", "Database connections checked out of the pool")
POOL_SIZE = Gauge("db_pool_size", "Size of the database connection pool")


def make_engine() -> Engine:
    # A small pool and a short wait make connection exhaustion fail fast and visibly,
    # the way it does in production under load.
    engine = create_engine(
        settings.DATABASE_URL,
        pool_size=settings.DB_POOL_SIZE,
        max_overflow=0,
        pool_timeout=settings.DB_POOL_TIMEOUT_S,
        pool_pre_ping=True,
    )
    if settings.TELEMETRY:
        from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

        SQLAlchemyInstrumentor().instrument(engine=engine)
    POOL_IN_USE.set_function(lambda: engine.pool.checkedout())
    POOL_SIZE.set(engine.pool.size())
    return engine


class Leak:
    """The connection-leak fault: while `active()` is true, each `one()` keeps a connection.

    Requests queue in engine.connect() while the pool is full. Without the lock, each connection
    `release()` freed went straight to a queued request that leaked it again, so the pool never
    drained after the fault was switched off.
    """

    def __init__(self, engine: Callable[[], Engine], active: Callable[[], bool]):
        self._engine = engine  # a callable, so tests can swap the module's engine
        self._active = active
        self._leaked: list[Connection] = []
        self._lock = threading.Lock()

    def one(self) -> None:
        """Check out a connection and keep it, unless the fault was switched off meanwhile."""
        conn = self._engine().connect()
        with self._lock:
            if self._active():
                self._leaked.append(conn)
                return
        conn.close()

    def release(self) -> None:
        with self._lock:
            while self._leaked:
                self._leaked.pop().close()

    def __len__(self) -> int:
        return len(self._leaked)
