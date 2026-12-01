"""AI features through the API and database (fraud alerts, assistant, recommendations, insights, forecast, demo data)."""
import pytest
from sqlalchemy import select

from app import ledger
from app.ai import service
from app.models import FraudScore

from .test_store import make_product, order


def _alerts(admin, status="OPEN"):
    r = admin.client.get(f"/api/ai/admin/fraud/alerts?status={status}", headers=admin.headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_models_are_ready(make_user):
    u = make_user()
    r = u.client.get("/api/ai/status", headers=u.headers).json()
    assert r["ready"] is True and all(r["models"].values())


def test_everything_requires_login(client):
    assert client.post("/api/ai/assistant", json={"message": "hi"}).status_code == 401
    assert client.get("/api/ai/insights").status_code == 401
    assert client.get("/api/ai/recommendations").status_code == 401


def test_admin_endpoints_are_admin_only(make_user):
    u = make_user()
    for method, path in [("get", "/api/ai/admin/overview"), ("get", "/api/ai/admin/fraud/alerts"), ("get", "/api/ai/admin/forecast"),
                         ("post", "/api/ai/admin/retrain"), ("post", "/api/ai/admin/demo-data"), ("post", "/api/ai/admin/fraud/simulate")]:
        assert getattr(u.client, method)(path, headers=u.headers).status_code == 403, path


# ----------------------------------------------------------------------------- fraud
def test_normal_payment_is_scored_but_not_flagged(make_user, admin, db):
    a, b = make_user(), make_user()
    ref = a.transfer(b.account, "100.00").json()["reference"]
    fs = db.scalar(select(FraudScore).where(FraudScore.reference == ref))
    assert fs is not None and fs.flagged is False and fs.status == "NONE" and fs.risk < 0.5
    assert _alerts(admin) == []


def test_account_drain_is_flagged_with_reasons(make_user, admin):
    a, b = make_user(), make_user()
    r = a.transfer(b.account, "9300.00")  # 93% of the balance to a brand-new account
    assert r.status_code == 201  # detection never blocks the payment itself
    alerts = _alerts(admin)
    assert len(alerts) == 1 and alerts[0]["user"] == a.username and alerts[0]["status"] == "OPEN"
    assert alerts[0]["risk"] >= 0.7 and any("balance" in x.lower() for x in alerts[0]["reasons"])


def test_order_payments_are_scored_as_orders(make_user, admin, db):
    u = make_user()
    p = make_product(admin, price="200.00", stock=10)
    ref = order(u, [(p["id"], 1)]).json()["reference"]
    fs = db.scalar(select(FraudScore).where(FraudScore.order_reference == ref))
    assert fs is not None and fs.kind == "order" and fs.flagged is False


def test_review_dismiss_and_confirm_with_reversal(make_user, admin):
    a, b, c = make_user(), make_user(), make_user()
    a.transfer(b.account, "9300.00")
    c.transfer(b.account, "9300.00")
    first, second = _alerts(admin)
    review = lambda i, **kw: admin.client.post(f"/api/ai/admin/fraud/alerts/{i}/review", json=kw, headers=admin.headers)  # noqa: E731

    assert review(first["id"], decision="DISMISS").json()["status"] == "DISMISSED"
    assert review(first["id"], decision="DISMISS").status_code == 409  # already reviewed

    r = review(second["id"], decision="CONFIRM", reverse=True).json()
    assert r["status"] == "CONFIRMED" and r["reversal"] is not None and r["reversal_error"] is None
    victim = a if second["user"] == a.username else c
    assert victim.balance() == "10000.00"  # the money came back
    assert admin.client.get("/api/admin/reconciliation", headers=admin.headers).json()["ok"] is True
    assert _alerts(admin) == [] and len(_alerts(admin, "CONFIRMED")) == 1


def test_users_cannot_review_alerts(make_user, admin):
    a, b = make_user(), make_user()
    a.transfer(b.account, "9300.00")
    i = _alerts(admin)[0]["id"]
    assert a.client.post(f"/api/ai/admin/fraud/alerts/{i}/review", json={"decision": "DISMISS"}, headers=a.headers).status_code == 403


def test_reviewed_alerts_become_training_data(make_user, admin):
    a, b = make_user(), make_user()
    a.transfer(b.account, "9300.00")
    admin.client.post(f"/api/ai/admin/fraud/alerts/{_alerts(admin)[0]['id']}/review", json={"decision": "CONFIRM"}, headers=admin.headers)
    r = admin.client.post("/api/ai/admin/retrain", json={"model": "fraud"}, headers=admin.headers)
    assert r.status_code == 200 and r.json()["fraud"]["metrics"]["feedback_samples"] >= 1


def test_what_if_scorer(make_user, admin):
    drain = {"amount": 9500, "user_avg": 600, "hour": 2, "is_new_recipient": True, "recipient_age_hours": 2, "balance_before": 10000}
    normal = {"amount": 450, "user_avg": 600, "hour": 15, "is_new_recipient": False, "recipient_age_hours": 3000, "balance_before": 10000}
    assert admin.client.post("/api/ai/admin/fraud/simulate", json=drain, headers=admin.headers).json()["flagged"] is True
    ok = admin.client.post("/api/ai/admin/fraud/simulate", json=normal, headers=admin.headers).json()
    assert ok["flagged"] is False and ok["risk"] < 0.3


def test_ai_failure_never_breaks_a_payment(make_user, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("model exploded")

    monkeypatch.setattr(service, "score_payment", boom)
    a, b = make_user(), make_user()
    r = a.transfer(b.account, "50.00")
    assert r.status_code == 201 and a.balance() == "9950.00"


# ----------------------------------------------------------------------------- assistant
def _ask(user, text):
    r = user.client.post("/api/ai/assistant", json={"message": text}, headers=user.headers)
    assert r.status_code == 200, r.text
    return r.json()


def test_assistant_answers_with_the_users_own_data(make_user):
    a, b = make_user(), make_user()
    a.transfer(b.account, "250.00")
    bal = _ask(a, "what is my balance?")
    assert bal["intent"] == "check_balance" and "9,750.00" in bal["reply"] and b.account not in bal["reply"]
    hist = _ask(a, "show my recent transactions")
    assert hist["intent"] == "recent_transactions" and "250.00" in hist["reply"]


def test_assistant_cannot_read_other_users_orders(make_user, admin):
    a, b = make_user(), make_user()
    p = make_product(admin)
    ref = order(a, [(p["id"], 1)]).json()["reference"]
    assert ref in _ask(a, f"status of my order {ref}")["reply"]
    assert "couldn't find" in _ask(b, f"status of my order {ref}")["reply"]


def test_assistant_search_and_off_topic(make_user):
    u = make_user()
    found = _ask(u, "do you have milk?")
    assert found["intent"] == "search_product" and any("Milk" in i["name"] for i in found["items"])
    off = _ask(u, "what is the weather today")
    assert off["intent"] == "unknown" and off["suggestions"]


def test_assistant_input_is_validated(make_user):
    u = make_user()
    assert u.client.post("/api/ai/assistant", json={"message": ""}, headers=u.headers).status_code == 422
    assert u.client.post("/api/ai/assistant", json={"message": "x" * 301}, headers=u.headers).status_code == 422


# ----------------------------------------------------------------------------- recommendations & insights
def test_recommendations_exclude_what_you_already_own(make_user, admin, client):
    u = make_user()
    products = {p["sku"]: p for p in client.get("/api/store/products?limit=200").json()}
    earbuds = products["ELE-002"]
    assert order(u, [(earbuds["id"], 1)]).status_code == 201
    r = u.client.get("/api/ai/recommendations?limit=6", headers=u.headers).json()
    skus = [i["sku"] for i in r["items"]]
    assert skus and "ELE-002" not in skus and all(i["stock"] > 0 for i in r["items"])
    assert all(i["reason"] for i in r["items"])


def test_cart_based_and_similar_recommendations(make_user, client):
    u = make_user()
    products = {p["sku"]: p for p in client.get("/api/store/products?limit=200").json()}
    r = u.client.get(f"/api/ai/recommendations?cart={products['GRO-001']['id']}", headers=u.headers).json()
    assert r["items"] and all(i["sku"] != "GRO-001" for i in r["items"])
    assert "Frequently bought" in r["items"][0]["reason"]
    sim = client.get(f"/api/ai/similar/{products['DAI-001']['id']}").json()
    assert sim["items"] and all(i["sku"] != "DAI-001" for i in sim["items"])
    assert client.get("/api/ai/similar/nope").status_code == 404


def test_insights_empty_then_populated(make_user, admin):
    u = make_user()
    assert u.client.get("/api/ai/insights", headers=u.headers).json()["has_data"] is False
    p = make_product(admin, price="500.00", stock=20)
    order(u, [(p["id"], 2)])
    d = u.client.get("/api/ai/insights", headers=u.headers).json()
    assert d["has_data"] is True and d["persona"]["persona"] and len(d["months"]) == 6
    assert d["this_month"] == 1000.0 and d["tips"]


# ----------------------------------------------------------------------------- forecast, models, demo data
def test_forecast_endpoints(admin):
    r = admin.client.get("/api/ai/admin/forecast", headers=admin.headers).json()
    assert len(r["products"]) >= 24 and r["metrics"]["model"]["wape"] < r["metrics"]["baseline_seasonal_naive"]["wape"]
    assert {p["stock_level"] for p in r["products"]} <= {"CRITICAL", "LOW", "OK", "OVERSTOCK"}
    one = admin.client.get(f"/api/ai/admin/forecast/{r['products'][0]['id']}", headers=admin.headers).json()
    assert len(one["history"]) == 30 and len(one["forecast"]) == 14


def test_overview_lists_every_model_with_metrics(admin):
    o = admin.client.get("/api/ai/admin/overview", headers=admin.headers).json()
    assert {m["name"] for m in o["models"]} == set(service.MODEL_NAMES) and all(m["loaded"] and m["metrics"] for m in o["models"])


def test_retrain_unknown_model_is_rejected(admin):
    assert admin.client.post("/api/ai/admin/retrain", json={"model": "nope"}, headers=admin.headers).status_code == 422


def test_demo_data_keeps_the_ledger_consistent(admin, db):
    r = admin.client.post("/api/ai/admin/demo-data?users=5", headers=admin.headers)
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["demo_users"] == 5 and d["orders"] > 10 and d["scored_history"] > 10 and d["live_fraud_scenarios"]
    assert admin.client.get("/api/admin/reconciliation", headers=admin.headers).json()["ok"] is True
    assert len(_alerts(admin)) >= 1                                  # the live fraud scenarios were caught
    ov = admin.client.get("/api/ai/admin/overview", headers=admin.headers).json()["fraud"]
    assert ov["scored"] > 20 and sum(ov["histogram"]) == ov["scored"]
    demo1 = admin.client.post("/api/auth/login", json={"username": "demo01", "password": "Demo@12345"})
    assert demo1.status_code == 200
    ins = admin.client.get("/api/ai/insights", headers={"Authorization": f"Bearer {demo1.json()['access_token']}"}).json()
    assert ins["has_data"] and ins["active_months"] >= 3             # months of history exist, so the trend is meaningful


_ = (ledger, pytest)
