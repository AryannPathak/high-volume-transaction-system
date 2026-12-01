"""Transfer engine: atomic double-entry posting, idempotency, concurrency control, reversal, reconciliation.

Design summary
--------------
* One DB transaction per transfer: transfer row + two ledger entries + balance updates + outbox event + audit row.
  Either everything is committed or nothing is, so a partial debit/credit cannot exist.
* Accounts are locked with SELECT ... FOR UPDATE in a fixed (id) order, so opposite transfers cannot deadlock.
* (requester, Idempotency-Key) is a unique constraint: a retried request returns the stored result instead of
  posting twice, even when two identical requests race.
* Transient conflicts (deadlock, serialization failure, lock timeout) are retried with jittered backoff.
"""
from __future__ import annotations

import json
import random
import secrets
import time
from datetime import datetime
from decimal import Decimal
from typing import Callable, Optional, TypeVar

from sqlalchemy import case, func, or_, select
from sqlalchemy.exc import IntegrityError, OperationalError
from sqlalchemy.orm import Session

from . import metrics
from .config import get_settings
from .models import (
    FUNDING_ACCOUNT_NUMBER,
    Account,
    AuditLog,
    Direction,
    LedgerEntry,
    OutboxEvent,
    Transfer,
    TransferStatus,
    User,
    new_id,
    utcnow,
)

T = TypeVar("T")


# --------------------------------------------------------------------------- errors
class LedgerError(Exception):
    status_code = 400
    code = "ledger_error"

    def __init__(self, message: str):
        super().__init__(message)
        self.message = message


class NotFound(LedgerError):
    status_code, code = 404, "not_found"


class Forbidden(LedgerError):
    status_code, code = 403, "forbidden"


class InvalidTransfer(LedgerError):
    status_code, code = 422, "invalid_transfer"


class Conflict(LedgerError):
    status_code, code = 409, "conflict"


class InsufficientFunds(LedgerError):
    status_code, code = 422, "insufficient_funds"


# --------------------------------------------------------------------------- helpers
def new_reference() -> str:
    return "TXN-" + secrets.token_hex(6).upper()


def audit(db: Session, actor: str, action: str, entity: Optional[str], outcome: str, detail: Optional[str] = None) -> None:
    """Audit rows join the caller's transaction. Never put secrets or full request bodies in `detail`."""
    db.add(AuditLog(actor=actor, action=action, entity=entity, outcome=outcome, detail=(detail or "")[:300] or None))


def add_outbox(db: Session, event_type: str, t: Transfer, **extra) -> None:
    event_id = new_id()
    payload = {
        "event_id": event_id,
        "type": event_type,
        "transfer_id": t.id,
        "reference": t.reference,
        "source_account_id": t.source_account_id,
        "destination_account_id": t.destination_account_id,
        "amount": str(t.amount),
        "currency": t.currency,
        "status": t.status,
        "occurred_at": utcnow().isoformat(),
        **extra,
    }
    db.add(OutboxEvent(event_id=event_id, event_type=event_type, key=t.id, payload=json.dumps(payload)))


def run_with_retries(db: Session, fn: Callable[[], T], attempts: Optional[int] = None) -> T:
    """Run `fn` and commit; retry the whole unit of work on transient DB conflicts.

    `fn` must be safe to re-run from scratch (it re-reads everything it needs).
    """
    attempts = attempts or get_settings().max_retries
    for i in range(attempts):
        try:
            result = fn()
            db.commit()
            return result
        except OperationalError:
            db.rollback()
            if i == attempts - 1:
                raise
            metrics.TX_RETRIES.inc()
            time.sleep(min(0.05 * (2**i), 1.0) * (0.5 + random.random()))
        except Exception:
            db.rollback()
            raise
    raise RuntimeError("unreachable")  # pragma: no cover


