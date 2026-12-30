"""Bounded, expiring HMAC-SHA256 Web sessions with optional SQLite persistence.

持久化设计：
- 签名密钥：优先读取 CAMPUS_SESSION_SECRET 环境变量（任意字符串经 SHA-256 定长为 32B），
  否则读写数据目录下的密钥文件（缺失则随机生成并以 0600 权限落盘）。
- 活跃会话表（签名 -> 过期时间）：内存为主，建立和撤销会话 时写穿到 SQLite，
  启动时加载未过期行；db_path=None 时退回纯内存模式（适合单测隔离）。
"""

from __future__ import annotations

import hashlib
import heapq
import hmac
import logging
import os
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

logger = logging.getLogger(__name__)

TICKET_LIFETIME = 7 * 86400


def resolve_signing_key(path: Path, env_value: str | None = None) -> bytes:
    """加载或生成 32 字节会话签名密钥（env 优先，其次 0600 密钥文件）。"""
    if env_value and env_value.strip():
        return hashlib.sha256(env_value.strip().encode("utf-8")).digest()
    try:
        raw = path.read_bytes()
        if len(raw) == 32:
            return raw
    except OSError:
        pass
    key = secrets.token_bytes(32)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(key)
        os.replace(tmp, path)
    except OSError:
        logger.exception("会话密钥落盘失败（密钥仅本次进程内有效）")
    return key


class TicketRegistry:
    def __init__(
        self,
        secret: bytes | None = None,
        db_path: Path | None = None,
        capacity: int = 8192,
    ):
        if secret:
            self._secret = secret if len(secret) == 32 else hashlib.sha256(secret).digest()
        else:
            self._secret = secrets.token_bytes(32)
        self._capacity = capacity
        self._lock = threading.Lock()
        self._active: dict[str, int] = {}
        self._expiry: list[tuple[int, str]] = []
        self._db_path = db_path
        if db_path is not None:
            self._restore_tickets()

    def _authenticator(self, user_id: str, nonce: str, expires: int, version: str) -> str:
        return hmac.new(self._secret, f"{user_id}:{nonce}:{expires}:{version}".encode(), sha256).hexdigest()

    @contextmanager
    def _transaction(self):
        conn = sqlite3.connect(str(self._db_path), timeout=10)
        try:
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _restore_tickets(self) -> None:
        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            with self._transaction() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS web_sessions (sig TEXT PRIMARY KEY, expires INTEGER NOT NULL)")
                now = int(time.time())
                rows = conn.execute(
                    "SELECT sig, expires FROM web_sessions WHERE expires > ?",
                    (now,),
                ).fetchall()
                conn.execute("DELETE FROM web_sessions WHERE expires <= ?", (now,))
            with self._lock:
                for sig, expires in rows:
                    self._active[sig] = int(expires)
                    heapq.heappush(self._expiry, (int(expires), sig))
        except sqlite3.Error:
            logger.exception("会话持久化表加载失败")

    def _write_ticket(self, sig: str, expires: int) -> None:
        if self._db_path is None:
            return
        try:
            with self._transaction() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO web_sessions (sig, expires) VALUES (?, ?)",
                    (sig, expires),
                )
                conn.execute("DELETE FROM web_sessions WHERE expires <= ?", (int(time.time()),))
        except sqlite3.Error:
            logger.exception("会话落盘失败")

    def _remove_ticket(self, sig: str) -> None:
        if self._db_path is None:
            return
        try:
            with self._transaction() as conn:
                conn.execute("DELETE FROM web_sessions WHERE sig = ?", (sig,))
        except sqlite3.Error:
            logger.exception("会话删除失败")

    def _trim_expired(self, now: float) -> None:
        while self._expiry and self._expiry[0][0] <= now:
            _, sig = heapq.heappop(self._expiry)
            self._active.pop(sig, None)
        if len(self._expiry) > max(64, 2 * len(self._active)):
            self._expiry = [(expires, sig) for sig, expires in self._active.items()]
            heapq.heapify(self._expiry)

    def mint(self, user: dict) -> str | None:
        now = time.time()
        expires = int(now) + TICKET_LIFETIME
        nonce = secrets.token_hex(16)
        uid = user["id"]
        sig = self._authenticator(uid, nonce, expires, str(user.get("password_hash", "")))
        with self._lock:
            self._trim_expired(now)
            if len(self._active) >= self._capacity:
                return None
            self._active[sig] = expires
            heapq.heappush(self._expiry, (expires, sig))
        self._write_ticket(sig, expires)
        return f"{uid}.{nonce}.{expires}.{sig}"

    @staticmethod
    def unpack(raw: str) -> tuple[str, str, int, str] | None:
        if not raw or len(raw) > 200:
            return None
        parts = raw.split(".")
        if len(parts) != 4:
            return None
        uid, nonce, expiry, sig = parts
        if not uid or len(nonce) != 32 or len(sig) != 64 or not expiry.isascii() or not expiry.isdecimal():
            return None
        if any(c not in "0123456789abcdef" for c in nonce + sig):
            return None
        return uid, nonce, int(expiry), sig

    def accepts(self, raw: str, user: dict) -> bool:
        parsed = self.unpack(raw)
        if not parsed or user.get("disabled"):
            return False
        uid, nonce, expires, sig = parsed
        if uid != user.get("id") or expires <= time.time():
            return False
        if not hmac.compare_digest(sig, self._authenticator(uid, nonce, expires, str(user.get("password_hash", "")))):
            return False
        with self._lock:
            return self._active.get(sig) == expires

    def withdraw(self, raw: str) -> None:
        parsed = self.unpack(raw)
        if parsed:
            with self._lock:
                self._active.pop(parsed[3], None)
                self._trim_expired(time.time())
            self._remove_ticket(parsed[3])
