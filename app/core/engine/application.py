"""
Application
===========
The ASGI application factory. This is where the web framework lives.
Nothing outside this file (and platform_router.py) ever imports FastAPI.

The `app` object exported from this module is the ASGI callable that
Uvicorn (or any ASGI server) runs. Its concrete type is intentionally
not exposed — to the rest of the platform it is just an opaque object.

main.py
-------
    from app.core.engine.application import app   # done. nothing else.

Middleware
----------
Modules can register middleware by binding an implementation to the
container before the Application is built, or by using the
"platform.app.configure" hook:

    async def on_configure(app) -> None:
        # app here is the internal ASGI app -- use with care
        pass

    self.on("platform.app.configure", on_configure)

CORS
----
Configured via config.yaml:
    platform:
      cors:
        allow_origins: ["*"]
        allow_methods: ["*"]
        allow_headers: ["*"]
        allow_credentials: false
"""
from __future__ import annotations

import logging
import sys

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(name)s -- %(message)s",
    stream=sys.stdout,
)

from app.core.engine.app_engine import AppEngine
import app.core.engine.app_engine as _engine_mod
import app.core.app_engine as _shim


def _create_asgi_app():
    """
    Build and return the ASGI application.
    Framework details are fully contained here.
    """
    # Late import — framework entirely inside this function
    from fastapi import FastAPI, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse
    from contextlib import asynccontextmanager
    from typing import AsyncGenerator

    from app.core.routing.responses import PlatformHTTPException
    from app.core.engine.platform_router import _build_platform_router

    _engine: AppEngine | None = None

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncGenerator[None, None]:
        nonlocal _engine

        _engine = await AppEngine.create()

        # Publish to module-level global so BaseService / inject() can find it
        _engine_mod._engine_instance = _engine
        _shim._engine_instance        = _engine

        # Mount all module routers (discovered by AppEngine)
        for fa_router in _engine.collect_routers():
            _app.include_router(fa_router)

        # Mount built-in platform routes
        _app.include_router(_build_platform_router(_engine))

        # Let modules hook into app configuration
        await _engine.hooks.emit("platform.app.configure", _app)

        yield

        await _engine.shutdown()

    # Build the ASGI app — no type annotation on purpose
    _asgi = FastAPI(
        title="Platform",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=_lifespan,
    )

    # Exception handler for platform HTTP errors
    @_asgi.exception_handler(PlatformHTTPException)
    async def _exc_handler(request: Request, exc: PlatformHTTPException):
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    # Normalise FastAPI/Pydantic 422 validation errors into platform shape
    from fastapi.exceptions import RequestValidationError
    @_asgi.exception_handler(RequestValidationError)
    async def _validation_exc_handler(request: Request, exc: RequestValidationError):
        errors = []
        for err in exc.errors():
            field = ".".join(str(l) for l in err.get("loc", [])[1:])  # strip "body"
            errors.append({"field": field or "request", "message": err.get("msg", "invalid")})
        return JSONResponse(status_code=422, content={
            "error": True, "status": 422, "code": "validation_error",
            "message": "Request validation failed", "errors": errors,
        })

    # Normalise unhandled 500s into platform shape
    from fastapi.exceptions import HTTPException as FastAPIHTTPException
    @_asgi.exception_handler(FastAPIHTTPException)
    async def _http_exc_handler(request: Request, exc: FastAPIHTTPException):
        from app.core.routing.responses import _STATUS_CODES
        code = _STATUS_CODES.get(exc.status_code, "error")
        return JSONResponse(status_code=exc.status_code, content={
            "error": True, "status": exc.status_code,
            "code": code, "message": exc.detail or "",
        })

    @_asgi.exception_handler(Exception)
    async def _unhandled_exc_handler(request: Request, exc: Exception):
        import logging
        logging.getLogger("platform").exception("Unhandled exception: %s", exc)
        msg = str(exc) if (_engine and _engine.cfg.get("platform.debug", False)) else "An internal error occurred"
        return JSONResponse(status_code=500, content={
            "error": True, "status": 500, "code": "server_error", "message": msg,
        })

    # ── Platform middleware pipeline ──────────────────────────────────────
    # Runs module-registered request/response middleware on every request.
    # Pipeline is populated during module boot() -- safely empty at startup.
    @_asgi.middleware("http")
    async def _pipeline_middleware(request, call_next):
        from app.core.routing.middleware import RequestContext, ResponseContext, RequestAborted
        from fastapi.responses import JSONResponse

        if _engine is None:
            return await call_next(request)

        # Build RequestContext from the Starlette request
        req = RequestContext(
            method  = request.method,
            path    = request.url.path,
            headers = dict(request.headers),
            query   = dict(request.query_params),
        )

        # Run request middleware chain
        try:
            req = await _engine.pipeline.run_request(req)
        except RequestAborted as exc:
            return JSONResponse(
                status_code=exc.status,
                content={"error": True, "status": exc.status,
                         "message": exc.message, "code": exc.code},
            )

        # Pass any state set by middleware to the request scope
        # so route handlers can read it via request.state
        for k, v in req.state.items():
            setattr(request.state, k, v)

        # Call the actual route handler
        response = await call_next(request)

        # Build ResponseContext for response middleware
        res = ResponseContext(status_code=response.status_code)

        # Run response middleware chain
        res = await _engine.pipeline.run_response(req, res)

        # Apply any headers set by response middleware
        for k, v in res.headers.items():
            response.headers[k] = v

        # If response middleware changed the status code, apply it
        if res.status_code != response.status_code:
            response.status_code = res.status_code

        return response

    # Simpler approach: just apply CORS statically from environment
    # CORS config from env vars overrides the hardcoded default
    import os
    origins = os.environ.get("PLATFORM__CORS__ALLOW_ORIGINS", "*").split(",")
    _asgi.add_middleware(
        CORSMiddleware,
        allow_origins     = origins,
        allow_methods     = ["*"],
        allow_headers     = ["*"],
        allow_credentials = False,
    )

    return _asgi


# The ASGI callable -- Uvicorn points here.
# Type is intentionally `object` at the module boundary.
app: object = _create_asgi_app()
