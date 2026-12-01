"""AI service layer: model registry (train / save / load), data gathering from the database, and the AI features.

Everything the models need is read from the application database; the models themselves live in the other
modules of this package and have no database dependency. AI failures NEVER affect payments: scoring runs
after the payment is committed (background task) and every entry point catches and logs its own errors.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
from pathlib import Path
from typing import Optional

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import ledger, metrics
from ..config import get_settings
from ..database import SessionLocal
from ..models import (
    MERCHANT_ACCOUNT_NUMBER,
    Account,
    AIModelRun,
    AuditLog,
    Direction,
    FraudScore,
    LedgerEntry,
    Order,
    OrderItem,
    OrderStatus,
    Product,
    Transfer,
    TransferStatus,
    User,
    utcnow,
)
from . import assistant, forecast, fraud, insights, recommender

log = logging.getLogger("ai")
MODEL_NAMES = ["fraud", "recommender", "forecast", "insights", "assistant"]
_DONE = [TransferStatus.COMPLETED, TransferStatus.REVERSED]


class AINotReady(ledger.LedgerError):
    status_code, code = 503, "ai_not_ready"


# ----------------------------------------------------------------------------- time helpers
def _utc_naive(x: dt.datetime) -> dt.datetime:
    if x.tzinfo is not None:
        x = x.astimezone(dt.timezone.utc).replace(tzinfo=None)
    return x


def _local_hour(x: dt.datetime) -> int:
    return (_utc_naive(x) + dt.timedelta(minutes=get_settings().ai_utc_offset_minutes)).hour


# ----------------------------------------------------------------------------- data gathering
def catalogue_dict(db: Session) -> dict[str, dict]:
    rows = db.scalars(select(Product).where(Product.is_active.is_(True)).limit(5000)).all()
    return {p.sku: {"name": p.name, "category": p.category, "description": p.description or "", "price": float(p.price), "id": p.id} for p in rows}


def real_baskets(db: Session) -> list[list[str]]:
    rows = db.execute(
        select(OrderItem.order_id, Product.sku)
        .select_from(OrderItem)
        .join(Product, Product.id == OrderItem.product_id)
        .join(Order, Order.id == OrderItem.order_id)
        .where(Order.status != OrderStatus.REFUNDED)
        .limit(200000)
    ).all()
    baskets: dict[str, list[str]] = {}
    for oid, sku in rows:
        baskets.setdefault(oid, []).append(sku)
    return [b for b in baskets.values() if len(b) >= 2]


def real_daily_sales(db: Session, days: int, end: dt.date) -> dict[str, np.ndarray]:
    """Units sold per SKU per day for the `days` days ending at `end` (from real orders)."""
    start = end - dt.timedelta(days=days - 1)
    rows = db.execute(
        select(Product.sku, Order.created_at, OrderItem.quantity)
        .select_from(OrderItem)
        .join(Product, Product.id == OrderItem.product_id)
        .join(Order, Order.id == OrderItem.order_id)
        .where(Order.status != OrderStatus.REFUNDED, Order.created_at >= dt.datetime.combine(start, dt.time.min))
        .limit(500000)
    ).all()
    out: dict[str, np.ndarray] = {}
    for sku, created, qty in rows:
        idx = (_utc_naive(created).date() - start).days
        if 0 <= idx < days:
            out.setdefault(sku, np.zeros(days))[idx] += qty
    return out


def forecast_histories(db: Session, products: list[Product], days: int, end: dt.date) -> dict[str, np.ndarray]:
    """Synthetic baseline history + real sales, per SKU (the same series the model is trained on)."""
    real = real_daily_sales(db, days, end)
    out = {}
    for p in products:
        h = forecast.synthetic_history(p.sku, p.category, float(p.price), days, end)
        if p.sku in real:
            h = h + real[p.sku]
        out[p.sku] = h
    return out


def feedback_arrays(db: Session) -> Optional[tuple[np.ndarray, np.ndarray]]:
    """Alerts reviewed by an administrator become extra labelled training data (human-in-the-loop)."""
    rows = db.execute(select(FraudScore.features, FraudScore.status).where(FraudScore.status.in_(["CONFIRMED", "DISMISSED"])).limit(20000)).all()
    X, y = [], []
    for feats, status in rows:
        try:
            v = json.loads(feats)
            if len(v) == len(fraud.FEATURE_NAMES):
                X.append(v)
                y.append(1 if status == "CONFIRMED" else 0)
        except ValueError:
            continue
    return (np.array(X, dtype=float), np.array(y, dtype=int)) if X else None


# ----------------------------------------------------------------------------- runtime registry
class Runtime:
    def __init__(self) -> None:
        self.bundles: dict[str, dict] = {}
        self.lock = threading.RLock()

    def _path(self, name: str) -> Path:
        return Path(get_settings().ai_model_dir) / f"{name}.joblib"

    def get(self, name: str) -> Optional[dict]:
        """Return a model; lazily loads it from disk (so the Kafka worker process can score without training)."""
        b = self.bundles.get(name)
        if b is None:
            p = self._path(name)
            if p.exists():
                try:
                    import joblib

                    with self.lock:
                        b = self.bundles[name] = joblib.load(p)
                except Exception as exc:  # corrupted or incompatible file: treat as missing
                    log.warning("could not load model %s: %s", name, exc)
        return b

    def require(self, name: str) -> dict:
        b = self.get(name)
        if b is None:
            raise AINotReady("AI models are still starting up. Please try again in a moment.")
        return b

    def ready(self) -> bool:
        return all(n in self.bundles for n in MODEL_NAMES)

    def train(self, db: Session, name: str, trigger: str = "admin") -> dict:
        with self.lock:
            if name == "fraud":
                bundle = fraud.train(feedback=feedback_arrays(db))
            elif name == "recommender":
                bundle = recommender.train(catalogue_dict(db), real_baskets(db))
            elif name == "forecast":
                end = dt.date.today() - dt.timedelta(days=1)
                prods = db.scalars(select(Product).where(Product.is_active.is_(True)).limit(2000)).all()
                real = real_daily_sales(db, 120, end)
                bundle = forecast.train(
                    [{"sku": p.sku, "category": p.category, "price": float(p.price), "real": real.get(p.sku)} for p in prods], end=end
                )
            elif name == "insights":
                bundle = insights.train()
            elif name == "assistant":
                bundle = assistant.train()
            else:
                raise ledger.InvalidTransfer(f"Unknown model '{name}'")
            self.bundles[name] = bundle
            self._persist(name, bundle)
            self._record(db, bundle, trigger)
            log.info("trained %s in %.1fs: %s", name, bundle["seconds"], json.dumps(bundle["metrics"])[:300])
            return bundle

    def _persist(self, name: str, bundle: dict) -> None:
        try:
            import joblib

            p = self._path(name)
            p.parent.mkdir(parents=True, exist_ok=True)
            joblib.dump(bundle, p)
        except Exception as exc:  # a read-only disk must not stop the app; the model stays in memory
            log.warning("could not save model %s: %s", name, exc)

    def _record(self, db: Session, bundle: dict, trigger: str) -> None:
        try:
            for old in db.scalars(select(AIModelRun).where(AIModelRun.name == bundle["name"], AIModelRun.active.is_(True))):
                old.active = False
            extras = {k: bundle[k] for k in ("importances", "threshold", "personas") if k in bundle}
            db.add(
                AIModelRun(
                    name=bundle["name"], version=bundle["version"], algorithms=bundle["algorithms"][:300],
                    details=json.dumps({"metrics": bundle["metrics"], **extras}, default=str), seconds=bundle["seconds"], trigger=trigger,
                )
            )
            db.commit()
        except Exception as exc:
            db.rollback()
            log.warning("could not record model run: %s", exc)

    def load_or_train(self, db: Session) -> None:
        with self.lock:
            for n in MODEL_NAMES:
                if self.get(n) is None:
                    self.train(db, n, trigger="startup")
            rec = self.bundles.get("recommender")
            if rec is not None and set(rec["model"].keys) != set(catalogue_dict(db)):
                self.train(db, "recommender", trigger="catalogue-changed")


runtime = Runtime()


def startup() -> None:
    """Called once at application start. Never raises: the shop and payments work even if AI fails."""
    s = get_settings()
    if not s.ai_enabled:
        log.info("AI disabled (AI_ENABLED=false)")
        return
    try:
        with SessionLocal() as db:
            runtime.load_or_train(db)
    except Exception:
        log.exception("AI startup failed; the rest of the application keeps working")


# ----------------------------------------------------------------------------- fraud scoring
def fraud_context(db: Session, t: Transfer, is_order: bool) -> dict:
    """Describe a completed payment in terms of the user's own history (features the model was trained on)."""
    base = [
        Transfer.requester_id == t.requester_id,
        Transfer.reversal_of_id.is_(None),
        ~Transfer.idempotency_key.like("opening:%"),
        Transfer.id != t.id,
        Transfer.created_at < t.created_at,
    ]
    amounts = [
        float(a)
        for a in db.scalars(select(Transfer.amount).where(*base, Transfer.status.in_(_DONE)).order_by(Transfer.created_at.desc()).limit(200))
    ]
    n10 = db.scalar(select(func.count()).select_from(Transfer).where(*base, Transfer.created_at >= t.created_at - dt.timedelta(minutes=10))) or 0
    n1h = db.scalar(select(func.count()).select_from(Transfer).where(*base, Transfer.created_at >= t.created_at - dt.timedelta(hours=1))) or 0
    if is_order:
        is_new, dest_age_h = 0.0, 24.0 * 365  # the shop's own account is a trusted, long-standing recipient
    else:
        seen = db.scalar(
            select(func.count()).select_from(Transfer).where(*base, Transfer.destination_account_id == t.destination_account_id, Transfer.status.in_(_DONE))
        )
        is_new = 0.0 if seen else 1.0
        dest = db.get(Account, t.destination_account_id)
        dest_age_h = max((_utc_naive(t.created_at) - _utc_naive(dest.created_at)).total_seconds() / 3600.0, 0.0) if dest else 24.0 * 365
    debit_after = db.scalar(select(LedgerEntry.balance_after).where(LedgerEntry.transfer_id == t.id, LedgerEntry.direction == Direction.DEBIT))
    amount = float(t.amount)
    balance_before = float(debit_after) + amount if debit_after is not None else amount
    return {
        "amount": amount,
        "user_avg": float(np.mean(amounts)) if amounts else 0.0,
        "user_std": float(np.std(amounts)) if len(amounts) > 1 else 0.0,
        "hour": float(_local_hour(t.created_at)),
        "n10": float(n10), "n1h": float(n1h),
        "is_new": is_new, "dest_age_h": dest_age_h,
        "balance_before": balance_before,
        "n_history": float(len(amounts)),
    }


