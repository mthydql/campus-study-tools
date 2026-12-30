"""Offline unit tests for HMAC session store and secret persistence."""

from __future__ import annotations

from campus_tools.access import TicketRegistry, resolve_signing_key


def test_ticket_lifecycle_across_restarts(tmp_path):
    db = tmp_path / "sessions.db"
    secret = resolve_signing_key(tmp_path / "secret.key")
    assert len(secret) == 32
    assert resolve_signing_key(tmp_path / "secret.key") == secret

    user = {"id": "local", "disabled": False, "password_hash": "hash_v1"}
    store = TicketRegistry(secret=secret, db_path=db)
    token = store.mint(user)
    assert token and store.accepts(token, user) is True
    assert store.accepts(token, {**user, "disabled": True}) is False
    assert store.accepts(token, {**user, "password_hash": "hash_v2"}) is False

    # Survives restart when loaded from the same SQLite DB & secret.
    reloaded = TicketRegistry(secret=secret, db_path=db)
    assert reloaded.accepts(token, user) is True

    reloaded.withdraw(token)
    assert reloaded.accepts(token, user) is False
    reloaded2 = TicketRegistry(secret=secret, db_path=db)
    assert reloaded2.accepts(token, user) is False
