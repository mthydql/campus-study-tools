"""Offline unit tests for pure-Python SVG QR code generator and trace redaction."""

from __future__ import annotations

import pytest

from campus_tools.privacy import redact_url_auth
from campus_tools.qr import render_svg, svg_data_url


def test_inline_qr_image():
    svg = render_svg("https://example.com/demo")
    assert svg.startswith("<svg ") and svg.endswith("</svg>")
    assert "<path " in svg
    uri = svg_data_url("https://example.com/demo")
    assert uri.startswith("data:image/svg+xml;base64,")


def test_qr_size_limit():
    with pytest.raises(ValueError):
        render_svg("x" * 300)


def test_urls_hide_userinfo():
    raw = "ProxyError connecting to http://user:secretpass@localhost:8080/path"
    cleaned = redact_url_auth(raw)
    assert "secretpass" not in cleaned
    assert "http://[redacted]@localhost:8080/path" in cleaned
