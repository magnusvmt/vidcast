import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tests.conftest import fake_postgres_integrity_error

def test_register_creates_account(client):
    response = client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    assert response.status_code == 201
    body = response.json()
    assert body["username"] == "alice"
    assert body["email"] == "alice@example.com"
    assert "password" not in body
    assert "hashed_password" not in body


def test_register_rejects_duplicate_username(client):
    payload = {"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"}
    client.post("/auth/register", json=payload)

    response = client.post(
        "/auth/register",
        json={**payload, "email": "someone-else@example.com"},
    )

    assert response.status_code == 409


def test_register_rejects_duplicate_username_case_insensitively(client):
    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    response = client.post(
        "/auth/register",
        json={"username": "Alice", "email": "someone-else@example.com", "password": "s3cret-pass"},
    )

    assert response.status_code == 409


def test_register_normalizes_username_to_lowercase(client):
    response = client.post(
        "/auth/register",
        json={"username": "Alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    assert response.status_code == 201
    assert response.json()["username"] == "alice"


def test_login_accepts_username_case_insensitively(client):
    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    response = client.post(
        "/auth/login", data={"username": "Alice", "password": "s3cret-pass"}
    )

    assert response.status_code == 200


def test_register_rejects_duplicate_email_case_insensitively(client):
    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    response = client.post(
        "/auth/register",
        json={"username": "someone-else", "email": "Alice@Example.com", "password": "s3cret-pass"},
    )

    assert response.status_code == 409


def test_register_normalizes_email_to_lowercase(client):
    response = client.post(
        "/auth/register",
        json={"username": "alice", "email": "Alice@Example.COM", "password": "s3cret-pass"},
    )

    assert response.status_code == 201
    assert response.json()["email"] == "alice@example.com"


def test_login_returns_access_token_for_valid_credentials(client):
    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    response = client.post(
        "/auth/login", data={"username": "alice", "password": "s3cret-pass"}
    )

    assert response.status_code == 200
    body = response.json()
    assert body["token_type"] == "bearer"
    assert body["access_token"]


def test_login_rejects_wrong_password(client):
    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    response = client.post(
        "/auth/login", data={"username": "alice", "password": "wrong-password"}
    )

    assert response.status_code == 401


def test_login_rejects_unknown_username(client):
    response = client.post(
        "/auth/login", data={"username": "ghost", "password": "irrelevant"}
    )

    assert response.status_code == 401


def test_login_rejects_password_over_bcrypt_byte_limit(client):
    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    response = client.post(
        "/auth/login", data={"username": "alice", "password": "x" * 73}
    )

    assert response.status_code == 401


def test_login_never_hands_oversized_password_to_bcrypt(client, monkeypatch):
    import app.routers.auth as auth_module

    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    seen_passwords = []
    real_verify_password = auth_module.verify_password

    def spy_verify_password(password, hashed_password):
        seen_passwords.append(password)
        return real_verify_password(password, hashed_password)

    monkeypatch.setattr(auth_module, "verify_password", spy_verify_password)

    # Comfortably over bcrypt's 72-byte limit but still well under the
    # request body size limit (see MaxBodySizeMiddleware / test_body_size_limit.py),
    # so this test exercises auth.py's own oversized-password guard rather
    # than the earlier body-size rejection.
    oversized_password = "x" * 1_000
    response = client.post(
        "/auth/login", data={"username": "alice", "password": oversized_password}
    )

    assert response.status_code == 401
    assert len(seen_passwords) == 1
    assert seen_passwords[0] != oversized_password
    assert len(seen_passwords[0].encode("utf-8")) <= 72


def test_register_rejects_password_over_bcrypt_byte_limit(client):
    response = client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "x" * 73},
    )

    assert response.status_code == 422


def test_register_rejects_too_short_password(client):
    response = client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "short"},
    )

    assert response.status_code == 422


def test_register_rejects_password_over_bcrypt_byte_limit_with_multibyte_chars(client):
    # 24 "🙂" chars is 24 chars (well under a naive 72-char cap) but 96 bytes in UTF-8.
    response = client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "🙂" * 24},
    )

    assert response.status_code == 422


def test_register_rejects_reserved_username(client):
    response = client.post(
        "/auth/register",
        json={"username": "me", "email": "me@example.com", "password": "s3cret-pass"},
    )

    assert response.status_code == 422