def _record_metrics(t: Transfer) -> None:
    metrics.TRANSFERS.labels(t.status).inc()
    if t.completed_at and t.created_at:
        a, b = _naive(t.completed_at), _naive(t.created_at)
        metrics.POSTING_SECONDS.observe(max((a - b).total_seconds(), 0.0))


def _d(value) -> Decimal:
    """Normalise to exactly 2 decimals (SQLite stores NUMERIC as float; PostgreSQL is already exact)."""
    return Decimal(str(value)).quantize(Decimal("0.01"))


def _naive(dt: datetime) -> datetime:
    return dt.replace(tzinfo=None) if dt.tzinfo else dt


# --------------------------------------------------------------------------- accounts
def create_account(db: Session, owner_id: Optional[str], *, number: Optional[str] = None, is_system: bool = False) -> Account:
    number = number or "ACC" + "".join(secrets.choice("0123456789") for _ in range(10))
    acct = Account(
        account_number=number,
        owner_id=owner_id,
        currency=get_settings().currency,
        balance=Decimal("0.00"),
        is_system=is_system,
    )
    db.add(acct)
    db.flush()
    return acct


def ensure_funding_account(db: Session) -> Account:
    acct = db.scalar(select(Account).where(Account.account_number == FUNDING_ACCOUNT_NUMBER))
    if acct:
        return acct
    try:
        acct = create_account(db, None, number=FUNDING_ACCOUNT_NUMBER, is_system=True)
        db.commit()
        return acct
    except IntegrityError:  # another process created it first
        db.rollback()
        return db.scalar(select(Account).where(Account.account_number == FUNDING_ACCOUNT_NUMBER))


def fund_account(db: Session, account: Account, owner: User, amount: Decimal) -> Transfer:
    """Credit a simulated opening balance. Balanced double-entry from the internal funding account."""
    funding = db.scalar(select(Account).where(Account.account_number == FUNDING_ACCOUNT_NUMBER))
    if funding is None:
        raise NotFound("Funding account is not initialised")
    t = Transfer(
        reference=new_reference(),
        idempotency_key=f"opening:{account.id}",
        requester_id=owner.id,
        source_account_id=funding.id,
        destination_account_id=account.id,
        amount=amount,
        currency=account.currency,
        description="Opening balance (simulated funds)",
        status=TransferStatus.PENDING,
    )
    db.add(t)
    db.flush()
    _post(db, t, actor="system")
    return t


# --------------------------------------------------------------------------- posting
def _lock_account(db: Session, account_id: str) -> Account:
    acct = db.get(Account, account_id, with_for_update=True, populate_existing=True)
    if acct is None:  # pragma: no cover - FK guarantees existence
        raise NotFound("Account not found")
    return acct


def _post(db: Session, t: Transfer, actor: str) -> None:
    """Post a PENDING transfer inside the caller's transaction (caller commits)."""
    if t.status != TransferStatus.PENDING:
        return  # already posted/failed: replays and duplicate events are harmless

    # Fixed lock order (by id) => no deadlock between A->B and B->A.
    locked = {aid: _lock_account(db, aid) for aid in sorted({t.source_account_id, t.destination_account_id})}
    src, dst = locked[t.source_account_id], locked[t.destination_account_id]

    reason: Optional[str] = None
    if not src.is_active or not dst.is_active:
        reason = "Account is not active"
    elif src.currency != t.currency or dst.currency != t.currency:
        reason = "Currency mismatch"
    elif not src.is_system and src.balance < t.amount:
        reason = "Insufficient funds"

    if reason:
        t.status = TransferStatus.FAILED
        t.failure_reason = reason
        t.completed_at = utcnow()
        add_outbox(db, "transfer.failed", t, reason=reason)
        audit(db, actor, "transfer.post", t.reference, "failed", reason)
        return

    src.balance = src.balance - t.amount
    dst.balance = dst.balance + t.amount
    now = utcnow()
    db.add(LedgerEntry(transfer_id=t.id, account_id=src.id, direction=Direction.DEBIT, amount=t.amount, balance_after=src.balance, created_at=now))
    db.add(LedgerEntry(transfer_id=t.id, account_id=dst.id, direction=Direction.CREDIT, amount=t.amount, balance_after=dst.balance, created_at=now))
    t.status = TransferStatus.COMPLETED
    t.completed_at = now
    add_outbox(db, "transfer.completed", t)
    audit(db, actor, "transfer.post", t.reference, "success", f"{t.amount} {t.currency}")


