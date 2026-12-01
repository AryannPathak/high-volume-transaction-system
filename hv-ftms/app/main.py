import logging
from contextlib import asynccontextmanager
from pathlib import Path
from time import perf_counter

import anyio.to_thread
from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from . import ledger, metrics, store
from .catalogue import seed_products
from .config import get_settings
from .database import Base, SessionLocal, engine, get_db
from .models import Role, User
from .ai import service as ai_service
from .routers import accounts, admin, auth, transfers
from .routers import ai as ai_router
from .routers import store as store_router
from .security import hash_password

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
log = logging.getLogger("api")
STATIC_DIR = Path(__file__).parent / "static"


def bootstrap() -> None:
    """Create tables (dev only), the internal funding account and the first admin user."""
    s = get_settings()
    if s.auto_create_tables:
        Base.metadata.create_all(engine)
    with SessionLocal() as db:
        ledger.ensure_funding_account(db)
        if not db.scalar(select(User.id).where(User.username == s.admin_username)):
            try:
                db.add(User(username=s.admin_username, password_hash=hash_password(s.admin_password), role=Role.ADMIN))
                db.commit()
                log.info("created admin user '%s'", s.admin_username)
            except IntegrityError:
                db.rollback()
        admin_user = db.scalar(select(User).where(User.username == s.admin_username))
        store.ensure_merchant_account(db, admin_user)  # the store's own ledger account (owned by admin)
        if s.seed_products:
            seed_products(db)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # Sync endpoints run in a thread pool; size it for the DB pool + expected concurrency.
    anyio.to_thread.current_default_thread_limiter().total_tokens = get_settings().threadpool_size
    bootstrap()
    await anyio.to_thread.run_sync(ai_service.startup)  # loads saved models, or trains them on first start (never fails the app)
    yield


app = FastAPI(
    title="High-Volume Financial Transaction Management System",
    description="Academic prototype with simulated balances. Not connected to any real banking network.",
    version="1.0.0",
    lifespan=lifespan,
)


@app.middleware("http")
async def track_requests(request: Request, call_next):
    start = perf_counter()
    status = 500
    try:
        response = await call_next(request)
        status = response.status_code
        return response
    finally:
        route = request.scope.get("route")
        path = getattr(route, "path", "unmatched")
        metrics.HTTP_REQUESTS.labels(request.method, path, str(status)).inc()
        metrics.HTTP_LATENCY.labels(request.method, path).observe(perf_counter() - start)


@app.exception_handler(ledger.LedgerError)
async def ledger_error_handler(_request: Request, exc: ledger.LedgerError):
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.message, "code": exc.code})


@app.exception_handler(OperationalError)
async def db_busy_handler(_request: Request, _exc: OperationalError):
    # Retries were exhausted. Tell the client it is safe to retry with the same Idempotency-Key.
    return JSONResponse(
        status_code=503,
        content={"detail": "The system is busy. Retry with the same Idempotency-Key.", "code": "busy"},
        headers={"Retry-After": "1"},
    )


app.include_router(auth.router)
app.include_router(accounts.router)
app.include_router(transfers.router)
app.include_router(store_router.router)
app.include_router(ai_router.router)
app.include_router(ai_router.admin_router)
app.include_router(admin.router)


@app.get("/health", tags=["ops"])
def health(db: Session = Depends(get_db)):
    db.execute(text("SELECT 1"))
    return {"status": "ok"}


@app.get("/metrics", tags=["ops"], include_in_schema=False)
def prometheus_metrics(db: Session = Depends(get_db)):
    admin.refresh_outbox_gauges(db)
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC_DIR / "index.html")