def score_payment(db: Session, transfer_id: str) -> Optional[FraudScore]:
    """Score one completed payment and store the result (flagged ones open a review alert). Idempotent."""
    bundle = runtime.get("fraud")
    if bundle is None or db.scalar(select(FraudScore.id).where(FraudScore.transfer_id == transfer_id)) is not None:
        return None
    t = db.get(Transfer, transfer_id)
    if t is None or t.status != TransferStatus.COMPLETED or t.reversal_of_id is not None or t.requester_id is None:
        return None
    if t.idempotency_key.startswith("opening:"):
        return None
    order = db.scalar(select(Order).where(Order.payment_transfer_id == t.id))
    raw = fraud_context(db, t, is_order=order is not None)
    res = fraud.score(bundle, raw)
    risk, p, anom = float(res["risk"][0]), float(res["p_classifier"][0]), float(res["anomaly"][0])
    flagged = bool(res["flagged"][0])
    reasons = fraud.explain(raw) if (flagged or risk >= 0.3) else []
    user = db.get(User, t.requester_id)
    fs = FraudScore(
        transfer_id=t.id, reference=t.reference, order_reference=order.reference if order else None, user_id=t.requester_id,
        kind="order" if order else "transfer", amount=t.amount, risk=risk, p_classifier=p, anomaly=anom, flagged=flagged,
        status="OPEN" if flagged else "NONE", reasons=json.dumps(reasons), features=json.dumps([float(x) for x in res["features"][0]]),
        model_version=bundle["version"],
    )
    db.add(fs)
    if flagged:
        db.add(AuditLog(actor="ai-fraud", action="fraud.flag", entity=t.reference, outcome="flagged",
                        detail=f"risk={risk:.2f} user={user.username if user else '?'} {'; '.join(reasons)[:200]}"))
    try:
        db.commit()
    except IntegrityError:  # a concurrent scorer won the race: nothing to do
        db.rollback()
        return None
    metrics.FRAUD_SCORED.inc()
    if flagged:
        metrics.FRAUD_FLAGGED.inc()
    return fs


