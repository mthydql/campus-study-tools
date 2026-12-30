"""Strip URL credentials before writing transport errors to logs."""

from __future__ import annotations

import re


def redact_url_auth(text: str) -> str:
    return re.sub(r"(?i)(https?://)[^\s/?#]*@", r"\1[redacted]@", str(text or ""))
