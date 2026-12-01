"""Database schema.

Money is always Numeric(18, 2) (fixed-precision decimal), never float.
Integrity is enforced twice: in application code and by DB constraints
(non-negative balances, positive amounts, unique idempotency keys, ...).
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from .database import Base

Money = Numeric(18, 2)
BigPK = BigInteger().with_variant(Integer, "sqlite")  # autoincrement works on both


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def new_id() -> str:
    return str(uuid.uuid4())


class Role:
    USER = "user"
    ADMIN = "admin"


class TransferStatus:
    PENDING = "PENDING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    REVERSED = "REVERSED"


class Direction:
    DEBIT = "DEBIT"
    CREDIT = "CREDIT"


FUNDING_ACCOUNT_NUMBER = "SYSTEM-FUNDING"
MERCHANT_ACCOUNT_NUMBER = "STORE-MERCHANT"  # receives order payments; owned by the admin user


class OrderStatus:
    PAID = "PAID"
    SHIPPED = "SHIPPED"
    DELIVERED = "DELIVERED"
    REFUNDED = "REFUNDED"


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    username: Mapped[str] = mapped_column(String(32), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(10), default=Role.USER)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Account(Base):
    __tablename__ = "accounts"
    __table_args__ = (
        # Only the internal funding account (source of simulated opening balances) may go negative.
        CheckConstraint("balance >= 0 OR is_system", name="ck_account_balance_non_negative"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    account_number: Mapped[str] = mapped_column(String(20), unique=True, index=True)
    owner_id: Mapped[Optional[str]] = mapped_column(ForeignKey("users.id"), index=True, nullable=True)
    currency: Mapped[str] = mapped_column(String(3))
    balance: Mapped[Decimal] = mapped_column(Money, default=Decimal("0.00"))
    is_system: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Transfer(Base):
    __tablename__ = "transfers"
    __table_args__ = (
        UniqueConstraint("requester_id", "idempotency_key", name="uq_transfer_idempotency"),
        CheckConstraint("amount > 0", name="ck_transfer_amount_positive"),
        CheckConstraint("source_account_id <> destination_account_id", name="ck_transfer_distinct_accounts"),
        Index("ix_transfers_created_at", "created_at"),
        Index("ix_transfers_source_created", "source_account_id", "created_at"),
        Index("ix_transfers_dest_created", "destination_account_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    reference: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(64))
    requester_id: Mapped[Optional[str]] = mapped_column(ForeignKey("users.id"), nullable=True)
    source_account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"))
    destination_account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"))
    amount: Mapped[Decimal] = mapped_column(Money)
    currency: Mapped[str] = mapped_column(String(3))
    description: Mapped[Optional[str]] = mapped_column(String(140), nullable=True)
    status: Mapped[str] = mapped_column(String(12), index=True, default=TransferStatus.PENDING)
    failure_reason: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)
    # A transfer can be reversed at most once (unique) -- posted history is never deleted.
    reversal_of_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("transfers.id"), unique=True, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    source: Mapped[Account] = relationship(foreign_keys=[source_account_id])
    destination: Mapped[Account] = relationship(foreign_keys=[destination_account_id])


class LedgerEntry(Base):
    """Immutable double-entry line. Every posted transfer has exactly one DEBIT and one CREDIT."""

    __tablename__ = "ledger_entries"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_entry_amount_positive"),
        CheckConstraint("direction IN ('DEBIT','CREDIT')", name="ck_entry_direction"),
        Index("ix_entries_account", "account_id", "id"),
    )

    id: Mapped[int] = mapped_column(BigPK, primary_key=True, autoincrement=True)
    transfer_id: Mapped[str] = mapped_column(ForeignKey("transfers.id"), index=True)
    account_id: Mapped[str] = mapped_column(ForeignKey("accounts.id"))
    direction: Mapped[str] = mapped_column(String(6))
    amount: Mapped[Decimal] = mapped_column(Money)
    balance_after: Mapped[Decimal] = mapped_column(Money)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class OutboxEvent(Base):
    """Transactional outbox: written in the same DB transaction as the transfer,
    published to Kafka afterwards by the publisher process (at-least-once)."""

    __tablename__ = "outbox_events"
    __table_args__ = (
        Index(
            "ix_outbox_unpublished",
            "seq",
            postgresql_where=text("published_at IS NULL"),
            sqlite_where=text("published_at IS NULL"),
        ),
    )

    seq: Mapped[int] = mapped_column(BigPK, primary_key=True, autoincrement=True)
    event_id: Mapped[str] = mapped_column(String(36), unique=True, default=new_id)
    event_type: Mapped[str] = mapped_column(String(40))
    key: Mapped[str] = mapped_column(String(64))
    payload: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    published_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class ProcessedEvent(Base):
    """Consumer-side deduplication: an event id is recorded in the same transaction as its effects."""

    __tablename__ = "processed_events"

    event_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    processed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DeadLetter(Base):
    """Events that repeatedly failed processing; isolated here for manual review."""

    __tablename__ = "dead_letters"

    id: Mapped[int] = mapped_column(BigPK, primary_key=True, autoincrement=True)
    event_id: Mapped[Optional[str]] = mapped_column(String(36), nullable=True)
    payload: Mapped[str] = mapped_column(Text)
    error: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    reviewed: Mapped[bool] = mapped_column(Boolean, default=False)


class AuditLog(Base):
    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_created_at", "created_at"),)

    id: Mapped[int] = mapped_column(BigPK, primary_key=True, autoincrement=True)
    actor: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(40))
    entity: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(16))
    detail: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class DailyStat(Base):
    """Read model maintained by the background consumer (reporting)."""

    __tablename__ = "daily_stats"

    day: Mapped[str] = mapped_column(String(10), primary_key=True)
    completed_count: Mapped[int] = mapped_column(Integer, default=0)
    failed_count: Mapped[int] = mapped_column(Integer, default=0)
    reversed_count: Mapped[int] = mapped_column(Integer, default=0)
    volume: Mapped[Decimal] = mapped_column(Money, default=Decimal("0.00"))
    orders_count: Mapped[int] = mapped_column(Integer, default=0)


class Product(Base):
    """Catalogue item. The DB itself forbids negative stock, so overselling is impossible even under a race."""

    __tablename__ = "products"
    __table_args__ = (
        CheckConstraint("price > 0", name="ck_product_price_positive"),
        CheckConstraint("stock >= 0", name="ck_product_stock_non_negative"),
        Index("ix_products_category", "category"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    sku: Mapped[str] = mapped_column(String(32), unique=True)
    name: Mapped[str] = mapped_column(String(120), index=True)
    description: Mapped[Optional[str]] = mapped_column(String(300), nullable=True)
    category: Mapped[str] = mapped_column(String(40))
    price: Mapped[Decimal] = mapped_column(Money)
    stock: Mapped[int] = mapped_column(Integer, default=0)
    emoji: Mapped[str] = mapped_column(String(8), default="\U0001F6D2")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class Order(Base):
    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key", name="uq_order_idempotency"),
        Index("ix_orders_user_created", "user_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=new_id)
    reference: Mapped[str] = mapped_column(String(24), unique=True, index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"))
    idempotency_key: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(12), index=True, default=OrderStatus.PAID)
    total: Mapped[Decimal] = mapped_column(Money)
    payment_transfer_id: Mapped[Optional[str]] = mapped_column(ForeignKey("transfers.id"), nullable=True)
    refund_transfer_id: Mapped[Optional[str]] = mapped_column(ForeignKey("transfers.id"), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    items: Mapped[list["OrderItem"]] = relationship(lazy="selectin", order_by="OrderItem.id")


class OrderItem(Base):
    """Snapshot of what was bought (name and unit price at purchase time)."""

    __tablename__ = "order_items"
    __table_args__ = (CheckConstraint("quantity > 0", name="ck_item_quantity_positive"),)

    id: Mapped[int] = mapped_column(BigPK, primary_key=True, autoincrement=True)
    order_id: Mapped[str] = mapped_column(ForeignKey("orders.id"), index=True)
    product_id: Mapped[str] = mapped_column(ForeignKey("products.id"))
    name: Mapped[str] = mapped_column(String(120))
    unit_price: Mapped[Decimal] = mapped_column(Money)
    quantity: Mapped[int] = mapped_column(Integer)


class FraudScore(Base):
    """AI risk score for one completed payment (plain transfer or the payment behind an order)."""

    __tablename__ = "fraud_scores"
    __table_args__ = (
        UniqueConstraint("transfer_id", name="uq_fraud_transfer"),
        Index("ix_fraud_flagged_status", "flagged", "status"),
        Index("ix_fraud_created", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigPK, primary_key=True, autoincrement=True)
    transfer_id: Mapped[str] = mapped_column(ForeignKey("transfers.id"))
    reference: Mapped[str] = mapped_column(String(24), index=True)
    order_reference: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    kind: Mapped[str] = mapped_column(String(10))  # transfer | order
    amount: Mapped[Decimal] = mapped_column(Money)
    risk: Mapped[float] = mapped_column(Float)
    p_classifier: Mapped[float] = mapped_column(Float)
    anomaly: Mapped[float] = mapped_column(Float)
    flagged: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(10), default="NONE")  # NONE | OPEN | CONFIRMED | DISMISSED
    reasons: Mapped[str] = mapped_column(Text, default="[]")
    features: Mapped[str] = mapped_column(Text, default="[]")  # model inputs, kept so reviewed cases can retrain the model
    model_version: Mapped[str] = mapped_column(String(24))
    reviewed_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    reviewed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AIModelRun(Base):
    """History of model training runs with their measured metrics."""

    __tablename__ = "ai_model_runs"

    id: Mapped[int] = mapped_column(BigPK, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(20), index=True)
    version: Mapped[str] = mapped_column(String(24))
    algorithms: Mapped[str] = mapped_column(String(300))
    details: Mapped[str] = mapped_column(Text)  # JSON: metrics + extras
    seconds: Mapped[float] = mapped_column(Float, default=0.0)
    trigger: Mapped[str] = mapped_column(String(20), default="startup")
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    trained_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
