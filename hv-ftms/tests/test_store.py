import json
import uuid
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal

from sqlalchemy import select

from app import ledger, store, worker
from app.database import SessionLocal
from app.models import DailyStat, OutboxEvent, Product, User

MERCHANT = "STORE-MERCHANT"


def make_product(admin, price="100.00", stock=10, **extra):
    body = {"sku": "T" + uuid.uuid4().hex[:10], "name": "Test item", "category": "Test", "price": price, "stock": stock, **extra}
    r = admin.client.post("/api/store/products", json=body, headers=admin.headers)
    assert r.status_code == 201, r.text
    return r.json()


def order(user, items, key=None, source=None):
    return user.client.post(
        "/api/store/orders",
        json={"source_account": source or user.account, "items": [{"product_id": p, "quantity": q} for p, q in items]},
        headers={**user.headers, "Idempotency-Key": key or uuid.uuid4().hex},
    )


def stock_of(db, pid):
    return db.scalar(select(Product.stock).where(Product.id == pid))


def test_catalogue_is_public_and_searchable(client):
    everything = client.get("/api/store/products?limit=200")
    assert everything.status_code == 200 and len(everything.json()) >= 24
    dairy = client.get("/api/store/products?category=Dairy").json()
    assert dairy and all(p["category"] == "Dairy" for p in dairy)
    assert any("Basmati" in p["name"] for p in client.get("/api/store/products?q=rice").json())
    assert "Groceries" in client.get("/api/store/categories").json()


def test_checkout_reserves_stock_and_pays_merchant(make_user, admin, db):
    u = make_user()
    p = make_product(admin, price="100.00", stock=10)
    before = Decimal(admin.balance(MERCHANT))

    r = order(u, [(p["id"], 3)])
    assert r.status_code == 201, r.text
    o = r.json()
    assert o["status"] == "PAID" and o["total"] == "300.00" and o["payment_reference"].startswith("TXN-")
    assert o["items"][0]["quantity"] == 3 and o["items"][0]["unit_price"] == "100.00"
    assert stock_of(db, p["id"]) == 7
    assert u.balance() == "9700.00"
    assert Decimal(admin.balance(MERCHANT)) == before + Decimal("300.00")
    assert ledger.reconcile(db)["ok"]

    # visibility: owner and admin yes, strangers no
    assert u.client.get(f"/api/store/orders/{o['reference']}", headers=u.headers).status_code == 200
    stranger = make_user()
    assert stranger.client.get(f"/api/store/orders/{o['reference']}", headers=stranger.headers).status_code == 404
    assert admin.client.get(f"/api/store/orders/{o['reference']}", headers=admin.headers).json()["customer"] == u.username


def test_out_of_stock_changes_nothing(make_user, admin, db):
    u = make_user()
    p = make_product(admin, stock=2)
    r = order(u, [(p["id"], 3)])
    assert r.status_code == 409 and r.json()["code"] == "out_of_stock"
    assert stock_of(db, p["id"]) == 2
    assert u.balance() == "10000.00"
    assert u.client.get("/api/store/orders", headers=u.headers).json()["total"] == 0


def test_payment_failure_rolls_back_the_stock_reservation(make_user, admin, db):
    u = make_user()
    p = make_product(admin, price="6000.00", stock=5)
    r = order(u, [(p["id"], 2)])  # 12000 > 10000 balance
    assert r.status_code == 422 and r.json()["code"] == "insufficient_funds"
    assert stock_of(db, p["id"]) == 5
    assert u.balance() == "10000.00"
    assert u.client.get("/api/store/orders", headers=u.headers).json()["total"] == 0
    assert ledger.reconcile(db)["ok"]


def test_cannot_pay_from_someone_elses_account(make_user, admin, db):
    a, b = make_user(), make_user()
    p = make_product(admin)
    assert order(a, [(p["id"], 1)], source=b.account).status_code == 403
    assert stock_of(db, p["id"]) == 10 and b.balance() == "10000.00"


def test_idempotent_checkout_charges_once(make_user, admin, db):
    u = make_user()
    p = make_product(admin, price="50.00", stock=10)
    key = uuid.uuid4().hex
    first, second = order(u, [(p["id"], 2)], key=key), order(u, [(p["id"], 2)], key=key)
    assert first.status_code == 201 and second.status_code == 200
    assert second.json()["reference"] == first.json()["reference"] and second.json()["idempotent_replay"] is True
    assert stock_of(db, p["id"]) == 8 and u.balance() == "9900.00"
    assert order(u, [(p["id"], 3)], key=key).status_code == 409  # same key, different cart
    body = {"source_account": u.account, "items": [{"product_id": p["id"], "quantity": 1}]}
    assert u.client.post("/api/store/orders", json=body, headers=u.headers).status_code == 422  # key required


def test_last_units_are_never_oversold_under_concurrency(make_user, admin, db):
    """12 buyers race for 5 units: exactly 5 orders succeed and stock ends at exactly 0."""
    p = make_product(admin, price="10.00", stock=5)
    buyers = [make_user() for _ in range(12)]
    before = Decimal(admin.balance(MERCHANT))

    def buy(u):
        with SessionLocal() as s:
            user = s.scalar(select(User).where(User.username == u.username))
            try:
                o, _ = store.checkout(s, user=user, source_number=u.account, items={p["id"]: 1}, idempotency_key=uuid.uuid4().hex)
                return o.status
            except ledger.LedgerError as exc:
                return exc.code

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(buy, buyers))
    assert results.count("PAID") == 5, results
    assert results.count("out_of_stock") == 7, results
    assert stock_of(db, p["id"]) == 0
    assert Decimal(admin.balance(MERCHANT)) == before + Decimal("50.00")
    assert sum(1 for u in buyers if u.balance() == "9990.00") == 5  # only winners were charged
    assert ledger.reconcile(db)["ok"]