def score_in_background(transfer_id: Optional[str]) -> None:
    """Entry point for FastAPI background tasks / the Kafka worker. Opens its own session; never raises."""
    if not transfer_id or not get_settings().ai_enabled or not get_settings().ai_fraud_scoring:
        return
    try:
        with SessionLocal() as db:
            score_payment(db, transfer_id)
    except Exception:
        metrics.AI_ERRORS.labels("fraud").inc()
        log.exception("fraud scoring failed for %s (payment unaffected)", transfer_id)


def alert_dict(fs: FraudScore, username: str) -> dict:
    return {
        "id": fs.id, "reference": fs.reference, "order_reference": fs.order_reference, "user": username, "kind": fs.kind,
        "amount": str(fs.amount), "risk": round(fs.risk, 3), "classifier": round(fs.p_classifier, 3), "anomaly": round(fs.anomaly, 3),
        "reasons": json.loads(fs.reasons or "[]"), "status": fs.status, "reviewed_by": fs.reviewed_by,
        "created_at": fs.created_at, "model_version": fs.model_version,
    }


def fraud_stats(db: Session) -> dict:
    by_status = dict(db.execute(select(FraudScore.status, func.count()).group_by(FraudScore.status)).all())
    scored = db.scalar(select(func.count()).select_from(FraudScore)) or 0
    flagged = db.scalar(select(func.count()).select_from(FraudScore).where(FraudScore.flagged.is_(True))) or 0
    risks = [float(r) for r in db.scalars(select(FraudScore.risk).order_by(FraudScore.id.desc()).limit(5000))]
    hist, _ = np.histogram(risks, bins=10, range=(0, 1)) if risks else (np.zeros(10, dtype=int), None)
    confirmed, dismissed = by_status.get("CONFIRMED", 0), by_status.get("DISMISSED", 0)
    return {
        "scored": scored, "flagged": flagged, "open": by_status.get("OPEN", 0), "confirmed": confirmed, "dismissed": dismissed,
        "flag_rate": round(flagged / scored, 4) if scored else 0.0,
        "reviewed_precision": round(confirmed / (confirmed + dismissed), 3) if (confirmed + dismissed) else None,
        "histogram": [int(x) for x in hist],
    }


