from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .. import ledger
from ..database import get_db
from ..models import Account, LedgerEntry, Role, User
from ..schemas import AccountOut, LedgerEntryOut
from ..security import get_current_user

router = APIRouter(prefix="/api/accounts", tags=["accounts"])


@router.get("", response_model=list[AccountOut])
def list_accounts(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    q = select(Account).where(Account.is_system.is_(False)).order_by(Account.created_at)
    if user.role != Role.ADMIN:
        q = q.where(Account.owner_id == user.id)
    else:
        q = q.limit(200)
    return db.scalars(q).all()


@router.post("", response_model=AccountOut, status_code=201)
def open_account(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """Open an additional (empty) simulated account."""

    def _do() -> Account:
        count = db.scalar(select(func.count()).select_from(Account).where(Account.owner_id == user.id))
        if count >= 5:
            raise ledger.Conflict("Account limit reached (5)")
        acct = ledger.create_account(db, user.id)
        ledger.audit(db, user.username, "account.open", acct.account_number, "success")
        return acct

    return ledger.run_with_retries(db, _do)


@router.get("/{account_number}/ledger", response_model=list[LedgerEntryOut])
def account_ledger(
    account_number: str,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    acct = db.scalar(select(Account).where(Account.account_number == account_number))
    if acct is None or (user.role != Role.ADMIN and acct.owner_id != user.id):
        raise ledger.NotFound("Account not found")  # same answer for "missing" and "not yours"
    q = select(LedgerEntry).where(LedgerEntry.account_id == acct.id).order_by(LedgerEntry.id.desc()).limit(limit).offset(offset)
    return db.scalars(q).all()
