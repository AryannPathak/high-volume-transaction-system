from datetime import date, datetime, time, timezone
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session, aliased, selectinload

from .. import ledger
from ..ai import service as ai_service
from ..database import get_db
from ..models import Account, Order, Role, Transfer, TransferStatus, User
from ..schemas import ReverseIn, TransferIn, TransferOut, TransferPage, transfer_to_out
from ..security import get_current_user, require_admin

router = APIRouter(prefix="/api/transfers", tags=["transfers"])

_STATUSES = {TransferStatus.PENDING, TransferStatus.COMPLETED, TransferStatus.FAILED, TransferStatus.REVERSED}


@router.post("", response_model=TransferOut, status_code=201)
def create_transfer(
    body: TransferIn,
    response: Response,
    background: BackgroundTasks,
    mode: str = Query("sync", pattern="^(sync|async)$", description="async = accept now, post via Kafka worker"),
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """201 completed | 202 accepted/pending | 200 replay of an earlier identical request | 422 failed."""
    t, replay = ledger.create_transfer(
        db,
        requester=user,
        source_number=body.source_account,
        destination_number=body.destination_account,
        amount=body.amount,
        currency=body.currency,
        idempotency_key=idempotency_key,
        description=body.description,
        async_mode=(mode == "async"),
    )
    if not replay and t.status == TransferStatus.COMPLETED:
        background.add_task(ai_service.score_in_background, t.id)
    if replay:
        response.status_code = 200
    elif t.status == TransferStatus.PENDING:
        response.status_code = 202
    elif t.status == TransferStatus.FAILED:
        response.status_code = 422
    return transfer_to_out(t, replay=replay)


@router.get("", response_model=TransferPage)
def search_transfers(
    reference: Optional[str] = Query(None, max_length=24),
    account: Optional[str] = Query(None, max_length=20),
    status: Optional[str] = Query(None),
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Search by reference, account, status and date range. Non-admins only see their own transfers."""
    if status and status.upper() not in _STATUSES:
        raise ledger.InvalidTransfer(f"status must be one of {sorted(_STATUSES)}")

    src, dst = aliased(Account), aliased(Account)
    base = select(Transfer).join(src, Transfer.source_account_id == src.id).join(dst, Transfer.destination_account_id == dst.id)
    if user.role != Role.ADMIN:
        base = base.where((src.owner_id == user.id) | (dst.owner_id == user.id))
    if reference:
        base = base.where(Transfer.reference.like(reference.upper() + "%"))
    if account:
        base = base.where((src.account_number == account) | (dst.account_number == account))
    if status:
        base = base.where(Transfer.status == status.upper())
    if date_from:
        base = base.where(Transfer.created_at >= datetime.combine(date_from, time.min, tzinfo=timezone.utc))
    if date_to:
        base = base.where(Transfer.created_at <= datetime.combine(date_to, time.max, tzinfo=timezone.utc))

    total = db.scalar(select(func.count()).select_from(base.subquery()))
    rows = db.scalars(
        base.options(selectinload(Transfer.source), selectinload(Transfer.destination))
        .order_by(Transfer.created_at.desc(), Transfer.id)
        .limit(limit)
        .offset(offset)
    ).all()
    return TransferPage(items=[transfer_to_out(t) for t in rows], total=total, limit=limit, offset=offset)


@router.get("/{reference}", response_model=TransferOut)
def get_transfer(reference: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    t = db.scalar(select(Transfer).where(Transfer.reference == reference.upper()))
    if t is None:
        raise ledger.NotFound("Transfer not found")
    if user.role != Role.ADMIN and user.id not in (t.source.owner_id, t.destination.owner_id):
        raise ledger.NotFound("Transfer not found")
    orig_ref = None
    if t.reversal_of_id:
        orig = db.get(Transfer, t.reversal_of_id)
        orig_ref = orig.reference if orig else None
    return transfer_to_out(t, reversal_of_ref=orig_ref)


@router.post("/{reference}/reverse", response_model=TransferOut, status_code=201)
def reverse(
    reference: str,
    body: ReverseIn | None = None,
    admin: User = Depends(require_admin),
    db: Session = Depends(get_db),
):
    """Admin only: post a linked reversal. The original entries stay in the ledger."""
    paid_order = db.scalar(
        select(Order.reference).join(Transfer, Transfer.id == Order.payment_transfer_id).where(Transfer.reference == reference.upper())
    )
    if paid_order:
        raise ledger.Conflict(f"This transfer paid for order {paid_order}. Refund the order instead.")
    try:
        rev = ledger.reverse_transfer(db, reference.upper(), admin, body.reason if body else None)
    except ledger.LedgerError as exc:
        db.rollback()
        ledger.audit(db, admin.username, "transfer.reverse", reference.upper(), "denied", exc.message)
        db.commit()
        raise
    return transfer_to_out(rev, reversal_of_ref=reference.upper())
