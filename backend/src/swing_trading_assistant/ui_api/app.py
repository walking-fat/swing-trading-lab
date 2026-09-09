"""One authenticated origin for the read API and production React build."""

import os
import re
from collections.abc import Awaitable, Callable
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from swing_trading_assistant.ui_api.auth import Principal, authenticate
from swing_trading_assistant.ui_api.routes import router


async def private_boundary(
    request: Request,
    call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    try:
        request.state.principal = await run_in_threadpool(authenticate, request)
        if request.method not in {"GET", "HEAD"}:
            response: Response = JSONResponse({"detail": "Read-only service"}, status_code=405)
        else:
            response = await call_next(request)
    except HTTPException as error:
        response = JSONResponse({"detail": error.detail}, status_code=error.status_code)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )
    return response


def session(request: Request) -> Principal:
    principal: Principal = request.state.principal
    return principal


def create_app(static_directory: str | None = None) -> FastAPI:
    application = FastAPI(
        title="Swing Notes read API",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    application.include_router(router)
    application.middleware("http")(private_boundary)
    application.get("/api/v1/session", response_model=Principal)(session)
    if static_directory:
        root = Path(static_directory).resolve()
        application.mount("/assets", StaticFiles(directory=root / "assets"), name="assets")

        @application.get("/{page_path:path}", include_in_schema=False)
        def web_page(page_path: str) -> FileResponse:
            if not re.fullmatch(
                r"|positions|opportunities|daily(?:/\d{4}-\d{2}-\d{2})?", page_path
            ):
                raise HTTPException(status_code=404, detail="Not found")
            return FileResponse(root / "index.html")

    return application


app = create_app(os.environ.get("UI_STATIC_DIR"))
