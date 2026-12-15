import sqlite3

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

import app.database  # noqa: F401 - registers the SQLite foreign_keys=ON listener
from app.db_errors import IntegrityViolation, classify_integrity_error
from app.migrations import upgrade_to_head
from tests.conftest import fake_postgres_integrity_error


@pytest.fixture()
def sqlite_engine(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path / 'db_errors.db'}")
    upgrade_to_head(engine)
    with engine.begin() as conn:
        for user_id, name in [(1, "alice"), (2, "bob")]:
            conn.execute(
                text(
                    "INSERT INTO users (id, username, email, hashed_password, created_at) "
                    "VALUES (:id, :name, :email, 'h', CURRENT_TIMESTAMP)"
                ),
                {"id": user_id, "name": name, "email": f"{name}@example.com"},
            )
        conn.execute(
            text(
                "INSERT INTO follows (follower_id, followed_id, created_at) "
                "VALUES (1, 2, CURRENT_TIMESTAMP)"
            )
        )
    return engine


def _sqlite_violation(engine, statement: str) -> IntegrityViolation:
    with engine.connect() as conn:
        with pytest.raises(IntegrityError) as excinfo:
            conn.execute(text(statement))
    assert isinstance(excinfo.value.orig, sqlite3.IntegrityError)
    return classify_integrity_error(excinfo.value)


@pytest.mark.parametrize(
    ("sqlstate", "constraint", "expected_kind"),
    [
        ("23505", "ix_users_username_lower", "unique"),
        ("23505", "follows_pkey", "unique"),
        ("23503", "follows_followed_id_fkey", "foreign_key"),
        ("23502", "some_not_null", "other"),
    ],
)
def test_postgres_errors_are_classified_by_sqlstate_and_constraint_name(
    sqlstate, constraint, expected_kind
):
    violation = classify_integrity_error(fake_postgres_integrity_error(sqlstate, constraint))

    assert violation == IntegrityViolation(kind=expected_kind, constraint=constraint)


def test_postgres_error_message_text_is_ignored():
    # The fake's message mentions "unique"/"foreign", but neither the SQLSTATE
    # nor the constraint name does - the classification must follow the latter.
    violation = classify_integrity_error(fake_postgres_integrity_error("23514", "some_check"))

    assert violation == IntegrityViolation(kind="other", constraint="some_check")


def test_unknown_driver_errors_are_unclassified():
    exc = IntegrityError("INSERT ...", {}, Exception("UNIQUE constraint failed: users.username"))

    assert classify_integrity_error(exc) == IntegrityViolation(kind="other", constraint=None)


@pytest.mark.parametrize(
    ("statement", "expected"),
    [
        (
            "INSERT INTO users (id, username, email, hashed_password, created_at) "
            "VALUES (3, 'alice', 'other@example.com', 'h', CURRENT_TIMESTAMP)",
            IntegrityViolation(kind="unique", constraint="users.username"),
        ),
        (
            "INSERT INTO users (id, username, email, hashed_password, created_at) "
            "VALUES (3, 'carol', 'alice@example.com', 'h', CURRENT_TIMESTAMP)",
            IntegrityViolation(kind="unique", constraint="users.email"),
        ),
        (
            "INSERT INTO users (id, username, email, hashed_password, created_at) "
            "VALUES (3, 'ALICE', 'carol@example.com', 'h', CURRENT_TIMESTAMP)",
            IntegrityViolation(kind="unique", constraint="ix_users_username_lower"),
        ),
        (
            "INSERT INTO users (id, username, email, hashed_password, created_at) "
            "VALUES (3, 'carol', 'ALICE@example.com', 'h', CURRENT_TIMESTAMP)",
            IntegrityViolation(kind="unique", constraint="ix_users_email_lower"),
        ),
        (
            "INSERT INTO follows (follower_id, followed_id, created_at) "
            "VALUES (1, 2, CURRENT_TIMESTAMP)",
            IntegrityViolation(
                kind="unique", constraint="follows.follower_id, follows.followed_id"
            ),
        ),
        (
            "INSERT INTO follows (follower_id, followed_id, created_at) "
            "VALUES (1, 99, CURRENT_TIMESTAMP)",
            # SQLite doesn't say which foreign key failed.
            IntegrityViolation(kind="foreign_key", constraint=None),
        ),
    ],
)
def test_sqlite_errors_are_classified_by_error_code_and_constraint_detail(
    sqlite_engine, statement, expected
):
    assert _sqlite_violation(sqlite_engine, statement) == expected