# ----------------------------------------------------------------------------- recommendations
def _products_by_sku(db: Session, skus: list[str]) -> dict[str, Product]:
    if not skus:
        return {}
    return {p.sku: p for p in db.scalars(select(Product).where(Product.sku.in_(skus)))}


def _product_card(p: Product, score: float, reason: str) -> dict:
    return {"id": p.id, "sku": p.sku, "name": p.name, "category": p.category, "price": str(p.price), "stock": p.stock,
            "emoji": p.emoji, "score": round(score, 3), "reason": reason}


def _because(rec: recommender.Recommender, key: str, owned: list[str]) -> str:
    owned = [o for o in owned if o in rec.index]
    if not owned or key not in rec.index:
        return "Popular with other customers"
    j = rec.index[key]
    best = max(owned, key=lambda o: rec.sim[rec.index[o], j])
    return f"Because of {rec.meta[best]['name']}"


def purchased_skus(db: Session, user_id: str) -> list[str]:
    return list(
        db.scalars(
            select(Product.sku).select_from(Product).join(OrderItem, OrderItem.product_id == Product.id).join(Order, Order.id == OrderItem.order_id)
            .where(Order.user_id == user_id, Order.status != OrderStatus.REFUNDED).distinct()
        )
    )


def recommend(db: Session, user: Optional[User], limit: int = 6, cart_product_ids: Optional[list[str]] = None) -> list[dict]:
    rec: recommender.Recommender = runtime.require("recommender")["model"]
    cart = [p.sku for p in db.scalars(select(Product).where(Product.id.in_(cart_product_ids)))] if cart_product_ids else []
    owned = purchased_skus(db, user.id) if user else []
    seeds = cart or owned[-8:]
    ranked = rec.for_items(seeds, k=limit + 8, exclude=cart) if seeds else rec.popular(limit + 8)
    prods = _products_by_sku(db, [k for k, _ in ranked])
    out = []
    for key, sc in ranked:
        p = prods.get(key)
        if p is None or not p.is_active or p.stock <= 0:
            continue
        reason = (f"Frequently bought with {rec.meta[cart[0]]['name']}" if cart and cart[0] in rec.meta else _because(rec, key, seeds)) if seeds else "Popular with other customers"
        out.append(_product_card(p, sc, reason))
        if len(out) >= limit:
            break
    return out


