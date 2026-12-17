from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import ColumnElement, func, literal, select, tuple_
from sqlalchemy.engine import Engine

from server.configurations import DatabaseSettings
from server.repositories.database.engine import build_engine, build_session_factory
from server.repositories.schemas import Base


_TIMESTAMP_FORMAT = "%Y-%m-%d %H:%M:%f"


###############################################################################
def contains_pattern(value: str) -> str:
    """Build a case-insensitive SQLite LIKE pattern with escaped wildcards."""

    escaped = value.casefold().replace("\\", "\\\\")
    escaped = escaped.replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


###############################################################################
class NewestFirstPage:
    """Keyset order over a timestamp and an id, newest first.

    SQLite compares timestamps as text, and one column holds both the
    "10:00:00" of a server default and the "10:00:00.000000" of a bound value.
    Order and cursor use one normalized form, so no row repeats or is skipped.
    """

    # -------------------------------------------------------------------------
    def __init__(self, timestamp: Any, identifier: Any) -> None:
        self._key = tuple_(func.strftime(_TIMESTAMP_FORMAT, timestamp), identifier)
        self.order_by = [item.desc() for item in self._key.clauses]

    # -------------------------------------------------------------------------
    def after(self, cursor: tuple[datetime, str]) -> ColumnElement[bool]:
        """Rows that follow the last one of the previous page."""

        timestamp, identifier = cursor
        return self._key < tuple_(
            func.strftime(_TIMESTAMP_FORMAT, timestamp), literal(identifier)
        )


###############################################################################
class SQLiteRepository:
    # -------------------------------------------------------------------------
    def __init__(self, settings: DatabaseSettings) -> None:
        self.settings = settings
        db_path = Path(self.settings.database_path)
        self.db_path = str(db_path)
        self.engine: Engine = build_engine(self.settings)
        self.session_factory = build_session_factory(self.engine)
        self.session = self.session_factory

    # -------------------------------------------------------------------------
    def count_records(self, model: type[Base]) -> int:
        with self.session_factory() as session:
            value = session.scalar(select(func.count()).select_from(model)) or 0
        return int(value)
