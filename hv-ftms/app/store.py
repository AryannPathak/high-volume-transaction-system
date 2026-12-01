"""Shop service: stock reservation + payment in ONE database transaction.

Checkout, step by step (all inside a single transaction, re-run on transient conflicts):
  1. idempotency check (user, Idempotency-Key) -> replay returns the stored order
  2. reserve stock with one conditional UPDATE per product, in id order:
         UPDATE products SET stock = stock - :qty WHERE id = :id AND stock >= :qty
     The WHERE clause is evaluated under the row lock, so two buyers can never both take the last unit,
     and the CHECK (stock >= 0) constraint is a second line of defence.
  3. create the order + items (price snapshot)
  4. pay through the double-entry ledger (customer account -> store merchant account)
  5. outbox event + audit row
If payment fails (e.g. insufficient funds) the exception rolls back everything, including the stock reservation.

Lock order is always products (by id) -> accounts (by id), so checkouts and plain transfers cannot deadlock.
"""
from __future__ import annotations

import json
import secrets
from decimal import Decimal
from typing import Optional

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from . import ledger, metrics
from .config import get_settings
from .models import (
    MERCHANT_ACCOUNT_NUMBER,
    Account,
    Order,
    OrderItem,
    OrderStatus,
    OutboxEvent,
    Product,
    Transfer,
    TransferStatus,
    User,
    new_id,
    utcnow,
)


class OutOfStock(ledger.LedgerError):
    status_code, code = 409, "out_of_stock"


def new_order_reference() -> str:
    return "ORD-" + secrets.token_hex(6).upper()


def _event(db: Session, event_type: str, order: Order) -> None:
    eid = new_id()
    payload = {
        "event_id": eid,
        "type": event_type,
        "order_id": order.id,
        "reference": order.reference,
        "amount": str(order.total),
        "status": order.status,
        "occurred_at": utcnow().isoformat(),
    }
    db.add(OutboxEvent(event_id=eid, event_type=event_type, key=order.id, payload=json.dumps(payload)))


def ensure_merchant_account(db: Session, admin: User) -> Account:
    acct = db.scalar(select(Account).where(Account.account_number == MERCHANT_ACCOUNT_NUMBER))
    if acct:
        return acct
    try:
        acct = ledger.create_account(db, admin.id, number=MERCHANT_ACCOUNT_NUMBER)
        db.commit()
        return acct
    except IntegrityError:
        db.rollback()
        return db.scalar(select(Account).where(Account.account_number == MERCHANT_ACCOUNT_NUMBER))


def _find_order(db: Session, user_id: str, key: str) -> Optional[Order]:
    return db.scalar(select(Order).where(Order.user_id == user_id, Order.idempotency_key == key))


