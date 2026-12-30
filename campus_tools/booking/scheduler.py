"""Minimal in-memory scheduler for single-pass seat-booking runs.

Credentials stay in memory only while a task is pending and are cleared
immediately after execution or cancellation.
"""

from __future__ import annotations

import re
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from .client import BookingError, SeatApiClient
from .pipeline import BookingRequest, CaptchaSolver, run_booking_pipeline

DEFAULT_START_TIME = "06:30:08"
BEIJING_TZ = timezone(timedelta(hours=8))
_TIME_RE = re.compile(r"^(\d{2}):(\d{2}):(\d{2})$")
MAX_ACTIVE_TASKS = 64
MAX_HISTORY_PER_WORKSPACE = 20
_ACTIVE_STATUSES = frozenset({"scheduled", "running"})


def parse_start_time(raw: str) -> tuple[int, int, int]:
    """Validate and parse an ``HH:MM:SS`` wall-clock time string."""
    text = str(raw or "").strip()
    match = _TIME_RE.fullmatch(text)
    if not match:
        raise BookingError("触发时间格式无效，请填写 HH:MM:SS", 400)
    hour, minute, second = (int(part) for part in match.groups())
    if hour > 23 or minute > 59 or second > 59:
        raise BookingError("触发时间超出有效范围（00:00:00–23:59:59）", 400)
    return hour, minute, second


def next_trigger_at(time_str: str = DEFAULT_START_TIME, *, now: datetime | None = None) -> datetime:
    """Return the next UTC+8 instant matching ``HH:MM:SS`` strictly after ``now``."""
    hour, minute, second = parse_start_time(time_str)
    ref = datetime.now(BEIJING_TZ) if now is None else now.astimezone(BEIJING_TZ)
    candidate = ref.replace(hour=hour, minute=minute, second=second, microsecond=0)
    if candidate <= ref:
        candidate += timedelta(days=1)
    return candidate


def _now_iso() -> str:
    return datetime.now(BEIJING_TZ).isoformat(timespec="seconds")