def test_refund_restocks_and_reverses_payment(make_user, admin, db):
    u = make_user()
    p = make_product(admin, price="200.00", stock=10)
    o = order(u, [(p["id"], 2)]).json()
    # the payment itself can only be undone through the order
    blocked = admin.client.post(f"/api/transfers/{o['payment_reference']}/reverse", json={}, headers=admin.headers)
    assert blocked.status_code == 409

    assert u.client.post(f"/api/store/orders/{o['reference']}/refund", json={}, headers=u.headers).status_code == 403
    r = admin.client.post(f"/api/store/orders/{o['reference']}/refund", json={"reason": "damaged"}, headers=admin.headers)
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "REFUNDED" and r.json()["refund_reference"].startswith("TXN-")
    assert stock_of(db, p["id"]) == 10 and u.balance() == "10000.00"
    assert admin.client.post(f"/api/store/orders/{o['reference']}/refund", json={}, headers=admin.headers).status_code == 409
    assert ledger.reconcile(db)["ok"]


def test_fulfilment_flow_and_refund_rules(make_user, admin):
    u = make_user()
    p = make_product(admin)
    ref = order(u, [(p["id"], 1)]).json()["reference"]
    status = lambda s: admin.client.post(f"/api/store/orders/{ref}/status", json={"status": s}, headers=admin.headers)  # noqa: E731
    assert status("DELIVERED").status_code == 409  # cannot skip SHIPPED
    assert status("SHIPPED").json()["status"] == "SHIPPED"
    assert status("DELIVERED").json()["status"] == "DELIVERED"
    assert status("SHIPPED").status_code == 409
    assert admin.client.post(f"/api/store/orders/{ref}/refund", json={}, headers=admin.headers).status_code == 409  # delivered
    assert u.client.post(f"/api/store/orders/{ref}/status", json={"status": "SHIPPED"}, headers=u.headers).status_code == 403

    ref2 = order(u, [(p["id"], 1)]).json()["reference"]
    admin.client.post(f"/api/store/orders/{ref2}/status", json={"status": "SHIPPED"}, headers=admin.headers)
    assert admin.client.post(f"/api/store/orders/{ref2}/refund", json={}, headers=admin.headers).json()["status"] == "REFUNDED"


def test_admin_product_management(make_user, admin, client, db):
    u = make_user()
    body = {"sku": "DUP-1", "name": "Dup", "category": "Test", "price": "10.00", "stock": 1}
    assert u.client.post("/api/store/products", json=body, headers=u.headers).status_code == 403
    p = admin.client.post("/api/store/products", json=body, headers=admin.headers).json()
    assert admin.client.post("/api/store/products", json=body, headers=admin.headers).status_code == 409

    patch = lambda **kw: admin.client.patch(f"/api/store/products/{p['id']}", json=kw, headers=admin.headers)  # noqa: E731
    assert patch(add_stock=100).json()["stock"] == 101
    assert patch(stock=7, add_stock=5).status_code == 422
    assert patch(price="0").status_code == 422
    assert patch(price="12.50").json()["price"] == "12.50"
    assert admin.client.patch("/api/store/products/nope", json={"stock": 1}, headers=admin.headers).status_code == 404
    assert u.client.patch(f"/api/store/products/{p['id']}", json={"stock": 1}, headers=u.headers).status_code == 403

    assert patch(is_active=False).json()["is_active"] is False
    assert all(x["id"] != p["id"] for x in client.get("/api/store/products?limit=200").json())
    assert order(u, [(p["id"], 1)]).status_code == 404  # hidden products cannot be bought


def test_orders_listing_pagination_and_filters(make_user, admin):
    a, b = make_user(), make_user()
    p = make_product(admin, price="10.00", stock=50)
    refs = [order(a, [(p["id"], 1)]).json()["reference"] for _ in range(3)]
    admin.client.post(f"/api/store/orders/{refs[0]}/status", json={"status": "SHIPPED"}, headers=admin.headers)

    mine = a.client.get("/api/store/orders?limit=2", headers=a.headers).json()
    assert mine["total"] == 3 and len(mine["items"]) == 2
    assert b.client.get("/api/store/orders", headers=b.headers).json()["total"] == 0
    shipped = a.client.get("/api/store/orders?status=SHIPPED", headers=a.headers).json()
    assert shipped["total"] == 1 and shipped["items"][0]["reference"] == refs[0]
    assert a.client.get("/api/store/orders?status=NOPE", headers=a.headers).status_code == 422
    assert admin.client.get("/api/store/orders", headers=admin.headers).json()["total"] >= 3


def test_order_events_feed_reporting_and_dashboard(make_user, admin, db):
    u = make_user()
    p = make_product(admin)
    order(u, [(p["id"], 1)])
    events = [json.loads(e.payload) for e in db.scalars(select(OutboxEvent))]
    paid = [e for e in events if e["type"] == "order.paid"]
    assert len(paid) == 1
    assert worker.process_event(db, paid[0]) == "processed"
    assert worker.process_event(db, paid[0]) == "duplicate"
    assert db.scalars(select(DailyStat)).one().orders_count == 1

    m = admin.client.get("/api/admin/metrics", headers=admin.headers).json()
    assert m["orders_by_status"]["PAID"] == 1 and "low_stock_products" in m
