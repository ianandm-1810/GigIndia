from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager

from dotenv import load_dotenv

load_dotenv()

import socketio
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from common import MemoryRateLimiter, clean
from payments import PaymentFailure, process_payment_maintenance
from realtime import install_socket_handlers
from routes import router
from storage import close_database, connect_database

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
logger = logging.getLogger("gigindia")
limiter = MemoryRateLimiter()


async def payment_maintenance_loop():
    while True:
        try:
            await process_payment_maintenance()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Scheduled payment maintenance failed")
        await asyncio.sleep(60)


@asynccontextmanager
async def lifespan(app: FastAPI):
    await connect_database()
    task = asyncio.create_task(payment_maintenance_loop())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        await close_database()


app = FastAPI(title="GIG INDIA API", docs_url=None, redoc_url=None, lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[os.getenv("CLIENT_URL", "http://localhost:5173")],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)


@app.middleware("http")
async def api_rate_limit(request: Request, call_next):
    path = request.url.path
    # CORS preflight requests do not perform an application action. Let the
    # CORS middleware answer them without consuming API/auth rate-limit slots.
    if path.startswith("/api") and request.method != "OPTIONS":
        forwarded = request.headers.get("x-forwarded-for", "").split(",", 1)[0].strip()
        identity = forwarded or (request.client.host if request.client else "unknown")
        if not limiter.allow("api", identity, 100, 900):
            return JSONResponse({"message": "Too many requests, please try again later"}, status_code=429)
        auth_limit = None
        if request.method == "POST" and path == "/api/auth/login":
            auth_limit = ("auth-login", 10, 900)
        elif request.method == "POST" and path == "/api/auth/register":
            auth_limit = ("auth-register", 10, 900)
        elif request.method == "POST" and path == "/api/auth/forgot-password":
            auth_limit = ("auth-forgot-password", 5, 900)
        elif request.method == "PUT" and path.startswith("/api/auth/reset-password/"):
            auth_limit = ("auth-reset-password", 10, 900)
        elif request.method == "DELETE" and path == "/api/auth/delete-account":
            auth_limit = ("auth-delete-account", 5, 900)
        if auth_limit:
            key, maximum, window_seconds = auth_limit
            if not limiter.allow(key, identity, maximum, window_seconds):
                return JSONResponse({"message": "Too many attempts, please try again later"}, status_code=429)
        if path == "/api/support" and not limiter.allow("support", identity, 5, 3600):
            return JSONResponse({"message": "Too many support requests. Please try again later."}, status_code=429)
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    return response


@app.exception_handler(StarletteHTTPException)
async def http_error_handler(_request: Request, exc: HTTPException):
    detail = exc.detail
    message = "Route not found" if exc.status_code == 404 and detail == "Not Found" else detail if isinstance(detail, str) else "Request failed"
    return JSONResponse({"message": message, "status": exc.status_code}, status_code=exc.status_code, headers=exc.headers)


@app.exception_handler(PaymentFailure)
async def payment_error_handler(_request: Request, exc: PaymentFailure):
    return JSONResponse({"message": str(exc)}, status_code=exc.status_code)


@app.exception_handler(Exception)
async def unhandled_error_handler(_request: Request, exc: Exception):
    logger.exception("Unhandled API error", exc_info=exc)
    return JSONResponse({"message": str(exc) or "Internal Server Error", "status": 500}, status_code=500)


@app.get("/")
async def root():
    return {"message": "GIG INDIA API is running 🚀"}


@app.get("/api/health")
async def health():
    return {"ok": True}


app.include_router(router, prefix="/api")

sio = socketio.AsyncServer(async_mode="asgi", cors_allowed_origins=[os.getenv("CLIENT_URL", "http://localhost:5173")], logger=False, engineio_logger=False)
install_socket_handlers(sio)
socket_app = socketio.ASGIApp(sio, other_asgi_app=app)
app.state.sio = sio
