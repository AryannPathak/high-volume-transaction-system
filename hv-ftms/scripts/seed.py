"""Seed synthetic demo data:  python -m scripts.seed --users 20

Creates the funding account, the admin user, and N demo users (demo001..., password 'Demo@12345')
with simulated opening balances and a few random transfers. No real financial data is used.
"""
import argparse
import random
import uuid
from decimal import Decimal

from sqlalchemy import select

from app import ledger
from app.config import get_settings
from app.database import Base, SessionLocal, engine
from app.main import bootstrap
from app.models import Role, User
from app.security import hash_password


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--users", type=int, default=20)
    p.add_argument("--transfers", type=int, default=50)
    args = p.parse_args()

    if get_settings().auto_create_tables:
        Base.metadata.create_all(engine)
    bootstrap()
    pw = hash_password("Demo@12345")
    created: list[User] = []
    with SessionLocal() as db:
        for i in range(1, args.users + 1):
            name = f"demo{i:03d}"
            if db.scalar(select(User.id).where(User.username == name)):
                continue

            def _do(name=name):
                u = User(username=name, password_hash=pw, role=Role.USER)
                db.add(u)
                db.flush()
                acct = ledger.create_account(db, u.id)
                ledger.fund_account(db, acct, u, get_settings().opening_balance)
                return u

            created.append(ledger.run_with_retries(db, _do))

        users = db.scalars(select(User).where(User.role == Role.USER)).all()
        from app.models import Account

        accts = {a.owner_id: a for a in db.scalars(select(Account).where(Account.is_system.is_(False)))}
        done = 0
        for _ in range(args.transfers if len(users) > 1 else 0):
            a, b = random.sample(users, 2)
            ledger.create_transfer(
                db, requester=a, source_number=accts[a.id].account_number, destination_number=accts[b.id].account_number,
                amount=Decimal(random.randint(1, 300)), currency=None, idempotency_key=uuid.uuid4().hex,
            )
            done += 1
    print(f"seeded {len(created)} new users, {done} transfers. Admin login: {get_settings().admin_username} / (ADMIN_PASSWORD)")


if __name__ == "__main__":
    main()