def checkout(
    db: Session,
    *,
    user: User,
    source_number: str,
    items: dict[str, int],
    idempotency_key: str,
) -> tuple[Order, bool]:
    """Place an order. `items` maps product_id -> quantity. Returns (order, was_replay)."""
    settings = get_settings()
    if not items:
        raise ledger.InvalidTransfer("Your cart is empty")

    def _do() -> tuple[Order, bool]:
        src = db.scalar(select(Account).where(Account.account_number == source_number))
        if src is None:
            raise ledger.NotFound("Payment account not found")
        if src.owner_id != user.id:
            raise ledger.Forbidden("You can only pay from your own accounts")
        merchant = db.scalar(select(Account).where(Account.account_number == MERCHANT_ACCOUNT_NUMBER))
        if merchant is None:
            raise ledger.NotFound("The store is not configured")

        existing = _find_order(db, user.id, idempotency_key)
        if existing is not None:
            if {i.product_id: i.quantity for i in existing.items} != items:
                raise ledger.Conflict("Idempotency-Key was already used with a different cart")
            return existing, True

        # 2. reserve stock (atomic, ordered by id => no deadlocks between carts)
        for pid in sorted(items):
            qty = items[pid]
            res = db.execute(
                update(Product)
                .where(Product.id == pid, Product.is_active.is_(True), Product.stock >= qty)
                .values(stock=Product.stock - qty)
                .execution_options(synchronize_session=False)
            )
            if res.rowcount != 1:
                p = db.get(Product, pid, populate_existing=True)
                if p is None or not p.is_active:
                    raise ledger.NotFound("A product in your cart is no longer available")
                metrics.STOCK_REJECTIONS.inc()
                left = max(p.stock, 0)
                raise OutOfStock(f"Only {left} left of '{p.name}'" if left else f"'{p.name}' is out of stock")

        products = {
            p.id: p
            for p in db.scalars(select(Product).where(Product.id.in_(list(items))).execution_options(populate_existing=True))
        }
        total = sum((products[pid].price * qty for pid, qty in items.items()), Decimal("0.00"))
        if total > settings.max_transfer_amount:
            raise ledger.InvalidTransfer(f"Order total exceeds the limit of {settings.max_transfer_amount}")

        # 3. order + price snapshot
        order = Order(
            reference=new_order_reference(),
            user_id=user.id,
            idempotency_key=idempotency_key,
            status=OrderStatus.PAID,
            total=total,
            items=[
                OrderItem(product_id=pid, name=products[pid].name, unit_price=products[pid].price, quantity=items[pid])
                for pid in sorted(items)
            ],
        )
        db.add(order)
        db.flush()  # unique (user, key): a racing duplicate raises IntegrityError here

        # 4. payment through the ledger (same transaction)
        pay = Transfer(
            reference=ledger.new_reference(),
            idempotency_key=f"order:{order.id}",
            requester_id=user.id,
            source_account_id=src.id,
            destination_account_id=merchant.id,
            amount=total,
            currency=src.currency,
            description=f"Payment for {order.reference}",
            status=TransferStatus.PENDING,
        )
        db.add(pay)
        db.flush()
        ledger._post(db, pay, actor=user.username)
        if pay.status != TransferStatus.COMPLETED:
            # Raising rolls back the stock reservation, the order and the failed payment row together.
            raise ledger.InsufficientFunds(pay.failure_reason or "Payment failed")

        order.payment_transfer_id = pay.id
        _event(db, "order.paid", order)
        ledger.audit(db, user.username, "order.place", order.reference, "success", f"{total} {src.currency}")
        return order, False

    try:
        order, replay = ledger.run_with_retries(db, _do)
    except IntegrityError:
        db.rollback()
        existing = _find_order(db, user.id, idempotency_key)
        if existing is None:
            raise
        order, replay = existing, True

    if replay:
        metrics.IDEMPOTENT_REPLAYS.inc()
    else:
        metrics.ORDERS.labels(order.status).inc()
    return order, replay


def refund_order(db: Session, reference: str, admin: User, reason: Optional[str] = None) -> Order:
    """Admin refund: restock, post a linked ledger reversal of the payment, mark REFUNDED (one transaction)."""

    def _do() -> Order:
        order = db.scalar(select(Order).where(Order.reference == reference).with_for_update())
        if order is None:
            raise ledger.NotFound("Order not found")
        if order.status not in (OrderStatus.PAID, OrderStatus.SHIPPED):
            raise ledger.Conflict(f"Order cannot be refunded (status: {order.status})")
        for item in sorted(order.items, key=lambda i: i.product_id):
            db.execute(
                update(Product)
                .where(Product.id == item.product_id)
                .values(stock=Product.stock + item.quantity)
                .execution_options(synchronize_session=False)
            )
        payment = db.get(Transfer, order.payment_transfer_id)
        rev = ledger._reverse(db, payment.reference, admin, reason or f"Refund of {order.reference}")
        order.status = OrderStatus.REFUNDED
        order.refund_transfer_id = rev.id
        _event(db, "order.refunded", order)
        ledger.audit(db, admin.username, "order.refund", order.reference, "success", reason)
        return order

    order = ledger.run_with_retries(db, _do)
    metrics.ORDERS.labels(OrderStatus.REFUNDED).inc()
    return order


_NEXT_STATUS = {OrderStatus.PAID: OrderStatus.SHIPPED, OrderStatus.SHIPPED: OrderStatus.DELIVERED}


def advance_order(db: Session, reference: str, new_status: str, admin: User) -> Order:
    """Fulfilment flow: PAID -> SHIPPED -> DELIVERED (forward only)."""

    def _do() -> Order:
        order = db.scalar(select(Order).where(Order.reference == reference).with_for_update())
        if order is None:
            raise ledger.NotFound("Order not found")
        if _NEXT_STATUS.get(order.status) != new_status:
            raise ledger.Conflict(f"Cannot move an order from {order.status} to {new_status}")
        order.status = new_status
        ledger.audit(db, admin.username, "order.status", order.reference, "success", new_status)
        return order

    return ledger.run_with_retries(db, _do)
