import os
import time
import traceback
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse, PlainTextResponse
from payments.api.router import router
from payments.config.database import POOL_SIZE
from payments.db.pool import DemoPool
from payments.db.repository import PaymentRepository
from payments.observability import DemoRun


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with httpx.AsyncClient(
        base_url=os.getenv("LOKI_URL", "http://loki:3100"),
        timeout=1.0,
    ) as client:
        app.state.loki = client
        yield


app = FastAPI(title="Payment Service Demo", lifespan=lifespan)
app.include_router(router)
app.state.run = None


@app.get("/health")
async def health():
    return {"status": "ok"}


@app.post("/demo/start/{run_id}")
async def start_demo(run_id: UUID):
    app.state.pool = DemoPool(POOL_SIZE)
    app.state.service = PaymentRepository(app.state.pool)
    app.state.run = DemoRun(str(run_id), time.monotonic() + 10)
    return {"run_id": run_id, "healthy_seconds": 10}


@app.get("/metrics", response_class=PlainTextResponse)
async def metrics():
    run = app.state.run
    return run.metrics(app.state.pool.checked_out) if run is not None else ""


@app.middleware("http")
async def observe_payment(request: Request, call_next):
    if request.url.path != "/payments" or request.method != "POST":
        return await call_next(request)
    run = app.state.run
    if run is None or request.headers.get("X-Demo-Run") != run.id:
        return JSONResponse({"detail": "Start a demo run first"}, status_code=409)
    request.state.fault = time.monotonic() >= run.fault_at
    response = await call_next(request)
    run.requests[response.status_code] += 1
    await run.log(
        app.state.loki, response.status_code, getattr(request.state, "stack", None)
    )
    return response


@app.exception_handler(HTTPException)
async def handle_http_error(request: Request, exc: HTTPException):
    if exc.status_code == 500:
        frame = traceback.extract_tb(exc.__traceback__)[-1]
        path = Path(frame.filename).relative_to(Path(__file__).resolve().parents[1])
        request.state.stack = f"{path}:{frame.lineno} in {frame.name}"
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
