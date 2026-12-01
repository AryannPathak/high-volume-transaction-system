from typing import Optional

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import ledger, store
from ..database import get_db
from ..models import FraudScore, Order, Transfer, User
from ..ai import chat, demo, fraud, service
from ..security import get_current_user, require_admin

router = APIRouter(prefix="/api/ai", tags=["ai"])
admin_router = APIRouter(prefix="/api/ai/admin", tags=["ai-admin"], dependencies=[Depends(require_admin)])


# --------------------------------------------------------------------------- customer features
class AssistantIn(BaseModel):
    message: str = Field(min_length=1, max_length=300)


@router.get("/status")
def status(user: User = Depends(get_current_user)):
    return {"ready": service.runtime.ready(), "models": {n: (service.runtime.get(n) or {}).get("version") for n in service.MODEL_NAMES}}


@router.post("/assistant")
def assistant_reply(body: AssistantIn, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    """NLP intent classification, then an answer built from the caller's own data."""
    return chat.answer(db, user, body.message.strip())


@router.get("/recommendations")
def recommendations(
    cart: Optional[str] = Query(None, max_length=1500, description="comma-separated product ids currently in the cart"),
    limit: int = Query(6, ge=1, le=12),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    ids = [c for c in (cart or "").split(",") if c][:30]
    return {"items": service.recommend(db, user, limit=limit, cart_product_ids=ids or None), "model": (service.runtime.get("recommender") or {}).get("version")}


@router.get("/similar/{product_id}")
def similar(product_id: str, limit: int = Query(4, ge=1, le=10), db: Session = Depends(get_db)):
    return {"items": service.similar_products(db, product_id, limit)}


@router.get("/insights")
def insights(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    return service.user_insights(db, user)


# --------------------------------------------------------------------------- administrator: AI Lab
@admin_router.get("/overview")
def overview(db: Session = Depends(get_db)):
    return {"models": service.model_cards(db), "fraud": service.fraud_stats(db), "ready": service.runtime.ready()}


@admin_router.get("/fraud/alerts")
def fraud_alerts(
    status: str = Query("OPEN", pattern="^(OPEN|CONFIRMED|DISMISSED|ALL)$"),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: Session = Depends(get_db),
):
    q = select(FraudScore, User.username).join(User, User.id == FraudScore.user_id).where(FraudScore.flagged.is_(True))
    if status != "ALL":
        q = q.where(FraudScore.status == status)
    rows = db.execute(q.order_by(FraudScore.risk.desc(), FraudScore.id.desc()).limit(limit).offset(offset)).all()
    return [service.alert_dict(fs, name) for fs, name in rows]


class ReviewIn(BaseModel):
    decision: str = Field(pattern="^(CONFIRM|DISMISS)$")
    reverse: bool = False
    note: Optional[str] = Field(default=None, max_length=140)


@admin_router.post("/fraud/alerts/{alert_id}/review")
def review_alert(alert_id: int, body: ReviewIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """CONFIRM = it was fraud (optionally reverse the money); DISMISS = false alarm. Both feed the next retraining."""
    fs = db.get(FraudScore, alert_id)
    if fs is None or not fs.flagged:
        raise ledger.NotFound("Alert not found")
    if fs.status != "OPEN":
        raise ledger.Conflict(f"This alert was already reviewed ({fs.status})")
    fs.status = "CONFIRMED" if body.decision == "CONFIRM" else "DISMISSED"
    fs.reviewed_by, fs.reviewed_at = admin.username, service.utcnow()
    ledger.audit(db, admin.username, "fraud.review", fs.reference, fs.status.lower(), body.note)
    db.commit()
    result = {"id": fs.id, "status": fs.status, "reversal": None, "reversal_error": None}
    if body.decision == "CONFIRM" and body.reverse:
        try:
            order = db.scalar(select(Order).where(Order.payment_transfer_id == fs.transfer_id))
            if order is not None:
                result["reversal"] = store.refund_order(db, order.reference, admin, "Fraud confirmed").reference
            else:
                original = db.get(Transfer, fs.transfer_id)
                result["reversal"] = ledger.reverse_transfer(db, original.reference, admin, "Fraud confirmed").reference
        except ledger.LedgerError as exc:
            db.rollback()
            result["reversal_error"] = exc.message
    return result


class SimulateIn(BaseModel):
    """What-if scorer: describe a payment and see the model's verdict (used to demonstrate the model in the viva)."""

    amount: float = Field(gt=0, le=10_000_000)
    user_avg: float = Field(default=600, ge=0, le=10_000_000, description="the user's usual payment")
    n_history: int = Field(default=20, ge=0, le=1000, description="how many past payments the user has")
    hour: int = Field(default=14, ge=0, le=23)
    n10: int = Field(default=0, ge=0, le=100, description="payments in the last 10 minutes")
    n1h: int = Field(default=0, ge=0, le=500, description="payments in the last hour")
    is_new_recipient: bool = False
    recipient_age_hours: float = Field(default=2000, ge=0, le=1_000_000)
    balance_before: float = Field(default=10000, gt=0, le=1_000_000_000)


@admin_router.post("/fraud/simulate")
def simulate(body: SimulateIn):
    bundle = service.runtime.require("fraud")
    raw = {
        "amount": body.amount, "user_avg": body.user_avg, "user_std": body.user_avg * 0.4, "hour": body.hour, "n10": body.n10, "n1h": max(body.n1h, body.n10),
        "is_new": 1.0 if body.is_new_recipient else 0.0, "dest_age_h": body.recipient_age_hours,
        "balance_before": max(body.balance_before, body.amount), "n_history": body.n_history,
    }
    res = fraud.score(bundle, raw)
    return {"risk": round(float(res["risk"][0]), 3), "classifier": round(float(res["p_classifier"][0]), 3), "anomaly": round(float(res["anomaly"][0]), 3),
            "flagged": bool(res["flagged"][0]), "threshold": round(bundle["threshold"], 3), "reasons": fraud.explain(raw)}


@admin_router.get("/forecast")
def forecast_all(db: Session = Depends(get_db)):
    return service.forecast_overview(db)


@admin_router.get("/forecast/{product_id}")
def forecast_one(product_id: str, db: Session = Depends(get_db)):
    return service.forecast_series(db, product_id)


class RetrainIn(BaseModel):
    model: str = Field(pattern="^(all|fraud|recommender|forecast|insights|assistant)$")


@admin_router.post("/retrain")
def retrain(body: RetrainIn, admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Retrain on current data. The fraud model also learns from alerts the administrator confirmed or dismissed."""
    names = service.MODEL_NAMES if body.model == "all" else [body.model]
    out = {}
    for n in names:
        b = service.runtime.train(db, n, trigger=f"admin:{admin.username}")
        out[n] = {"version": b["version"], "seconds": b["seconds"], "metrics": b["metrics"]}
    ledger.audit(db, admin.username, "ai.retrain", body.model, "success")
    db.commit()
    return out


@admin_router.post("/demo-data")
def demo_data(users: int = Query(10, ge=5, le=25), admin: User = Depends(require_admin), db: Session = Depends(get_db)):
    """Create SYNTHETIC demo shoppers with months of history, score everything and play out fraud scenarios."""
    result = demo.seed(db, users=users)
    service.runtime.train(db, "recommender", trigger="demo-data")
    service.runtime.train(db, "forecast", trigger="demo-data")
    ledger.audit(db, admin.username, "ai.demo_data", None, "success", f"{result['demo_users']} users")
    db.commit()
    return result