@dataclass
class _ScheduledTask:
    task_id: str
    owner: str
    workspace_key: str
    account: str
    date: str
    seat_id: int
    start_value: str
    end_value: str
    display_size: tuple[int, int] | None
    start_time: str
    trigger_at: datetime
    created_at: str
    _password: str = field(repr=False)
    campus: str = ""
    room_name: str = ""
    seat_no: str = ""
    status: str = "scheduled"
    step: str = "waiting"
    message: str = "已加入定时队列"
    started_at: str = ""
    finished_at: str = ""
    cancel_event: threading.Event = field(default_factory=threading.Event, repr=False)

    def clear_secret(self) -> None:
        self._password = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "task_id": self.task_id,
            "account": self.account,
            "date": self.date,
            "seat_id": self.seat_id,
            "campus": self.campus,
            "room_name": self.room_name,
            "seat_no": self.seat_no,
            "start_value": self.start_value,
            "end_value": self.end_value,
            "start_time": self.start_time,
            "trigger_at": self.trigger_at.isoformat(timespec="seconds"),
            "status": self.status,
            "step": self.step,
            "message": self.message,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class BookingScheduler:
    """In-memory per-workspace task scheduler calling ``run_booking_pipeline`` once."""

    def __init__(
        self,
        *,
        client_factory: Callable[[], SeatApiClient] = SeatApiClient,
        solver_factory: Callable[[], CaptchaSolver] | None = None,
    ) -> None:
        self._client_factory = client_factory
        self._solver_factory = solver_factory
        self._lock = threading.Lock()
        self._tasks: dict[str, _ScheduledTask] = {}

    def set_solver_factory(self, solver_factory: Callable[[], CaptchaSolver]) -> None:
        self._solver_factory = solver_factory

    def _prune_locked(self, workspace_key: str) -> None:
        finished = [
            task
            for task in self._tasks.values()
            if task.workspace_key == workspace_key and task.status not in _ACTIVE_STATUSES
        ]
        if len(finished) <= MAX_HISTORY_PER_WORKSPACE:
            return
        finished.sort(key=lambda item: item.created_at)
        for old in finished[: len(finished) - MAX_HISTORY_PER_WORKSPACE]:
            old.clear_secret()
            self._tasks.pop(old.task_id, None)

    def schedule(
        self,
        owner: str,
        workspace_key: str,
        request: BookingRequest,
        *,
        start_time: str = DEFAULT_START_TIME,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        if not request.account or not request.password:
            raise BookingError("定时预约需要填写学号与密码", 400)
        normalized_time = str(start_time or DEFAULT_START_TIME).strip() or DEFAULT_START_TIME
        if normalized_time != DEFAULT_START_TIME:
            raise BookingError("定时触发时间由服务端统一设定，不可修改", 400)
        trigger_at = next_trigger_at(DEFAULT_START_TIME, now=now)
        task = _ScheduledTask(
            task_id=uuid.uuid4().hex[:12],
            owner=owner,
            workspace_key=workspace_key,
            account=request.account,
            date=request.date,
            seat_id=int(request.seat_id or 0),
            start_value=request.start_value,
            end_value=request.end_value,
            display_size=request.display_size,
            start_time=DEFAULT_START_TIME,
            trigger_at=trigger_at,
            created_at=_now_iso(),
            _password=request.password,
            campus=request.campus,
            room_name=request.room_name,
            seat_no=request.seat_no,
        )
        with self._lock:
            active_count = sum(1 for item in self._tasks.values() if item.status in _ACTIVE_STATUSES)
            if active_count >= MAX_ACTIVE_TASKS:
                task.clear_secret()
                raise BookingError("当前定时任务队列已满，请先取消部分任务", 429)
            self._tasks[task.task_id] = task
            self._prune_locked(workspace_key)
            snapshot = task.to_dict()

        worker = threading.Thread(target=self._run_task, args=(task,), daemon=True, name=f"seat-task-{task.task_id}")
        worker.start()
        return snapshot

    def _run_task(self, task: _ScheduledTask) -> None:
        while not task.cancel_event.is_set():
            remaining = (task.trigger_at - datetime.now(BEIJING_TZ)).total_seconds()
            if remaining <= 0:
                break
            task.cancel_event.wait(timeout=remaining)

        with self._lock:
            if task.cancel_event.is_set() or task.status != "scheduled":
                task.clear_secret()
                return
            password = task._password
            task.clear_secret()
            task.status = "running"
            task.step = "starting"
            task.message = "正在执行自动登录与预约链路"
            task.started_at = _now_iso()

        client: SeatApiClient | None = None
        req = BookingRequest(
            account=task.account,
            password=password,
            date=task.date,
            seat_id=task.seat_id,
            start_value=task.start_value,
            end_value=task.end_value,
            display_size=task.display_size,
            campus=task.campus,
            room_name=task.room_name,
            seat_no=task.seat_no,
        )
        try:
            solver = self._solver_factory() if self._solver_factory is not None else None
            client = self._client_factory()
            result = run_booking_pipeline(client, req, solver=solver)
            with self._lock:
                task.step = result.step
                task.message = result.message
                if result.ok:
                    task.status = "succeeded"
                elif result.uncertain:
                    task.status = "uncertain"
                else:
                    task.status = "failed"
                task.finished_at = _now_iso()
        except BookingError as exc:
            with self._lock:
                task.status = "failed"
                task.step = "error"
                task.message = str(exc)
                task.finished_at = _now_iso()
        except Exception:  # noqa: BLE001
            with self._lock:
                task.status = "failed"
                task.step = "error"
                task.message = "执行过程中发生异常，请检查模型依赖与上游配置"
                task.finished_at = _now_iso()
        finally:
            password = ""
            task.clear_secret()
            if client is not None:
                client.close()

    def list_for(self, owner: str, workspace_key: str) -> list[dict[str, Any]]:
        with self._lock:
            items = [
                task.to_dict()
                for task in self._tasks.values()
                if task.owner == owner and task.workspace_key == workspace_key
            ]
        items.sort(key=lambda item: item["created_at"], reverse=True)
        return items

    def cancel(self, owner: str, workspace_key: str, task_id: str) -> dict[str, Any]:
        with self._lock:
            task = self._tasks.get(task_id)
            if task is None or task.owner != owner or task.workspace_key != workspace_key:
                raise BookingError("未找到对应的定时任务", 404)
            if task.status != "scheduled":
                raise BookingError("仅可取消尚未开始的定时任务", 409)
            task.status = "cancelled"
            task.step = "cancelled"
            task.message = "已取消"
            task.finished_at = _now_iso()
            task.clear_secret()
            task.cancel_event.set()
            return task.to_dict()

    def disconnect(self, workspace_key: str) -> None:
        with self._lock:
            for task_id, task in list(self._tasks.items()):
                if task.workspace_key != workspace_key:
                    continue
                if task.status == "scheduled":
                    task.status = "cancelled"
                    task.step = "cancelled"
                    task.message = "会话已清除，任务已取消"
                    task.finished_at = _now_iso()
                    task.cancel_event.set()
                task.clear_secret()
                del self._tasks[task_id]

    def close(self) -> None:
        with self._lock:
            for task in self._tasks.values():
                if task.status == "scheduled":
                    task.status = "cancelled"
                    task.step = "cancelled"
                    task.message = "服务关闭，任务已取消"
                    task.finished_at = _now_iso()
                    task.cancel_event.set()
                task.clear_secret()
            self._tasks.clear()
