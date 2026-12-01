from datetime import datetime
from decimal import Decimal
from typing import Annotated, Optional

from pydantic import BaseModel, ConfigDict, Field

from .models import Order, Product, Transfer

Money = Annotated[Decimal, Field(gt=0, max_digits=14, decimal_places=2)]


class RegisterIn(BaseModel):
    username: str = Field(min_length=3, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    password: str = Field(min_length=8, max_length=72)


class LoginIn(BaseModel):
    username: str = Field(max_length=32)
    password: str = Field(max_length=72)


class TokenOut(BaseModel):
    access_token: str
    token_type: str = "bearer"
    username: str
    role: str


class UserOut(BaseModel):
    username: str
    role: str


class AccountOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    account_number: str
    currency: str
    balance: Decimal
    created_at: datetime


class TransferIn(BaseModel):
    source_account: str = Field(min_length=3, max_length=20)
    destination_account: str = Field(min_length=3, max_length=20)
    amount: Money
    currency: Optional[str] = Field(default=None, min_length=3, max_length=3)
    description: Optional[str] = Field(default=None, max_length=140)


class TransferOut(BaseModel):
    reference: str
    status: str
    source_account: str
    destination_account: str
    amount: Decimal
    currency: str
    description: Optional[str]
    failure_reason: Optional[str]
    reversal_of: Optional[str] = None
    idempotent_replay: bool = False
    created_at: datetime
    completed_at: Optional[datetime]


class TransferPage(BaseModel):
    items: list[TransferOut]
    total: int
    limit: int
    offset: int


class LedgerEntryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    transfer_id: str
    direction: str
    amount: Decimal
    balance_after: Decimal
    created_at: datetime


class ReverseIn(BaseModel):
    reason: Optional[str] = Field(default=None, max_length=140)


def transfer_to_out(t: Transfer, replay: bool = False, reversal_of_ref: Optional[str] = None) -> TransferOut:
    return TransferOut(
        reference=t.reference,
        status=t.status,
        source_account=t.source.account_number,
        destination_account=t.destination.account_number,
        amount=t.amount,
        currency=t.currency,
        description=t.description,
        failure_reason=t.failure_reason,
        reversal_of=reversal_of_ref,
        idempotent_replay=replay,
        created_at=t.created_at,
        completed_at=t.completed_at,
    )



# ----------------------------------------------------------------------------- store
class ProductOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    sku: str
    name: str
    description: Optional[str]
    category: str
    price: Decimal
    stock: int
    emoji: str
    is_active: bool


class ProductIn(BaseModel):
    sku: str = Field(min_length=2, max_length=32, pattern=r"^[A-Za-z0-9_.-]+$")
    name: str = Field(min_length=2, max_length=120)
    description: Optional[str] = Field(default=None, max_length=300)
    category: str = Field(min_length=2, max_length=40)
    price: Money
    stock: int = Field(default=0, ge=0, le=10_000_000)
    emoji: str = Field(default="\U0001F6D2", min_length=1, max_length=8)


class ProductPatch(BaseModel):
    name: Optional[str] = Field(default=None, min_length=2, max_length=120)
    description: Optional[str] = Field(default=None, max_length=300)
    price: Optional[Money] = None
    stock: Optional[int] = Field(default=None, ge=0, le=10_000_000, description="set absolute stock")
    add_stock: Optional[int] = Field(default=None, ge=1, le=10_000_000, description="atomically add units")
    is_active: Optional[bool] = None


class OrderItemIn(BaseModel):
    product_id: str = Field(min_length=1, max_length=36)
    quantity: int = Field(ge=1, le=50)


class OrderIn(BaseModel):
    source_account: str = Field(min_length=3, max_length=20)
    items: list[OrderItemIn] = Field(min_length=1, max_length=50)


class OrderItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    product_id: str
    name: str
    unit_price: Decimal
    quantity: int


class OrderOut(BaseModel):
    reference: str
    status: str
    total: Decimal
    items: list[OrderItemOut]
    customer: Optional[str] = None
    payment_reference: Optional[str] = None
    refund_reference: Optional[str] = None
    idempotent_replay: bool = False
    created_at: datetime


class OrderPage(BaseModel):
    items: list[OrderOut]
    total: int
    limit: int
    offset: int


class OrderStatusIn(BaseModel):
    status: str = Field(pattern="^(SHIPPED|DELIVERED)$")


def order_to_out(o: Order, refs: dict[str, str], customer: Optional[str] = None, replay: bool = False) -> OrderOut:
    return OrderOut(
        reference=o.reference,
        status=o.status,
        total=o.total,
        items=[OrderItemOut.model_validate(i) for i in o.items],
        customer=customer,
        payment_reference=refs.get(o.payment_transfer_id or ""),
        refund_reference=refs.get(o.refund_transfer_id or ""),
        idempotent_replay=replay,
        created_at=o.created_at,
    )


_ = Product  # model re-exported for convenience
