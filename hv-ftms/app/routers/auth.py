from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import ledger
from ..config import get_settings
from ..database import get_db
from ..models import Role, User
from ..schemas import LoginIn, RegisterIn, TokenOut, UserOut
from ..security import create_access_token, get_current_user, hash_password, verify_password

router = APIRouter(prefix="/api/auth", tags=["auth"])

# Hash compared against when the username is unknown, so login timing does not reveal valid usernames.
_DUMMY_HASH = hash_password("dummy-password-for-timing")


@router.post("/register", response_model=TokenOut, status_code=201)
def register(body: RegisterIn, db: Session = Depends(get_db)):
    """Create a user with one simulated account holding the opening balance."""
    pw_hash = hash_password(body.password)
    settings = get_settings()

    def _do() -> User:
        if db.scalar(select(User.id).where(User.username == body.username)):
            raise ledger.Conflict("Username is already taken")
        user = User(username=body.username, password_hash=pw_hash, role=Role.USER)
        db.add(user)
        db.flush()
        acct = ledger.create_account(db, user.id)
        ledger.fund_account(db, acct, user, settings.opening_balance)
        ledger.audit(db, user.username, "user.register", user.id, "success")
        return user

    try:
        user = ledger.run_with_retries(db, _do)
    except IntegrityError:
        raise ledger.Conflict("Username is already taken")
    return TokenOut(access_token=create_access_token(user), username=user.username, role=user.role)


@router.post("/login", response_model=TokenOut)
def login(body: LoginIn, db: Session = Depends(get_db)):
    user = db.scalar(select(User).where(User.username == body.username))
    ok = verify_password(body.password, user.password_hash if user else _DUMMY_HASH)
    if not user or not ok:
        ledger.audit(db, body.username[:32], "user.login", None, "denied")
        db.commit()
        raise HTTPException(status_code=401, detail="Incorrect username or password")
    ledger.audit(db, user.username, "user.login", user.id, "success")
    db.commit()
    return TokenOut(access_token=create_access_token(user), username=user.username, role=user.role)


@router.get("/me", response_model=UserOut)
def me(user: User = Depends(get_current_user)):
    return UserOut(username=user.username, role=user.role)
