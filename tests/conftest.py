"""Offline fixtures for all tests."""

import pytest
import requests


@pytest.fixture(autouse=True)
def prevent_upstream_requests(monkeypatch):
    def block_connection(*args, **kwargs):
        pytest.fail("Unexpected call to a remote service")

    monkeypatch.setattr(requests.Session, "request", block_connection)
