import time
from typing import Optional

from fastapi import APIRouter, BackgroundTasks, Depends, Header, Query, Response
from sqlalchemy import distinct, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import ledger, store
from ..ai import service as ai_service
from ..config import get_settings
from ..database import get_db
from ..models import Order, OrderStatus, Product, Role, Transfer, User
from ..schemas import (
    OrderIn,
    OrderOut,
    OrderPage,
    OrderStatusIn,
    ProductIn,
    ProductOut,
    ProductPatch,
    ReverseIn,
    order_to_out,
)
from ..security import get_current_user, require_admin

router = APIRouter(prefix="/api/store", tags=["store"])

# Tiny in-process cache for the public catalogue (a few seconds). It removes most read load from the
# database during traffic peaks. Checkout never trusts it: stock and price are re-checked under row locks.
_cache: dict = {}


def _clear_cache() -> None:
    _cache.clear()


# --------------------------------------------------------------------------- catalogue (public)
@router.get("/products", response_model=list[ProductOut])
def list_products(
    q: Optional[str] = Query(None, max_length=60),
    category: Optional[str] = Query(None, max_length=40),
    limit: int = Query(60, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    key = (q, category, limit, offset)
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < get_settings().product_cache_seconds:
        return hit[1]
    stmt = select(Product).where(Product.is_active.is_(True)).order_by(Product.category, Product.name).limit(limit).offset(offset)
    if q:
        stmt = stmt.where(Product.name.ilike("%" + q.replace("%", "").replace("_", "") + "%"))
    if category:
        stmt = stmt.where(Product.category == category)
    data = [ProductOut.model_validate(p) for p in db.scalars(stmt)]
    if len(_cache) > 500:
        _cache.clear()
    _cache[key] = (time.monotonic(), data)
    return data


@router.get("/categories", response_model=list[str])
def categories(db: Session = Depends(get_db)):
    return list(db.scalars(select(distinct(Product.category)).where(Product.is_active.is_(True)).order_by(Product.category)))


# --------------------------------------------------------------------------- catalogue (admin)
@router.get("/admin/products", response_model=list[ProductOut], dependencies=[Depends(require_admin)])
def admin_products(
    q: Optional[str] = Query(None, max_length=60),
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    stmt = select(Product).order_by(Product.category, Product.name).limit(limit).offset(offset)
    if q:
        stmt = stmt.where(Product.name.ilike("%" + q.replace("%", "").replace("_", "") + "%"))
    return db.scalars(stmt).all()


@router.post("/products", response_model=ProductOut, status_code=201)
def create_product(body: ProductIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    p = Product(**body.model_dump())
    db.add(p)
    try:
        ledger.audit(db, admin.username, "product.create", body.sku, "success")
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ledger.Conflict("A product with this SKU already exists")
    _clear_cache()
    return p


@router.patch("/products/{product_id}", response_model=ProductOut)
def update_product(product_id: str, body: ProductPatch, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    values = body.model_dump(exclude_unset=True, exclude={"add_stock"})
    if body.add_stock is not None:
        if "stock" in values:
            raise ledger.InvalidTransfer("Send either stock or add_stock, not both")
        values["stock"] = Product.stock + body.add_stock  # atomic: safe while customers are buying
    if not values:
        raise ledger.InvalidTransfer("Nothing to update")
    res = db.execute(update(Product).where(Product.id == product_id).values(**values).execution_options(synchronize_session=False))
    if res.rowcount != 1:
        db.rollback()
        raise ledger.NotFound("Product not found")
    ledger.audit(db, admin.username, "product.update", product_id, "success", ",".join(sorted(k for k in values)))
    db.commit()
    _clear_cache()
    return db.get(Product, product_id, populate_existing=True)


# --------------------------------------------------------------------------- orders
def _refs(db: Session, orders: list[Order]) -> dict[str, str]:
    ids = {i for o in orders for i in (o.payment_transfer_id, o.refund_transfer_id) if i}
    if not ids:
        return {}
    return dict(db.execute(select(Transfer.id, Transfer.reference).where(Transfer.id.in_(ids))).all())


def _names(db: Session, orders: list[Order]) -> dict[str, str]:
    ids = {o.user_id for o in orders}
    return dict(db.execute(select(User.id, User.username).where(User.id.in_(ids))).all()) if ids else {}


@router.post("/orders", response_model=OrderOut, status_code=201)
def place_order(
    body: OrderIn,
    response: Response,
    background: BackgroundTasks,
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=8, max_length=64, pattern=r"^[A-Za-z0-9._:-]+$"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Checkout: reserves stock and pays from `source_account` in one transaction.
    201 placed · 200 replay of an identical earlier request · 409 out of stock · 422 payment failed."""
    items: dict[str, int] = {}
    for it in body.items:
        items[it.product_id] = items.get(it.product_id, 0) + it.quantity
    if any(q > 50 for q in items.values()):
        raise ledger.InvalidTransfer("At most 50 units of one product per order")
    order, replay = store.checkout(db, user=user, source_number=body.source_account, items=items, idempotency_key=idempotency_key)
    if replay:
        response.status_code = 200
    else:
        background.add_task(ai_service.score_in_background, order.payment_transfer_id)
    return order_to_out(order, _refs(db, [order]), customer=user.username, replay=replay)


@router.get("/orders", response_model=OrderPage)
def list_orders(
    status: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    base = select(Order)
    if user.role != Role.ADMIN:
        base = base.where(Order.user_id == user.id)
    if status:
        if status.upper() not in {OrderStatus.PAID, OrderStatus.SHIPPED, OrderStatus.DELIVERED, OrderStatus.REFUNDED}:
            raise ledger.InvalidTransfer("Unknown order status")
        base = base.where(Order.status == status.upper())
    total = db.scalar(select(func.count()).select_from(base.subquery()))
    rows = db.scalars(base.order_by(Order.created_at.desc(), Order.id).limit(limit).offset(offset)).all()
    refs, names = _refs(db, rows), _names(db, rows)
    return OrderPage(items=[order_to_out(o, refs, customer=names.get(o.user_id)) for o in rows], total=total, limit=limit, offset=offset)


def _get_visible_order(db: Session, reference: str, user: User) -> Order:
    order = db.scalar(select(Order).where(Order.reference == reference.upper()))
    if order is None or (user.role != Role.ADMIN and order.user_id != user.id):
        raise ledger.NotFound("Order not found")  # same answer for "missing" and "not yours"
    return order


@router.get("/orders/{reference}", response_model=OrderOut)
def get_order(reference: str, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    order = _get_visible_order(db, reference, user)
    return order_to_out(order, _refs(db, [order]), customer=_names(db, [order]).get(order.user_id))


@router.post("/orders/{reference}/status", response_model=OrderOut)
def set_status(reference: str, body: OrderStatusIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    order = store.advance_order(db, reference.upper(), body.status, admin)
    return order_to_out(order, _refs(db, [order]), customer=_names(db, [order]).get(order.user_id))


@router.post("/orders/{reference}/refund", response_model=OrderOut)
def refund(reference: str, body: ReverseIn | None = None, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Admin: restock + reverse the payment in the ledger (history is kept, nothing deleted)."""
    try:
        order = store.refund_order(db, reference.upper(), admin, body.reason if body else None)
    except ledger.LedgerError as exc:
        db.rollback()
        ledger.audit(db, admin.username, "order.refund", reference.upper(), "denied", exc.message)
        db.commit()
        raise
    _clear_cache()
    return order_to_out(order, _refs(db, [order]), customer=_names(db, [order]).get(order.user_id))
