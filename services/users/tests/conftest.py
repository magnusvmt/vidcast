from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

import app.main as main_module
from app.database import get_db
from app.main import app


def fail_next_commit_with(monkeypatch, exc):
    def raising_commit(self):
        raise exc

    monkeypatch.setattr(Session, "commit", raising_commit)


@pytest.fixture()
def client(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    # main.py's lifespan/healthz use the module-global `engine` directly (not the
    # get_db dependency), so it must be patched too - otherwise they'd silently
    # run migrations against and connect to the real default sqlite file on disk
    # instead of this test's isolated in-memory database. Schema creation itself
    # happens via the lifespan's Alembic migration when TestClient starts up below,
    # not here - running Base.metadata.create_all first would conflict with it.
    monkeypatch.setattr(main_module, "engine", engine)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()


def register_and_login(client: TestClient, username: str, password: str = "s3cret-pass") -> str:
    client.post(
        "/auth/register",
        json={"username": username, "email": f"{username}@example.com", "password": password},
    )
    response = client.post("/auth/login", data={"username": username, "password": password})
    return response.json()["access_token"]


def fake_postgres_integrity_error(sqlstate: str, constraint_name: str | None) -> IntegrityError:
    """Build an IntegrityError shaped like one wrapping a psycopg error.

    psycopg's Diagnostic is only populated from a real server result, so it
    can't be constructed directly; this mirrors the attributes we read
    (orig.sqlstate, orig.diag.constraint_name). The message deliberately
    contains misleading keywords so a substring-based classifier would be
    caught out.
    """
    orig = Exception("unique foreign username email - this text must not be parsed")
    orig.sqlstate = sqlstate
    orig.diag = SimpleNamespace(constraint_name=constraint_name)
    return IntegrityError("INSERT ...", {}, orig)