def similar_products(db: Session, product_id: str, limit: int = 4) -> list[dict]:
    rec: recommender.Recommender = runtime.require("recommender")["model"]
    base = db.get(Product, product_id)
    if base is None:
        raise ledger.NotFound("Product not found")
    ranked = rec.similar(base.sku, k=limit + 6)
    prods = _products_by_sku(db, [k for k, _ in ranked])
    out = []
    for key, sc in ranked:
        p = prods.get(key)
        if p is not None and p.is_active and p.stock > 0:
            out.append(_product_card(p, sc, f"Similar to {base.name}"))
        if len(out) >= limit:
            break
    return out


# ----------------------------------------------------------------------------- spending insights
def _month_key(x: dt.datetime) -> tuple[int, int]:
    x = _utc_naive(x)
    return x.year, x.month


def user_insights(db: Session, user: User) -> dict:
    bundle = runtime.require("insights")
    now = _utc_naive(utcnow())
    first = (now.replace(day=1) - dt.timedelta(days=31 * 5)).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    merchant_id = db.scalar(select(Account.id).where(Account.account_number == MERCHANT_ACCOUNT_NUMBER))
    orders = db.execute(
        select(Order.id, Order.total, Order.created_at).where(Order.user_id == user.id, Order.status != OrderStatus.REFUNDED, Order.created_at >= first)
    ).all()
    items = db.execute(
        select(Product.category, OrderItem.unit_price, OrderItem.quantity)
        .select_from(Product)
        .join(OrderItem, OrderItem.product_id == Product.id).join(Order, Order.id == OrderItem.order_id)
        .where(Order.user_id == user.id, Order.status != OrderStatus.REFUNDED, Order.created_at >= first)
    ).all()
    xfer_where = [
        Transfer.requester_id == user.id, Transfer.reversal_of_id.is_(None), ~Transfer.idempotency_key.like("opening:%"),
        Transfer.status.in_(_DONE), Transfer.created_at >= first,
    ]
    if merchant_id:
        xfer_where.append(Transfer.destination_account_id != merchant_id)
    xfers = db.execute(select(Transfer.amount, Transfer.created_at).where(*xfer_where)).all()

    months: list[tuple[int, int]] = []
    y, m = now.year, now.month
    for _ in range(6):
        months.append((y, m))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    months.reverse()
    shop = {k: 0.0 for k in months}
    sent = {k: 0.0 for k in months}
    for _, total, created in orders:
        k = _month_key(created)
        if k in shop:
            shop[k] += float(total)
    for amount, created in xfers:
        k = _month_key(created)
        if k in sent:
            sent[k] += float(amount)
    series = [{"month": f"{y}-{m:02d}", "shopping": round(shop[(y, m)], 2), "transfers": round(sent[(y, m)], 2),
               "total": round(shop[(y, m)] + sent[(y, m)], 2)} for y, m in months]

    cats: dict[str, float] = {}
    groups = {"essentials": 0.0, "snack_bev": 0.0, "tech_fashion": 0.0, "other": 0.0}
    for cat, price, qty in items:
        v = float(price) * qty
        cats[cat] = cats.get(cat, 0.0) + v
        groups[insights.category_group(cat)] += v
    total_spend = sum(s["total"] for s in series)
    if total_spend <= 0:
        return {"has_data": False, "message": "No spending yet. Place an order or make a transfer and your insights will appear here.", "months": series}

    active = [s for s in series if s["total"] > 0]
    first_active = next(i for i, s in enumerate(series) if s["total"] > 0)
    span_months = max(len(series) - first_active - 1 + min(now.day, 30) / 30.0, 0.5)
    night = sum(1 for _, _, c in orders if _local_hour(c) >= 23 or _local_hour(c) <= 4) + sum(1 for _, c in xfers if _local_hour(c) >= 23 or _local_hour(c) <= 4)
    n_txn = len(orders) + len(xfers)
    feats = insights.user_features(
        monthly_spend=total_spend / span_months, orders=len(orders), order_total=sum(float(o[1]) for o in orders), group_spend=groups,
        night_txns=night, total_txns=n_txn, transfer_spend=sum(s["transfers"] for s in series), months=span_months,
    )
    seg = insights.segment(bundle, feats)
    seg.pop("_centre", None)

    trend_series = [s["total"] for s in series[first_active:]]
    if len(trend_series) >= 3 and now.day < 20:
        trend_series = trend_series[:-1]  # the current month is still incomplete; do not read it as a drop
    tr = insights.trend(trend_series)
    cat_list = sorted(({"category": c, "amount": round(v, 2), "share": round(v / max(sum(cats.values()), 1.0), 3)} for c, v in cats.items()), key=lambda d: -d["amount"])

    tips = [PERSONA_TIPS.get(seg["persona"].rstrip("0123456789 ").strip(), "Keep an eye on your monthly totals to spot changes early.")]
    if tr["direction"] == "rising":
        tips.append(f"Your spending is rising (about {tr['change_pct']:+.0f}% over the period). At this pace next month would be around ₹{tr['next_month']:,.0f}.")
    elif tr["direction"] == "falling":
        tips.append(f"Your spending is falling ({tr['change_pct']:+.0f}%). Projected next month: about ₹{tr['next_month']:,.0f}.")
    if tr["unusual_months"]:
        labels = [series[first_active + i]["month"] for i in tr["unusual_months"] if first_active + i < len(series)]
        if labels:
            tips.append(f"Unusual spending detected in {', '.join(labels)} compared with your normal months.")
    if cat_list and cat_list[0]["share"] >= 0.5:
        tips.append(f"{cat_list[0]['share'] * 100:.0f}% of your shopping is {cat_list[0]['category']}. Bulk or bundle buying there may save money.")
    return {
        "has_data": True, "persona": seg, "months": series, "trend": tr, "categories": cat_list[:8], "tips": tips,
        "this_month": series[-1]["total"], "active_months": len(active), "orders": len(orders), "transfers": len(xfers),
    }


