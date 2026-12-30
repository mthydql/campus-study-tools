"""Authenticated public boundary for course evaluation routes."""

import re
from importlib.util import find_spec
from typing import Annotated

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute

from .gateway import transport_available
from .surveys import FeedbackError, batch_permitted, writes_permitted
from .workspaces import EXPIRED, ReviewWorkspace, workspaces


class FeedbackRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def serve(request):
            try:
                response = await handler(request)
            except RequestValidationError:
                response = JSONResponse({"detail": "请检查输入格式。"}, 400)
            except HTTPException as exc:
                response = JSONResponse({"detail": exc.detail}, exc.status_code, headers=exc.headers)
            except FeedbackError as exc:
                response = JSONResponse({"detail": str(exc)}, exc.status)
            except Exception:  # noqa: BLE001
                # Never expose a browser traceback, credential or validation body to the client/log.
                response = JSONResponse({"detail": "评教服务暂不可用，请稍后再试。"}, 503)
            response.headers["Cache-Control"] = "private, no-store"
            return response

        return serve


def dependencies_ready():
    return find_spec("requests") is not None and transport_available()


def register_routes(app, identity, is_https):
    routes = APIRouter(prefix="/api/evaluations", route_class=FeedbackRoute)

    def require_viewer(request: Request):
        actor = identity(request)
        if request.query_params:
            raise HTTPException(403, "评教仅支持本人操作。")
        secure = is_https(request)
        if not secure and request.url.hostname not in ("127.0.0.1", "localhost", "::1"):
            raise FeedbackError("请通过 HTTPS 访问评教功能。", 403)
        origin = request.headers.get("origin")
        expected = ("https://" if secure else "http://") + request.headers.get("host", "")
        if origin and origin.lower() != expected.lower():
            raise FeedbackError("请从本站页面访问评教功能。", 403)
        return actor

    def active_workspace(actor: Annotated[tuple, Depends(require_viewer)]):
        uid, key, _ = actor
        session = workspaces.lookup(key)
        if not session or session.owner != uid:
            raise FeedbackError(EXPIRED, 410)
        return session

    @routes.get("/session")
    def workspace_status(actor: Annotated[tuple, Depends(require_viewer)]):
        uid, key, _ = actor
        session = workspaces.lookup(key)
        if not session or session.owner != uid:
            return {
                "authenticated": False,
                "available": dependencies_ready(),
                "can_submit": writes_permitted(),
                "auto_available": batch_permitted(),
            }
        return session.describe()

    @routes.post("/login")
    def connect_provider(actor: Annotated[tuple, Depends(require_viewer)], body: object = Body(None)):
        if not isinstance(body, dict) or not all(isinstance(body.get(k), str) for k in ("account", "password")):
            raise FeedbackError("请填写学号和评教密码。", 400)
        account, password = body["account"].strip(), body["password"]
        if (
            not re.fullmatch(r"[0-9]{7,20}", account)
            or not password
            or len(password) > 256
            or re.search(r"[\x00\r\n\ud800-\udfff]", password)
        ):
            raise FeedbackError("请检查学号和评教密码。", 400)
        if not dependencies_ready():
            raise FeedbackError("评教依赖尚未安装，请联系管理员。", 503)
        auto = body.get("auto") is True
        if auto and not batch_permitted():
            raise FeedbackError("自动评教未开放，请联系管理员。", 403)
        return workspaces.connect(*actor, account, password, auto)

    @routes.delete("/session")
    def disconnect_provider(actor: Annotated[tuple, Depends(require_viewer)]):
        workspaces.release(actor[1])
        return {
            "authenticated": False,
            "available": dependencies_ready(),
            "can_submit": writes_permitted(),
            "auto_available": batch_permitted(),
        }

    @routes.get("/tasks")
    def review_list(session: Annotated[ReviewWorkspace, Depends(active_workspace)]):
        result = session.describe()
        for item in result["items"]:
            item.pop("answers", None)
        return {key: result[key] for key in ("tasks", "items", "phase")}

    @routes.post("/preview")
    def prepare_preview(session: Annotated[ReviewWorkspace, Depends(active_workspace)]):
        session.prepare_review()
        return session.describe()

    @routes.post("/start")
    def confirm_selection(session: Annotated[ReviewWorkspace, Depends(active_workspace)], body: object = Body(None)):
        if not isinstance(body, dict):
            raise FeedbackError("请先核对预览。", 400)
        session.confirm(body)
        return session.describe()

    @routes.get("/status")
    def review_progress(session: Annotated[ReviewWorkspace, Depends(active_workspace)]):
        return session.describe()

    @routes.post("/stop")
    def cancel_review(session: Annotated[ReviewWorkspace, Depends(active_workspace)]):
        session.cancel()
        return session.describe()

    app.include_router(routes)