def _find_by_key(db: Session, requester_id: str, key: str) -> Optional[Transfer]:
    return db.scalar(select(Transfer).where(Transfer.requester_id == requester_id, Transfer.idempotency_key == key))


def create_transfer(
    db: Session,
    *,
    requester: User,
    source_number: str,
    destination_number: str,
    amount: Decimal,
    currency: Optional[str],
    idempotency_key: str,
    description: Optional[str] = None,
    async_mode: bool = False,
) -> tuple[Transfer, bool]:
    """Create (and, unless async, post) a transfer. Returns (transfer, was_replay)."""
    settings = get_settings()
    currency = (currency or settings.currency).upper()
    if currency != settings.currency:
        raise InvalidTransfer(f"Only {settings.currency} is supported")
    if amount <= 0 or amount > settings.max_transfer_amount:
        raise InvalidTransfer(f"Amount must be between 0.01 and {settings.max_transfer_amount}")
    if source_number == destination_number:
        raise InvalidTransfer("Source and destination accounts must differ")

    def _do() -> tuple[Transfer, bool]:
        src = db.scalar(select(Account).where(Account.account_number == source_number))
        dst = db.scalar(select(Account).where(Account.account_number == destination_number))
        if src is None or dst is None:
            raise NotFound("Source or destination account not found")
        if src.owner_id != requester.id:
            raise Forbidden("You can only transfer from your own accounts")
        if src.is_system or dst.is_system:
            raise InvalidTransfer("System accounts cannot be used for transfers")

        existing = _find_by_key(db, requester.id, idempotency_key)
        if existing is not None:
            if (existing.source_account_id, existing.destination_account_id, existing.amount) != (src.id, dst.id, amount):
                raise Conflict("Idempotency-Key was already used with a different request")
            return existing, True

        t = Transfer(
            reference=new_reference(),
            idempotency_key=idempotency_key,
            requester_id=requester.id,
            source_account_id=src.id,
            destination_account_id=dst.id,
            amount=amount,
            currency=currency,
            description=description,
            status=TransferStatus.PENDING,
        )
        db.add(t)
        db.flush()  # unique (requester, key) enforced here; a racing duplicate raises IntegrityError
        if async_mode:
            # Accepted + persisted before we acknowledge; the worker posts it from the outbox event.
            add_outbox(db, "transfer.requested", t)
            audit(db, requester.username, "transfer.accept", t.reference, "accepted")
        else:
            _post(db, t, actor=requester.username)
        return t, False

    try:
        t, replay = run_with_retries(db, _do)
    except IntegrityError:
        db.rollback()
        existing = _find_by_key(db, requester.id, idempotency_key)
        if existing is None:
            raise
        t, replay = existing, True

    if replay:
        metrics.IDEMPOTENT_REPLAYS.inc()
    elif t.status != TransferStatus.PENDING:
        _record_metrics(t)
    return t, replay


def post_transfer(db: Session, transfer_id: str, actor: str = "worker") -> Optional[Transfer]:
    """Post an accepted (PENDING) transfer. Idempotent. Caller commits."""
    t = db.get(Transfer, transfer_id, with_for_update=True, populate_existing=True)
    if t is None:
        raise NotFound(f"Transfer {transfer_id} not found")
    _post(db, t, actor)
    return t


