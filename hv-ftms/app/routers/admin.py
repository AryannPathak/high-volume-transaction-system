from datetime import timedelta
from decimal import Decimal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import ledger, metrics
from ..database import get_db
from ..models import AuditLog, DailyStat, DeadLetter, FraudScore, Order, OutboxEvent, Product, Transfer, TransferStatus, User, utcnow
from ..security import require_admin

router = APIRouter(prefix="/api/admin", tags=["admin"], dependencies=[Depends(require_admin)])


def _aware(dt):
    return dt if dt.tzinfo else dt.replace(tzinfo=utcnow().tzinfo)


def _percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(round(p * (len(sorted_vals) - 1))))
    return sorted_vals[idx]


def refresh_outbox_gauges(db: Session) -> tuple[int, float]:
    pending = db.scalar(select(func.count()).select_from(OutboxEvent).where(OutboxEvent.published_at.is_(None))) or 0
    oldest = db.scalar(select(func.min(OutboxEvent.created_at)).where(OutboxEvent.published_at.is_(None)))
    lag = (utcnow() - _aware(oldest)).total_seconds() if oldest else 0.0
    metrics.OUTBOX_PENDING.set(pending)
    metrics.OUTBOX_LAG.set(lag)
    return pending, lag


@router.get("/metrics")
def dashboard_metrics(db: Session = Depends(get_db)):
    """Operational summary for the dashboard (computed from the database, so it is correct across processes)."""
    now = utcnow()
    last_min = db.scalar(
        select(func.count()).select_from(Transfer).where(Transfer.completed_at >= now - timedelta(seconds=60), Transfer.status == TransferStatus.COMPLETED)
    )
    failed_hour = db.scalar(
        select(func.count()).select_from(Transfer).where(Transfer.completed_at >= now - timedelta(hours=1), Transfer.status == TransferStatus.FAILED)
    )
    by_status = dict(db.execute(select(Transfer.status, func.count()).group_by(Transfer.status)).all())

    recent = db.execute(
        select(Transfer.created_at, Transfer.completed_at)
        .where(Transfer.status == TransferStatus.COMPLETED, Transfer.completed_at.is_not(None))
        .order_by(Transfer.completed_at.desc())
        .limit(500)
    ).all()
    lat = sorted((_aware(c) - _aware(s)).total_seconds() * 1000 for s, c in recent)

    pending, lag = refresh_outbox_gauges(db)
    dead = db.scalar(select(func.count()).select_from(DeadLetter).where(DeadLetter.reviewed.is_(False)))
    days = db.scalars(select(DailyStat).order_by(DailyStat.day.desc()).limit(7)).all()
    orders_by_status = dict(db.execute(select(Order.status, func.count()).group_by(Order.status)).all())
    low_stock = db.scalar(select(func.count()).select_from(Product).where(Product.is_active.is_(True), Product.stock <= 10))
    fraud_open = db.scalar(select(func.count()).select_from(FraudScore).where(FraudScore.status == "OPEN")) or 0
    return {
        "fraud_open": fraud_open,
        "orders_by_status": orders_by_status,
        "low_stock_products": low_stock,
        "throughput_per_sec_1m": round(last_min / 60, 2),
        "completed_last_minute": last_min,
        "failed_last_hour": failed_hour,
        "transfers_by_status": by_status,
        "posting_latency_ms": {"p50": round(_percentile(lat, 0.5), 2), "p95": round(_percentile(lat, 0.95), 2), "samples": len(lat)},
        "outbox_pending": pending,
        "outbox_lag_seconds": round(lag, 2),
        "dead_letters_open": dead,
        "users": db.scalar(select(func.count()).select_from(User)),
        "daily": [
            {"day": d.day, "orders": d.orders_count, "completed": d.completed_count, "failed": d.failed_count, "reversed": d.reversed_count, "volume": str(d.volume)}
            for d in reversed(days)
        ],
    }


@router.get("/reconciliation")
def reconciliation(db: Session = Depends(get_db)):
    return ledger.reconcile(db)


@router.get("/audit")
def audit_log(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    actor: str | None = Query(None, max_length=64),
    action: str | None = Query(None, max_length=40),
    db: Session = Depends(get_db),
):
    q = select(AuditLog).order_by(AuditLog.id.desc()).limit(limit).offset(offset)
    if actor:
        q = q.where(AuditLog.actor == actor)
    if action:
        q = q.where(AuditLog.action == action)
    return [
        {"id": a.id, "actor": a.actor, "action": a.action, "entity": a.entity, "outcome": a.outcome, "detail": a.detail, "created_at": a.created_at}
        for a in db.scalars(q)
    ]


@router.get("/dead-letters")
def dead_letters(db: Session = Depends(get_db)):
    rows = db.scalars(select(DeadLetter).order_by(DeadLetter.id.desc()).limit(100)).all()
    return [{"id": r.id, "event_id": r.event_id, "error": r.error, "payload": r.payload, "reviewed": r.reviewed, "created_at": r.created_at} for r in rows]


@router.post("/dead-letters/{dl_id}/review")
def mark_reviewed(dl_id: int, db: Session = Depends(get_db)):
    row = db.get(DeadLetter, dl_id)
    if row is None:
        raise ledger.NotFound("Dead letter not found")
    row.reviewed = True
    db.commit()
    return {"id": dl_id, "reviewed": True}


_ = Decimal  # silence unused import in some linters
