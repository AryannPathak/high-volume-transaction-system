import uuid

from sqlalchemy import select

from app.models import LedgerEntry, Transfer


def test_successful_transfer_posts_balanced_entries(make_user, db):
    a, b = make_user(), make_user()
    r = a.transfer(b.account, "250.50")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["status"] == "COMPLETED" and body["reference"].startswith("TXN-")
    assert a.balance() == "9749.50" and b.balance() == "10250.50"

    t = db.scalar(select(Transfer).where(Transfer.reference == body["reference"]))
    entries = db.scalars(select(LedgerEntry).where(LedgerEntry.transfer_id == t.id)).all()
    assert sorted(e.direction for e in entries) == ["CREDIT", "DEBIT"]
    assert len({e.amount for e in entries}) == 1


def test_insufficient_funds_is_recorded_as_failed(make_user):
    a, b = make_user(), make_user()
    r = a.transfer(b.account, "10000.01")
    assert r.status_code == 422
    assert r.json()["status"] == "FAILED" and r.json()["failure_reason"] == "Insufficient funds"
    assert a.balance() == "10000.00" and b.balance() == "10000.00"
    hist = a.client.get("/api/transfers?status=FAILED", headers=a.headers).json()
    assert hist["total"] == 1


def test_validation_errors(make_user):
    a, b = make_user(), make_user()
    assert a.transfer(b.account, "-5").status_code == 422
    assert a.transfer(b.account, "0").status_code == 422
    assert a.transfer(b.account, "1.234").status_code == 422  # more than 2 decimals
    assert a.transfer(b.account, "10", currency="USD").status_code == 422
    assert a.transfer(a.account, "10").status_code == 422  # same account
    assert a.transfer("ACC0000000000", "10").status_code == 404
    assert a.balance() == "10000.00"


def test_cannot_spend_from_someone_elses_account(make_user):
    a, b, c = make_user(), make_user(), make_user()
    r = a.transfer(c.account, "10", source=b.account)
    assert r.status_code == 403
    assert b.balance() == "10000.00"


def test_missing_or_bad_idempotency_key(make_user, client):
    a, b = make_user(), make_user()
    body = {"source_account": a.account, "destination_account": b.account, "amount": "1.00"}
    assert client.post("/api/transfers", json=body, headers=a.headers).status_code == 422
    assert client.post("/api/transfers", json=body, headers={**a.headers, "Idempotency-Key": "x"}).status_code == 422


def test_idempotent_retry_posts_once(make_user, db):
    a, b = make_user(), make_user()
    key = uuid.uuid4().hex
    first = a.transfer(b.account, "100.00", key=key)
    second = a.transfer(b.account, "100.00", key=key)
    third = a.transfer(b.account, "100.00", key=key)
    assert first.status_code == 201 and second.status_code == 200 and third.status_code == 200
    assert second.json()["reference"] == first.json()["reference"]
    assert second.json()["idempotent_replay"] is True
    assert a.balance() == "9900.00" and b.balance() == "10100.00"
    assert len(db.scalars(select(Transfer).where(Transfer.idempotency_key == key)).all()) == 1


def test_idempotency_key_reuse_with_different_payload(make_user):
    a, b = make_user(), make_user()
    key = uuid.uuid4().hex
    assert a.transfer(b.account, "10.00", key=key).status_code == 201
    r = a.transfer(b.account, "11.00", key=key)
    assert r.status_code == 409
    assert a.balance() == "9990.00"


def test_search_filters_and_isolation(make_user):
    a, b, c = make_user(), make_user(), make_user()
    t1 = a.transfer(b.account, "5.00").json()
    a.transfer(c.account, "6.00")
    by_ref = a.client.get(f"/api/transfers?reference={t1['reference']}", headers=a.headers).json()
    assert by_ref["total"] == 1
    by_acct = a.client.get(f"/api/transfers?account={c.account}", headers=a.headers).json()
    assert by_acct["total"] == 1 and by_acct["items"][0]["amount"] == "6.00"
    # b only sees transfers that involve b
    assert b.client.get("/api/transfers", headers=b.headers).json()["total"] == 2  # opening balance + t1
    assert b.client.get(f"/api/transfers/{t1['reference']}", headers=b.headers).status_code == 200
    stranger_view = c.client.get(f"/api/transfers/{t1['reference']}", headers=c.headers)
    assert stranger_view.status_code == 404
    future = a.client.get("/api/transfers?date_from=2999-01-01", headers=a.headers).json()
    assert future["total"] == 0


def test_account_ledger_view_is_private(make_user):
    a, b = make_user(), make_user()
    a.transfer(b.account, "1.00")
    assert len(a.client.get(f"/api/accounts/{a.account}/ledger", headers=a.headers).json()) == 2
    assert a.client.get(f"/api/accounts/{b.account}/ledger", headers=a.headers).status_code == 404


def test_response_reports_decimal_precision(make_user):
    a, b = make_user(), make_user()
    for _ in range(10):
        a.transfer(b.account, "0.10")
    assert a.balance() == "9999.00" and b.balance() == "10001.00"  # no float drift