# --------------------------------------------------------------------------- reversal
def _reverse(db: Session, reference: str, actor: User, reason: Optional[str] = None) -> Transfer:
    """Reversal inside the caller's transaction (caller commits). Raises InsufficientFunds if it cannot post."""
    orig = db.scalar(select(Transfer).where(Transfer.reference == reference).with_for_update())
    if orig is None:
        raise NotFound("Transfer not found")
    if orig.reversal_of_id is not None:
        raise Conflict("A reversal cannot itself be reversed")
    if orig.status != TransferStatus.COMPLETED:
        raise Conflict(f"Only COMPLETED transfers can be reversed (current status: {orig.status})")
    rev = Transfer(
        reference=new_reference(),
        idempotency_key=f"reversal:{orig.id}",
        requester_id=actor.id,
        source_account_id=orig.destination_account_id,
        destination_account_id=orig.source_account_id,
        amount=orig.amount,
        currency=orig.currency,
        description=(f"Reversal of {orig.reference}" + (f": {reason}" if reason else ""))[:140],
        status=TransferStatus.PENDING,
        reversal_of_id=orig.id,
    )
    db.add(rev)
    db.flush()
    _post(db, rev, actor=actor.username)
    if rev.status != TransferStatus.COMPLETED:
        raise InsufficientFunds(f"Reversal cannot be posted: {rev.failure_reason}")
    orig.status = TransferStatus.REVERSED
    add_outbox(db, "transfer.reversed", orig, reversal_reference=rev.reference)
    audit(db, actor.username, "transfer.reverse", orig.reference, "success", reason)
    return rev


def reverse_transfer(db: Session, reference: str, actor: User, reason: Optional[str] = None) -> Transfer:
    """Post a linked reversal entry. The original postings are never deleted or edited."""
    rev = run_with_retries(db, lambda: _reverse(db, reference, actor, reason))
    _record_metrics(rev)
    return rev


# --------------------------------------------------------------------------- reconciliation
def reconcile(db: Session) -> dict:
    """Verify the ledger is internally consistent. All lists should be empty on a healthy system."""
    signed = func.coalesce(
        func.sum(case((LedgerEntry.direction == Direction.CREDIT, LedgerEntry.amount), else_=-LedgerEntry.amount)),
        0,
    )
    rows = db.execute(
        select(Account.account_number, Account.balance, signed)
        .select_from(Account)
        .outerjoin(LedgerEntry, LedgerEntry.account_id == Account.id)
        .group_by(Account.id, Account.account_number, Account.balance)
    ).all()
    account_mismatches = [
        {"account": n, "balance": str(_d(b)), "ledger_sum": str(_d(s))}
        for n, b, s in rows
        if _d(b) != _d(s)
    ]

    debits = func.coalesce(func.sum(case((LedgerEntry.direction == Direction.DEBIT, LedgerEntry.amount), else_=0)), 0)
    credits = func.coalesce(func.sum(case((LedgerEntry.direction == Direction.CREDIT, LedgerEntry.amount), else_=0)), 0)
    n_entries = func.count(LedgerEntry.id)
    trows = db.execute(
        select(Transfer.reference, debits, credits, n_entries)
        .select_from(Transfer)
        .outerjoin(LedgerEntry, LedgerEntry.transfer_id == Transfer.id)
        .where(Transfer.status.in_([TransferStatus.COMPLETED, TransferStatus.REVERSED]))
        .group_by(Transfer.id, Transfer.reference)
        .having(or_(func.abs(debits - credits) > Decimal("0.001"), n_entries != 2))
    ).all()
    unbalanced = [
        {"reference": r, "debits": str(_d(d)), "credits": str(_d(c)), "entries": n} for r, d, c, n in trows
    ]

    total = db.scalar(select(func.coalesce(func.sum(Account.balance), 0)))
    global_sum = _d(total)
    ok = not account_mismatches and not unbalanced and global_sum == 0
    return {
        "ok": ok,
        "checked_accounts": len(rows),
        "account_mismatches": account_mismatches,
        "unbalanced_transfers": unbalanced,
        "global_balance_sum": str(global_sum),  # must be 0.00: money is only moved, never created
        "checked_at": utcnow().isoformat(),
    }