PERSONA_TIPS = {
    "Household Planner": "You buy mostly household essentials. A monthly bulk order of staples could reduce how often you check out.",
    "Snack & Beverage Lover": "Snacks and drinks dominate your basket. Buying larger packs usually costs less per unit.",
    "Tech & Fashion Enthusiast": "Your purchases are fewer but larger, mostly tech and fashion. Compare prices before big orders.",
    "Budget Conscious": "You keep spending low and steady. Setting a monthly limit would help you stay on track.",
    "Frequent Sender": "Most of your money goes out as transfers. Check recipients regularly and keep amounts you send within your usual range.",
    "Balanced Shopper": "Your spending is spread evenly across categories.",
}


# ----------------------------------------------------------------------------- demand forecasting
def forecast_overview(db: Session) -> dict:
    bundle = runtime.require("forecast")
    end = dt.date.today() - dt.timedelta(days=1)
    prods = db.scalars(select(Product).where(Product.is_active.is_(True)).order_by(Product.sku).limit(2000)).all()
    if not prods:
        return {"products": [], "metrics": bundle["metrics"], "version": bundle["version"]}
    hist = forecast_histories(db, prods, bundle["history_days"], end)
    fc = forecast.forecast(bundle["model"], [hist[p.sku] for p in prods], end)
    order = {"CRITICAL": 0, "LOW": 1, "OK": 2, "OVERSTOCK": 3}
    rows = []
    for p, row in zip(prods, fc):
        adv = forecast.advice(row, p.stock)
        rows.append({"id": p.id, "sku": p.sku, "name": p.name, "category": p.category, "emoji": p.emoji, "stock": p.stock, **adv})
    rows.sort(key=lambda r: (order[r["stock_level"]], r["days_of_stock_left"] if r["days_of_stock_left"] is not None else 1e9))
    return {"products": rows, "metrics": bundle["metrics"], "version": bundle["version"], "trained_at": bundle["trained_at"]}