def test_register_rejects_username_with_invalid_characters(client):
    response = client.post(
        "/auth/register",
        json={"username": "alice smith", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    assert response.status_code == 422


def test_register_rejects_too_short_username(client):
    response = client.post(
        "/auth/register",
        json={"username": "ab", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    assert response.status_code == 422


def _set_login_limits(monkeypatch, max_attempts=2):
    import app.routers.auth as auth_module
    from app.rate_limit import RateLimiter

    ip_limiter = RateLimiter(max_attempts=max_attempts, window_seconds=60.0, lockout_seconds=60.0)
    username_limiter = RateLimiter(
        max_attempts=max_attempts, window_seconds=60.0, lockout_seconds=60.0
    )
    monkeypatch.setattr(auth_module, "login_ip_limiter", ip_limiter)
    monkeypatch.setattr(auth_module, "login_username_limiter", username_limiter)
    return ip_limiter, username_limiter


def _set_register_limits(monkeypatch, max_attempts=2):
    import app.routers.auth as auth_module
    from app.rate_limit import RateLimiter

    ip_limiter = RateLimiter(max_attempts=max_attempts, window_seconds=60.0, lockout_seconds=60.0)
    monkeypatch.setattr(auth_module, "register_ip_limiter", ip_limiter)
    return ip_limiter


def test_login_locks_out_after_too_many_failed_attempts_from_one_ip(client, monkeypatch):
    _set_login_limits(monkeypatch, max_attempts=2)
    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    for _ in range(2):
        response = client.post(
            "/auth/login", data={"username": "alice", "password": "wrong-password"}
        )
        assert response.status_code == 401

    response = client.post(
        "/auth/login", data={"username": "alice", "password": "wrong-password"}
    )

    assert response.status_code == 429
    assert "Retry-After" in response.headers


def test_login_lockout_also_applies_to_the_correct_password(client, monkeypatch):
    _set_login_limits(monkeypatch, max_attempts=2)
    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )
    for _ in range(2):
        client.post("/auth/login", data={"username": "alice", "password": "wrong-password"})

    response = client.post(
        "/auth/login", data={"username": "alice", "password": "s3cret-pass"}
    )

    assert response.status_code == 429


def test_login_lockout_is_tracked_per_username_independent_of_ip(client, monkeypatch):
    # Only tighten the per-username limiter here; the per-IP limiter stays at
    # its default (higher) budget so this isolates the username dimension -
    # both requests below still come from the same client IP.
    import app.routers.auth as auth_module
    from app.rate_limit import RateLimiter

    monkeypatch.setattr(
        auth_module,
        "login_username_limiter",
        RateLimiter(max_attempts=2, window_seconds=60.0, lockout_seconds=60.0),
    )
    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )
    client.post(
        "/auth/register",
        json={"username": "bob", "email": "bob@example.com", "password": "s3cret-pass"},
    )
    for _ in range(2):
        client.post("/auth/login", data={"username": "alice", "password": "wrong-password"})

    response = client.post("/auth/login", data={"username": "bob", "password": "s3cret-pass"})

    assert response.status_code == 200


def test_successful_login_resets_the_lockout_counters(client, monkeypatch):
    _set_login_limits(monkeypatch, max_attempts=2)
    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    client.post("/auth/login", data={"username": "alice", "password": "wrong-password"})
    response = client.post(
        "/auth/login", data={"username": "alice", "password": "s3cret-pass"}
    )
    assert response.status_code == 200

    # The earlier failed attempt shouldn't count against the now-reset budget.
    for _ in range(2):
        response = client.post(
            "/auth/login", data={"username": "alice", "password": "wrong-password"}
        )
        assert response.status_code == 401


def test_login_lockout_is_tracked_per_ip_independent_of_username(client, monkeypatch):
    # Only tighten the per-IP limiter here; the per-username limiter stays at
    # its default (higher) budget so this isolates the IP dimension - both
    # requests below use the same username.
    import app.routers.auth as auth_module
    from app.rate_limit import RateLimiter

    monkeypatch.setattr(
        auth_module,
        "login_ip_limiter",
        RateLimiter(max_attempts=2, window_seconds=60.0, lockout_seconds=60.0),
    )
    client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )
    for i in range(2):
        client.post(
            "/auth/login",
            data={"username": "alice", "password": "wrong-password"},
            headers={"X-Forwarded-For": "10.0.0.1"},
        )

    blocked = client.post(
        "/auth/login",
        data={"username": "alice", "password": "s3cret-pass"},
        headers={"X-Forwarded-For": "10.0.0.1"},
    )
    allowed = client.post(
        "/auth/login",
        data={"username": "alice", "password": "s3cret-pass"},
        headers={"X-Forwarded-For": "10.0.0.2"},
    )

    assert blocked.status_code == 429
    assert allowed.status_code == 200


def test_register_rate_limits_repeated_attempts_from_one_ip(client, monkeypatch):
    _set_register_limits(monkeypatch, max_attempts=2)

    for i in range(2):
        response = client.post(
            "/auth/register",
            json={
                "username": f"user{i}",
                "email": f"user{i}@example.com",
                "password": "s3cret-pass",
            },
        )
        assert response.status_code == 201

    response = client.post(
        "/auth/register",
        json={"username": "user2", "email": "user2@example.com", "password": "s3cret-pass"},
    )

    assert response.status_code == 429
    assert "Retry-After" in response.headers


def _fail_next_commit_with(monkeypatch, exc):
    def raising_commit(self):
        raise exc

    monkeypatch.setattr(Session, "commit", raising_commit)


@pytest.mark.parametrize(
    "constraint",
    ["ix_users_username", "ix_users_email", "ix_users_username_lower", "ix_users_email_lower"],
)
def test_register_maps_postgres_duplicate_user_constraints_to_409(client, monkeypatch, constraint):
    _fail_next_commit_with(monkeypatch, fake_postgres_integrity_error("23505", constraint))

    response = client.post(
        "/auth/register",
        json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
    )

    assert response.status_code == 409
    assert response.json()["detail"] == "username or email already registered"


@pytest.mark.parametrize(
    ("sqlstate", "constraint"),
    [
        # A future unique constraint whose name happens to contain "email" must
        # not be misreported as a duplicate account.
        ("23505", "ix_users_email_verification_token"),
        # Nor must a non-unique violation on one of the known constraints' columns.
        ("23514", "ck_users_username_format"),
    ],
)
def test_register_reraises_unrecognised_postgres_integrity_errors(
    client, monkeypatch, sqlstate, constraint
):
    exc = fake_postgres_integrity_error(sqlstate, constraint)
    _fail_next_commit_with(monkeypatch, exc)

    with pytest.raises(IntegrityError) as excinfo:
        client.post(
            "/auth/register",
            json={"username": "alice", "email": "alice@example.com", "password": "s3cret-pass"},
        )

    assert excinfo.value is exc
