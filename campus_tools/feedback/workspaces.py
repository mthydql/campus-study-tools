"""Per-web-session in-memory state machine; no survey state or credentials are persisted."""

from __future__ import annotations

import hashlib
import threading
import time
from collections import Counter
from copy import deepcopy
from uuid import uuid4

from .gateway import UNCONFIRMED, FeedbackGateway
from .surveys import (
    AGREEMENT_SCALE,
    STUDY_HOURS,
    SUGGESTIONS,
    FeedbackError,
    answers_match,
    batch_permitted,
    standard_fields,
    writes_permitted,
)

ACTIVE = {"login", "reading", "running", "stopping"}
EXPIRED = "评教会话已结束，请重新验证账号。"
COMPLETED_NOTE = "已在官网「已完成」中确认，如不放心可登录官网查看。"
TTL = 600


class ReviewWorkspace:
    def __init__(self, owner, key, valid, provider):
        self.owner = owner
        self.key = key
        self.valid = valid
        self.provider = provider
        self.account = ""
        self.auto = False
        self.lock = threading.RLock()
        self.phase = "login"
        self.tasks: list[dict] = []
        self.items: list[dict] = []
        self.preview_id = ""
        self.current = ""
        self.message = ""
        self.dead = False
        self.expiry = time.monotonic() + TTL
        self.total = self.done = 0

    def close(self):
        with self.lock:
            if self.dead:
                return
            self.dead = True
            self.account = self.current = ""
            self.items.clear()
            self.tasks.clear()
            self.preview_id = ""
            self.provider.close()

    def is_stale(self):
        with self.lock:
            return self.dead or (self.phase not in ACTIVE and self.expiry <= time.monotonic()) or not self.valid()

    def _require_open(self):
        if self.is_stale():
            raise FeedbackError(EXPIRED, 410)

    def describe(self):
        with self.lock:
            self._require_open()
            self.expiry = time.monotonic() + TTL
            result = {
                "authenticated": bool(self.account),
                "account": self.account,
                "phase": self.phase,
                "preview_id": self.preview_id,
                "tasks": deepcopy(self.tasks),
                "items": deepcopy(self.items),
                "message": self.message,
                "current": self.current,
                "total": self.total,
                "done": self.done,
                "can_submit": writes_permitted() and not self.message,
                "expires_in": TTL,
                "auto": self.auto,
                "auto_available": batch_permitted(),
                "counts": dict(Counter(i["state"] for i in self.items)),
            }
            if self.phase == "ready":
                result.update(ratings=AGREEMENT_SCALE, hours=STUDY_HOURS)
            else:
                for row in result["items"]:
                    row.pop("answers", None)
            return result

    def prepare_review(self):
        with self.lock:
            self._require_open()
            if self.phase in ACTIVE:
                raise FeedbackError("正在处理其他操作，请稍后再试。")
            self.tasks, self.items = [], []
            self.preview_id = ""
            self._start_job("reading", self._collect_forms)

    def _start_job(self, phase, fn):
        self.done = self.total = 0
        self.message = self.current = ""
        self.phase = phase
        threading.Thread(target=self._run_job, args=(fn,), name="evaluation-job", daemon=True).start()

    def _run_job(self, fn):
        # Publish a terminal phase only after all of the job's writes. A new job
        # can start immediately once another request observes that phase.
        error = ""
        try:
            fn()
        except FeedbackError as exc:
            if exc.status == 410:
                self.close()
                return
            error = str(exc)
        except Exception:  # noqa: BLE001
            # This path must never serialize/log a provider exception or posted answers.
            error = "评教任务中断，请到官网确认进度。"
        with self.lock:
            if self.dead:
                return
            if error:
                self.message = error
                self.phase = "error"
            elif self.phase == "stopping":
                self.phase = "stopped"
            elif self.phase == "reading":
                self.preview_id = uuid4().hex
                if any(i.get("kind") == "custom" for i in self.items):
                    self.auto = False
                self.phase = "ready"
            else:
                self.phase = "finished"
            if self.phase in ("stopped", "error"):
                for row in self.items:
                    if row["state"] in ("sending", "checking"):
                        row.update(state="unknown", note=UNCONFIRMED)
                        self.message = UNCONFIRMED
                    elif row["state"] in ("pending", "ready"):
                        row.pop("answers", None)
                        row.update(state="stopped")
            self.current = ""
            self.expiry = time.monotonic() + TTL
        if self.phase == "ready" and self.auto:
            self._begin_batch()

    def _begin_batch(self):
        # Same gates, state transitions and single-use preview as confirm(). The
        # login request itself is the confirmation, so no second click is needed.
        with self.lock:
            if self.dead or self.phase != "ready" or not self.auto or self.message:
                return
            selected = {i["id"]: list(i["answers"]) for i in self.items if i["state"] == "ready"}
            if not selected:
                return
            for item in self.items:
                item.pop("answers", None)
                if item["state"] == "ready":
                    item["state"] = "pending"
            self.preview_id = ""  # single use, consumed before the thread is visible
            self._start_job("running", lambda: self._process_selection(selected))
            self.total = len(selected)

    def _check_progress(self, current=""):
        with self.lock:
            self._require_open()
            self.current = current
            return self.phase != "stopping"

    def _collect_forms(self):
        if not self._check_progress("查询期末任务"):
            return
        tasks = self.provider.dispatch("tasks")
        with self.lock:
            self._require_open()
            self.tasks = tasks
            self.total = sum(t["total"] - t["done"] for t in tasks)
        for task in tasks:
            if not self._check_progress(task["title"]):
                return
            start = self.done
            courses = self.provider.dispatch("courses", task["id"])
            for course in courses:
                if not self._check_progress(course["name"]):
                    return
                try:
                    rows = self.provider.dispatch("inspect", course["id"])
                except FeedbackError as exc:
                    if exc.status == 410:
                        raise
                    rows = [{"id": uuid4().hex, "course": course["name"], "teacher": "待核对", "note": str(exc)}]
                for row in rows:
                    before = row.pop("before", None)
                    kind = row.get("kind", "theory")
                    row.update(state="blocked", task=task["title"])
                    if before is not None:
                        fields = row.get("fields") or standard_fields(kind, row.get("questions"))
                        if not fields or len(fields) != len(before):
                            row["note"] = "题目与答案数量不一致，请在官网核对。"
                        elif kind == "custom":
                            row.update(
                                state="blocked",
                                fields=fields,
                                answers=before,
                                has_draft=any(before),
                                note="问卷未匹配本地模板，仅可预览。",
                            )
                        else:
                            answers = [value or SUGGESTIONS[f["type"]] for value, f in zip(before, fields, strict=True)]
                            if answers_match(answers, kind, fields):
                                row.update(
                                    state="ready", kind=kind, fields=fields, answers=answers, has_draft=any(before)
                                )
                            else:
                                row["note"] = "已有答案需要本人核对。"
                    with self.lock:
                        self._require_open()
                        self.items.append(row)
                        self.done += 1
            if self.done - start != task["total"] - task["done"]:
                with self.lock:
                    self.message = "官网剩余数量与明细不一致，仅能预览，请刷新或在官网核对。"

    def confirm(self, body):
        with self.lock:
            self._require_open()
            if not writes_permitted():
                raise FeedbackError("当前仅开放预览，实际提交尚未启用。", 403)
            if self.phase != "ready" or body.get("preview_id") != self.preview_id or not self.preview_id:
                raise FeedbackError("预览已变更或已经使用，请重新查询。")
            if self.message:
                raise FeedbackError(self.message)
            if body.get("confirmed") is not True:
                raise FeedbackError("请核对课程、教师和答案后再确认提交。", 400)
            allowed = {i["id"]: i["fields"] for i in self.items if i["state"] == "ready"}
            requested = body.get("items")
            selected: dict[str, list[str]] = {}
            if not isinstance(requested, list) or not requested:
                raise FeedbackError("请选择需要评价的教师。", 400)
            for row in requested:
                key = row.get("id") if isinstance(row, dict) else None
                if (
                    not isinstance(key, str)
                    or key not in allowed
                    or key in selected
                    or not answers_match(row.get("answers"), fields=allowed[key])
                ):
                    raise FeedbackError("评价对象或答案不正确，请重新核对。", 400)
                selected[key] = row["answers"]
            for item in self.items:
                item.pop("answers", None)
                if item["state"] == "ready":
                    item["state"] = "pending" if item["id"] in selected else "skipped"
            self.preview_id = ""  # single use, consumed before the thread is visible
            self._start_job("running", lambda: self._process_selection(selected))
            self.total = len(selected)

    def _process_selection(self, selected):
        for row in list(self.items):
            if row["id"] not in selected:
                continue
            with self.lock:
                if not self._check_progress(f"{row['course']} · {row['teacher']}"):
                    return
                row["state"] = "sending"
            try:
                success = self.provider.dispatch("submit", row["id"], selected[row["id"]])
                if success == "completed":
                    # Verified directly on the official 「已完成」 course list.
                    state, note = ("success", COMPLETED_NOTE)
                elif success is True:
                    # The success notification alone isn't proof of a progress change.
                    state, note = ("checking", "")
                else:
                    state, note = ("unknown", UNCONFIRMED)
            except FeedbackError as exc:
                if exc.status == 410:
                    raise
                state, note = ("unknown", UNCONFIRMED) if exc.status >= 500 else ("failed", str(exc))
            with self.lock:
                row.update(state=state, note=note)
                self.done += 1
                if state == "unknown":
                    # The site may have committed the whole course, not just this teacher.
                    self.message = UNCONFIRMED
                    self.phase = "stopping"
                    return
        if not self._check_progress("核对官网进度"):
            return
        try:
            actual = self.provider.dispatch("tasks")
        except FeedbackError as exc:
            if exc.status == 410:
                raise
            with self.lock:
                if any(item["state"] == "checking" for item in self.items):
                    raise
                self.message = COMPLETED_NOTE
            return
        with self.lock:
            self._require_open()
            receipts = Counter(item["task"] for item in self.items if item["state"] == "checking")
            confirmed = Counter(item["task"] for item in self.items if item["state"] == "success")
            expected = {
                t["title"]: (t["done"] + receipts[t["title"]] + confirmed[t["title"]], t["total"]) for t in self.tasks
            }
            # Completed tasks disappear from the in-progress list.
            expected = {title: progress for title, progress in expected.items() if progress[0] != progress[1]}
            observed = {t["title"]: (t["done"], t["total"]) for t in actual if t["done"] != t["total"]}
            if expected != observed:
                if receipts:
                    self.message = "官网剩余数量与本次结果不一致，请在官网核对，勿重复提交。"
                else:
                    self.message = COMPLETED_NOTE
            for item in self.items:
                if item["state"] != "checking":
                    continue
                if expected.get(item["task"]) == observed.get(item["task"]):
                    item["state"] = "success"
                else:
                    item.update(state="unknown", note=UNCONFIRMED)
            self.tasks = actual

    def cancel(self):
        with self.lock:
            if self.phase in ("reading", "running"):
                self.phase = "stopping"


