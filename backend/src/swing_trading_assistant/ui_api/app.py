"""Separate local UI read service; existing operational routes are not mounted.

This iteration is intentionally disabled unless UI_LOCAL_DEVELOPMENT=true.
Bind to loopback only. Do not publish behind a tunnel before JWT verification
and its deployment tests are implemented.
"""

import os
from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from swing_trading_assistant.ui_api.routes import router

app = FastAPI(title="Swing Notes read API", version="0.1.0", docs_url=None, redoc_url=None,
              openapi_url=None)
app.include_router(router)


@app.middleware("http")
async def local_boundary(
    request: Request, call_next: Callable[[Request], Awaitable[Response]],
) -> Response:
    if os.environ.get("UI_LOCAL_DEVELOPMENT", "false") != "true":
        response: Response = JSONResponse({"detail": "UI service is not enabled"}, status_code=503)
    else:
        response = await call_next(request)
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response
