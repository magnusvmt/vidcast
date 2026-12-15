"""Identify which constraint an IntegrityError violated, without parsing prose.

Routers need to tell "this specific unique/foreign-key constraint fired"
apart from any other integrity failure. Substring-matching the driver's error
message for words like "unique" or "username" is fragile: the wording isn't a
stable API, and any future constraint whose name contains one of those words
would be silently misclassified. Instead this reads the structured fields each
driver provides:

- psycopg (Postgres): ``orig.sqlstate`` (23505 unique, 23503 foreign key) and
  ``orig.diag.constraint_name``.
- sqlite3 (tests): ``orig.sqlite_errorname`` for the violation kind. SQLite
  has no structured constraint name, so the constraint is taken from the fixed
  ``"... constraint failed: <detail>"`` message suffix: a column list such as
  ``users.username`` for column constraints, or the index name for expression
  indexes (reported as ``index '<name>'``). SQLite doesn't identify which
  foreign key failed, so foreign-key violations have no constraint.

Callers compare ``constraint`` against an explicit allowlist (exact match)
and re-raise anything else.
"""

import sqlite3
from dataclasses import dataclass
from typing import Literal

from sqlalchemy.exc import IntegrityError

ViolationKind = Literal["unique", "foreign_key", "other"]

_POSTGRES_KINDS: dict[str, ViolationKind] = {
    "23505": "unique",  # unique_violation (includes primary keys)
    "23503": "foreign_key",  # foreign_key_violation
}

_SQLITE_KINDS: dict[str, ViolationKind] = {
    "SQLITE_CONSTRAINT_UNIQUE": "unique",
    "SQLITE_CONSTRAINT_PRIMARYKEY": "unique",
    "SQLITE_CONSTRAINT_FOREIGNKEY": "foreign_key",
}

_SQLITE_DETAIL_SEPARATOR = "constraint failed: "


@dataclass(frozen=True)
class IntegrityViolation:
    kind: ViolationKind
    # Postgres constraint name, or SQLite's constraint detail (see module docstring).
    constraint: str | None


def classify_integrity_error(exc: IntegrityError) -> IntegrityViolation:
    orig = exc.orig

    diag = getattr(orig, "diag", None)
    if diag is not None:  # psycopg
        return IntegrityViolation(
            kind=_POSTGRES_KINDS.get(getattr(orig, "sqlstate", None) or "", "other"),
            constraint=diag.constraint_name,
        )

    if isinstance(orig, sqlite3.IntegrityError):
        return IntegrityViolation(
            kind=_SQLITE_KINDS.get(getattr(orig, "sqlite_errorname", ""), "other"),
            constraint=_sqlite_constraint_detail(str(orig)),
        )

    return IntegrityViolation(kind="other", constraint=None)


def _sqlite_constraint_detail(message: str) -> str | None:
    _, separator, detail = message.partition(_SQLITE_DETAIL_SEPARATOR)
    if not separator or not detail:
        return None
    if detail.startswith("index '") and detail.endswith("'"):
        return detail[len("index '") : -1]
    return detail