class WorkspacePool:
    def __init__(self, factory=FeedbackGateway, capacity=2):
        self.factory = factory
        self.capacity = capacity
        self.lock = threading.RLock()
        self.entries: dict[str, ReviewWorkspace] = {}
        self.attempts: dict[str, list[float]] = {}
        self.timer: threading.Timer | None = None

    def _evict_stale(self):
        with self.lock:
            self.timer = None
            for key, entry in list(self.entries.items()):
                if entry.is_stale():
                    self.release(key)
            if self.entries:
                self._arm_cleanup()

    def _arm_cleanup(self):
        if not self.timer:
            self.timer = threading.Timer(30, self._evict_stale)
            self.timer.daemon = True
            self.timer.start()

    def lookup(self, key):
        with self.lock:
            entry = self.entries.get(key)
            if entry and entry.is_stale():
                self.release(key)
                return None
            return entry

    def connect(self, owner, key, valid, account, password, auto=False):
        with self.lock:
            if not valid():
                raise FeedbackError(EXPIRED, 410)
            now = time.monotonic()
            self.attempts = {
                k: [t for t in times if t > now - 300] for k, times in self.attempts.items() if times[-1] > now - 300
            }
            keys = ("user:" + owner, hashlib.sha256(account.encode()).hexdigest())
            if any(len(self.attempts.get(k, [])) >= 3 for k in keys):
                raise FeedbackError("验证次数过多，请 5 分钟后再试。", 429)
            # At most one active operation for a website user, including from another tab/device.
            for other in list(self.entries.values()):
                if self.lookup(other.key) and other.owner == owner:
                    with other.lock:
                        if other.phase in ACTIVE:
                            raise FeedbackError("已有评教操作进行中，请稍后再试。")
                        self.release(other.key)
            if len(self.entries) >= self.capacity:
                raise FeedbackError("评教服务繁忙，请稍后再试。", 429)
            for k in keys:
                self.attempts.setdefault(k, []).append(now)
            entry = ReviewWorkspace(owner, key, valid, self.factory())
            self.entries[key] = entry
            self._arm_cleanup()
        try:
            if entry.provider.dispatch("login", account, password) is not True:
                raise FeedbackError("评教账号未通过验证。", 403)
            with entry.lock:
                entry._require_open()
                entry.account = account[:3] + "****" + account[-3:]
                entry.expiry = time.monotonic() + TTL
                entry.phase = "idle"
                entry.auto = bool(auto and batch_permitted())
                if entry.auto:
                    entry.prepare_review()  # auto mode starts the same scan/submit chain immediately
                return entry.describe()
        except Exception:
            with self.lock:
                if self.entries.get(key) is entry:
                    self.release(key)
            raise

    def release(self, key):
        with self.lock:
            entry = self.entries.pop(key, None)
            if entry:
                entry.close()

    def release_owner(self, uid):
        with self.lock:
            for key, entry in list(self.entries.items()):
                if entry.owner == uid:
                    self.release(key)

    def close(self):
        with self.lock:
            if self.timer:
                self.timer.cancel()
                self.timer = None
            for key in list(self.entries):
                self.release(key)


workspaces = WorkspacePool(factory=FeedbackGateway, capacity=20)
