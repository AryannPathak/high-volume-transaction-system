"""Concurrency, retry and consistency tests (separate DB sessions per thread, like separate requests)."""
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from sqlalchemy import select

from app import ledger
from app.database import SessionLocal
from app.models import Account, Transfer, User


def _user(db_session, name):
    return db_session.scalar(select(User).where(User.username == name))


def _post(requester_name, src, dst, amount, key):
    with SessionLocal() as db:
        user = _user(db, requester_name)
        try:
            t, replay = ledger.create_transfer(
                db, requester=user, source_number=src, destination_number=dst,
                amount=Decimal(amount), currency=None, idempotency_key=key,
            )
            return t.reference, t.status, replay
        except ledger.LedgerError as exc:
            return None, exc.code, False


def test_concurrent_spends_never_overdraw(make_user, db):
    """20 parallel 1000-unit transfers from a 10000 balance: exactly 10 succeed, balance ends at 0."""
    a, b = make_user(), make_user()
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(lambda _: _post(a.username, a.account, b.account, "1000.00", uuid.uuid4().hex), range(20)))
    statuses = [r[1] for r in results]
    assert statuses.count("COMPLETED") == 10
    assert statuses.count("FAILED") == 10
    assert Decimal(a.balance()) == 0 and Decimal(b.balance()) == Decimal("20000.00")
    assert ledger.reconcile(db)["ok"]


def test_concurrent_duplicates_of_same_key_post_once(make_user, db):
    a, b = make_user(), make_user()
    key = uuid.uuid4().hex
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: _post(a.username, a.account, b.account, "50.00", key), range(8)))
    assert len({r[0] for r in results}) == 1  # all callers see the same transfer
    assert [r[2] for r in results].count(False) == 1  # exactly one real creation
    assert Decimal(a.balance()) == Decimal("9950.00")
    assert len(db.scalars(select(Transfer).where(Transfer.idempotency_key == key)).all()) == 1


def test_opposite_direction_transfers_do_not_deadlock(make_user, db):
    a, b = make_user(), make_user()

    def job(i):
        if i % 2:
            return _post(a.username, a.account, b.account, "10.00", uuid.uuid4().hex)
        return _post(b.username, b.account, a.account, "10.00", uuid.uuid4().hex)

    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(pool.map(job, range(40)))
    assert all(r[1] == "COMPLETED" for r in results)
    assert Decimal(a.balance()) == Decimal("10000.00") and Decimal(b.balance()) == Decimal("10000.00")
    assert ledger.reconcile(db)["ok"]


def test_money_is_conserved_under_load(make_user, db):
    users = [make_user() for _ in range(4)]
    nums = [u.account for u in users]

    def job(i):
        s, d = i % 4, (i * 3 + 1) % 4
        if s == d:
            d = (d + 1) % 4
        return _post(users[s].username, nums[s], nums[d], "7.25", uuid.uuid4().hex)

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(job, range(60)))
    total = sum(Decimal(u.balance()) for u in users)
    assert total == Decimal("40000.00")
    report = ledger.reconcile(db)
    assert report["ok"], report
    assert db.scalar(select(Account).where(Account.account_number == "SYSTEM-FUNDING")).balance == Decimal("-40000.00")
