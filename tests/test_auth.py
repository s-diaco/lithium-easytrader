import pytest

from lithium_easytrader.auth import (
    LoginRateLimiter,
    create_csrf_token,
    create_session_token,
    hash_password,
    normalize_username,
    verify_credentials,
    verify_csrf_token,
    verify_scrypt_hash,
    verify_session_token,
    verify_user_password,
)


def test_scrypt_password_hashing_and_verification() -> None:
    hashed = hash_password("CorrectHorseBattery99!")
    assert hashed.startswith("$scrypt$")
    assert verify_scrypt_hash("CorrectHorseBattery99!", hashed) is True
    assert verify_scrypt_hash("wrong-password", hashed) is False
    assert verify_credentials("admin", "CorrectHorseBattery99!", "admin", hashed) is True
    assert verify_credentials("other", "CorrectHorseBattery99!", "admin", hashed) is False

    with pytest.raises(ValueError):
        hash_password("short")


def test_session_and_csrf_tokens() -> None:
    secret = "super-secret-signing-key-value"
    tok = create_session_token("admin", secret, ttl_seconds=60)
    assert verify_session_token(tok, secret) == "admin"
    assert verify_session_token(tok + "tamper", secret) is None
    assert verify_session_token(tok, "wrong-secret") is None

    expired = create_session_token("admin", secret, ttl_seconds=-10)
    assert verify_session_token(expired, secret) is None

    csrf = create_csrf_token(tok, secret)
    assert verify_csrf_token(csrf, tok, secret) is True
    assert verify_csrf_token(csrf, "different-session", secret) is False


def test_login_rate_limiter() -> None:
    rl = LoginRateLimiter(max_attempts=3, window_seconds=60)
    key = "127.0.0.1:admin"
    assert rl.is_blocked(key) is False
    rl.record_failure(key)
    rl.record_failure(key)
    assert rl.is_blocked(key) is False
    rl.record_failure(key)
    assert rl.is_blocked(key) is True
    rl.reset(key)
    assert rl.is_blocked(key) is False


def test_normalize_username_and_verify_user_password() -> None:
    assert normalize_username("  Alice_01 ") == "alice_01"
    assert normalize_username("trader.ali-2") == "trader.ali-2"

    for bad in ("a", "../etc", "user..name", "bad user", "_leading", "a/b"):
        with pytest.raises(ValueError):
            normalize_username(bad)

    hashed = hash_password("SecurePass99!")
    assert verify_user_password("SecurePass99!", hashed) is True
    assert verify_user_password("wrong", hashed) is False
    assert verify_user_password("anything", None) is False
    assert verify_user_password("anything", "") is False
