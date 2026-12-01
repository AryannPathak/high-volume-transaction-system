"""Demo data for the AI screens (SYNTHETIC users and activity).

A fresh installation has no history, so the dashboards would be empty. This creates demo shoppers who each follow a
buying style, spreads their orders and transfers over the last ~5 months (so spending trends and demand history exist),
scores all of it with the fraud model, and then plays out a few live fraud scenarios so the review queue has examples.
Every operation uses the normal ledger and checkout code, so balances stay consistent (reconciliation stays OK).
"""
from __future__ import annotations

import datetime as dt
import random
import uuid
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .. import ledger, store
from ..config import get_settings
from ..models import Account, LedgerEntry, Order, Product, Role, Transfer, User, utcnow
from ..security import hash_password
from . import insights, service

# archetype -> (category weights, orders over the period, transfers over the period)
STYLES = {
    "family_planner": ({"Groceries": 5, "Dairy": 3, "Household": 3}, 16, 3),
    "snack_lover": ({"Snacks": 6, "Beverages": 3, "Dairy": 1}, 18, 2),
    "tech_enthusiast": ({"Electronics": 6, "Books": 1, "Fashion": 1}, 6, 4),
    "bargain_hunter": ({"Groceries": 3, "Snacks": 2, "Household": 2}, 10, 2),
    "heavy_sender": ({"Groceries": 1, "Beverages": 1}, 4, 16),
}


def _backdate(db: Session, transfer_id: str, when: dt.datetime) -> None:
    db.execute(update(Transfer).where(Transfer.id == transfer_id).values(created_at=when, completed_at=when))
    db.execute(update(LedgerEntry).where(LedgerEntry.transfer_id == transfer_id).values(created_at=when))


def _make_user(db: Session, name: str, funds: Decimal, age_days: int) -> tuple[User, Account]:
    user = db.scalar(select(User).where(User.username == name))
    if user is not None:
        return user, db.scalar(select(Account).where(Account.owner_id == user.id))
    pw = hash_password("Demo@12345")

    def _do():
        u = User(username=name, password_hash=pw, role=Role.USER)
        db.add(u)
        db.flush()
        a = ledger.create_account(db, u.id)
        ledger.fund_account(db, a, u, funds)
        return u, a

    user, acct = ledger.run_with_retries(db, _do)
    when = utcnow() - dt.timedelta(days=age_days)
    db.execute(update(Account).where(Account.id == acct.id).values(created_at=when))
    db.execute(update(User).where(User.id == user.id).values(created_at=when))
    opening = db.scalar(select(Transfer.id).where(Transfer.destination_account_id == acct.id, Transfer.idempotency_key.like("opening:%")))
    if opening:
        _backdate(db, opening, when)
    db.commit()
    return user, acct


def seed(db: Session, users: int = 10, seed_value: int = 7) -> dict:
    r = random.Random(seed_value)
    now = utcnow()
    products = list(db.scalars(select(Product).where(Product.is_active.is_(True), Product.stock > 0)))
    if not products:
        raise ledger.InvalidTransfer("The catalogue is empty")
    by_cat: dict[str, list[Product]] = {}
    for p in products:
        by_cat.setdefault(p.category, []).append(p)

    styles = list(STYLES)
    people = []
    for i in range(1, users + 1):
        style = styles[(i - 1) % len(styles)]
        user, acct = _make_user(db, f"demo{i:02d}", Decimal("250000.00"), age_days=r.randint(120, 170))
        people.append((user, acct, style))

    # (when, kind, payload) events for everybody, processed oldest first so each payment sees its own past
    events = []
    for user, acct, style in people:
        weights, n_orders, n_xfers = STYLES[style]
        for _ in range(n_orders):
            events.append((now - dt.timedelta(days=r.uniform(1, 150), hours=r.uniform(0, 8)), "order", (user, acct, weights)))
        for _ in range(n_xfers):
            events.append((now - dt.timedelta(days=r.uniform(1, 150), hours=r.uniform(0, 8)), "xfer", (user, acct, None)))
    events.sort(key=lambda e: e[0])

    n_orders = n_xfers = skipped = 0
    scored_ids: list[str] = []
    for when, kind, (user, acct, weights) in events:
        try:
            if kind == "order":
                cats = [c for c in weights if c in by_cat]
                chosen: dict[str, int] = {}
                for _ in range(r.randint(1, 4)):
                    c = r.choices(cats, weights=[weights[x] for x in cats])[0]
                    p = r.choice(by_cat[c])
                    chosen[p.id] = chosen.get(p.id, 0) + r.randint(1, 3)
                order, _ = store.checkout(db, user=user, source_number=acct.account_number, items=chosen, idempotency_key=uuid.uuid4().hex)
                db.execute(update(Order).where(Order.id == order.id).values(created_at=when, updated_at=when))
                _backdate(db, order.payment_transfer_id, when)
                db.commit()
                scored_ids.append(order.payment_transfer_id)
                n_orders += 1
            else:
                other = r.choice([a for u, a, _ in people if u.id != user.id])
                amount = Decimal(r.randint(200, 3500))
                t, _ = ledger.create_transfer(db, requester=user, source_number=acct.account_number, destination_number=other.account_number,
                                              amount=amount, currency=None, idempotency_key=uuid.uuid4().hex, description="Demo transfer")
                if t.status == "COMPLETED":
                    _backdate(db, t.id, when)
                    db.commit()
                    scored_ids.append(t.id)
                    n_xfers += 1
        except ledger.LedgerError:
            db.rollback()
            skipped += 1

    # score all history with the fraud model (each payment is judged against the payments before it)
    for tid in scored_ids:
        service.score_payment(db, tid)

    # live fraud scenarios (happening "now") so the administrator review queue has examples
    live = _fraud_scenarios(db, people, r)
    return {"demo_users": len(people), "orders": n_orders, "transfers": n_xfers, "skipped": skipped, "scored_history": len(scored_ids), "live_fraud_scenarios": live}


def _fraud_scenarios(db: Session, people, r: random.Random) -> list[str]:
    done = []
    mule_user, mule_acct = _make_user(db, "newcomer01", Decimal("500.00"), age_days=0)  # brand-new recipient account
    # 1) account drain: almost the whole balance to a brand-new account
    victim = people[0]
    bal = Decimal(db.get(Account, victim[1].id).balance)
    t = _try_transfer(db, victim[0], victim[1], mule_acct, (bal * Decimal("0.93")).quantize(Decimal("1")))
    done.append("account drain" if t else "account drain (not posted)")
    # 2) velocity burst: many quick payments to a new account
    burster = people[min(1, len(people) - 1)]
    ok = sum(1 for _ in range(7) if _try_transfer(db, burster[0], burster[1], mule_acct, Decimal(r.randint(900, 1400))))
    done.append(f"velocity burst ({ok} quick payments)")
    # 3) amount spike: ~15x the user's usual payment to a new account
    spiker = people[min(2, len(people) - 1)]
    t = _try_transfer(db, spiker[0], spiker[1], mule_acct, Decimal(r.randint(40000, 60000)))
    done.append("amount spike" if t else "amount spike (not posted)")
    return done


def _try_transfer(db: Session, user: User, src: Account, dst: Account, amount: Decimal):
    try:
        t, _ = ledger.create_transfer(db, requester=user, source_number=src.account_number, destination_number=dst.account_number, amount=amount,
                                      currency=None, idempotency_key=uuid.uuid4().hex, description="Demo scenario")
    except ledger.LedgerError:
        db.rollback()
        return None
    if t.status == "COMPLETED":
        service.score_payment(db, t.id)
        return t
    return None


_ = (insights, get_settings)