def forecast_series(db: Session, product_id: str) -> dict:
    bundle = runtime.require("forecast")
    p = db.get(Product, product_id)
    if p is None:
        raise ledger.NotFound("Product not found")
    end = dt.date.today() - dt.timedelta(days=1)
    h = forecast_histories(db, [p], bundle["history_days"], end)[p.sku]
    fc = forecast.forecast(bundle["model"], [h], end)[0]
    days = 30
    past = [{"date": (end - dt.timedelta(days=days - 1 - i)).isoformat(), "units": float(v)} for i, v in enumerate(h[-days:])]
    future = [{"date": (end + dt.timedelta(days=i + 1)).isoformat(), "units": round(float(v), 2)} for i, v in enumerate(fc)]
    return {"product": {"id": p.id, "name": p.name, "stock": p.stock}, "history": past, "forecast": future, "advice": forecast.advice(fc, p.stock)}


# ----------------------------------------------------------------------------- model cards
def model_cards(db: Session) -> list[dict]:
    cards = []
    for n in MODEL_NAMES:
        b = runtime.get(n)
        run = db.scalar(select(AIModelRun).where(AIModelRun.name == n, AIModelRun.active.is_(True)).order_by(AIModelRun.id.desc()))
        card = {"name": n, "loaded": b is not None}
        if b is not None:
            card.update(version=b["version"], trained_at=b["trained_at"], algorithms=b["algorithms"], seconds=b["seconds"], metrics=b["metrics"])
            if "importances" in b:
                card["importances"] = b["importances"][:8]
            if "personas" in b:
                card["personas"] = b["personas"]
            if "threshold" in b:
                card["threshold"] = round(b["threshold"], 3)
        card["last_run_trigger"] = run.trigger if run else None
        cards.append(card)
    return cards
