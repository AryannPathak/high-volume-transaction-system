from decimal import Decimal

from sqlalchemy import func, select

from app import ledger
from app.models import AuditLog, LedgerEntry


def test_admin_reversal_keeps_history_and_links(make_user, admin, db):
    a, b = make_user(), make_user()
    ref = a.transfer(b.account, "300.00").json()["reference"]
    entries_before = db.scalar(select(func.count()).select_from(LedgerEntry))

    r = admin.client.post(f"/api/transfers/{ref}/reverse", json={"reason": "customer request"}, headers=admin.headers)
    assert r.status_code == 201, r.text
    assert r.json()["reversal_of"] == ref and r.json()["status"] == "COMPLETED"
    assert a.balance() == "10000.00" and b.balance() == "10000.00"

    # nothing deleted: two NEW entries were appended, original transfer is marked REVERSED
    assert db.scalar(select(func.count()).select_from(LedgerEntry)) == entries_before + 2
    orig = admin.client.get(f"/api/transfers/{ref}", headers=admin.headers).json()
    assert orig["status"] == "REVERSED"
    assert ledger.reconcile(db)["ok"]


def test_cannot_reverse_twice_or_reverse_a_reversal(make_user, admin):
    a, b = make_user(), make_user()
    ref = a.transfer(b.account, "10.00").json()["reference"]
    rev = admin.client.post(f"/api/transfers/{ref}/reverse", json={}, headers=admin.headers).json()
    assert admin.client.post(f"/api/transfers/{ref}/reverse", json={}, headers=admin.headers).status_code == 409
    assert admin.client.post(f"/api/transfers/{rev['reference']}/reverse", json={}, headers=admin.headers).status_code == 409


def test_reversal_blocked_when_recipient_already_spent_funds(make_user, admin):
    a, b, c = make_user(), make_user(), make_user()
    ref = a.transfer(b.account, "100.00").json()["reference"]
    b.transfer(c.account, "10050.00")  # b spends nearly everything
    r = admin.client.post(f"/api/transfers/{ref}/reverse", json={}, headers=admin.headers)
    assert r.status_code == 422 and r.json()["code"] == "insufficient_funds"
    # rejected cleanly: original untouched, still reversible later
    assert admin.client.get(f"/api/transfers/{ref}", headers=admin.headers).json()["status"] == "COMPLETED"


def test_only_admin_can_reverse(make_user):
    a, b = make_user(), make_user()
    ref = a.transfer(b.account, "10.00").json()["reference"]
    assert a.client.post(f"/api/transfers/{ref}/reverse", json={}, headers=a.headers).status_code == 403


def test_audit_trail_records_actor_and_outcome(make_user, admin, db):
    a, b = make_user(), make_user()
    a.transfer(b.account, "1.00")
    a.transfer(b.account, "999999.00")  # fails: insufficient funds
    rows = db.scalars(select(AuditLog).where(AuditLog.actor == a.username, AuditLog.action == "transfer.post")).all()
    assert sorted(r.outcome for r in rows) == ["failed", "success"]
    assert all(r.created_at is not None for r in rows)

    api_rows = admin.client.get("/api/admin/audit?limit=200", headers=admin.headers).json()
    assert any(r["action"] == "user.register" for r in api_rows)


def test_reconciliation_detects_tampering(make_user, admin, db):
    a, b = make_user(), make_user()
    a.transfer(b.account, "5.00")
    assert admin.client.get("/api/admin/reconciliation", headers=admin.headers).json()["ok"] is True

    from app.models import Account

    acct = db.scalar(select(Account).where(Account.account_number == a.account))
    acct.balance = acct.balance + Decimal("1.00")  # simulate corruption outside the ledger
    db.commit()
    report = admin.client.get("/api/admin/reconciliation", headers=admin.headers).json()
    assert report["ok"] is False
    assert report["account_mismatches"][0]["account"] == a.account
    assert report["global_balance_sum"] == "1.00"


def test_dashboard_metrics_and_prometheus(make_user, admin, client):
    a, b = make_user(), make_user()
    a.transfer(b.account, "2.00")
    m = admin.client.get("/api/admin/metrics", headers=admin.headers).json()
    assert m["transfers_by_status"]["COMPLETED"] >= 3
    assert m["posting_latency_ms"]["samples"] >= 1
    text = client.get("/metrics").text
    assert "ledger_transfers_total" in text and "outbox_pending_events" in text
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/").status_code == 200  # web UI is served
