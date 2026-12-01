"""Assistant replies. The NLP model (assistant.py) decides WHAT the user wants; this module fetches the real data
for the logged-in user only (their own accounts, orders, payments) and writes the answer.
Nothing here can read another user's data: every query is filtered by the authenticated user's id.
"""
from __future__ import annotations

import re
import time
from typing import Optional

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from ..models import Account, FraudScore, Order, Product, Role, Transfer, User
from . import assistant, service

_STOP = {"the", "you", "have", "any", "some", "for", "and", "what", "how", "much", "price", "find", "show", "looking", "want", "need", "buy",
         "wanna", "can", "get", "add", "cart", "where", "does", "this", "that", "with", "there", "stock", "left", "item", "items", "available"}

SUGGEST = ["What is my balance?", "Show my recent transactions", "Recommend something for me", "Where is my order?", "How much did I spend this month?"]
_name_cache: dict = {"t": 0.0, "names": {}}


def _money(v) -> str:
    return f"₹{float(v):,.2f}"


def _product_names(db: Session) -> dict[str, str]:
    if time.monotonic() - _name_cache["t"] > 60:
        rows = db.execute(select(Product.name, Product.sku).where(Product.is_active.is_(True)).limit(3000)).all()
        _name_cache["names"] = {n.lower(): k for n, k in rows}
        _name_cache["t"] = time.monotonic()
    return _name_cache["names"]


def _chips(p: Product) -> dict:
    return {"id": p.id, "name": p.name, "price": str(p.price), "emoji": p.emoji, "stock": p.stock}


def _user_account_ids(db: Session, user: User) -> list[str]:
    return list(db.scalars(select(Account.id).where(Account.owner_id == user.id, Account.is_system.is_(False))))


def _find_products(db: Session, text: str, entity_key: Optional[str]) -> list[Product]:
    if entity_key:
        p = db.scalar(select(Product).where(Product.sku == entity_key, Product.is_active.is_(True)))
        return [p] if p else []
    words = [w for w in re.findall(r"[a-z]{3,}", text.lower()) if w not in _STOP][:4]
    found: list[Product] = []
    for w in words:
        for p in db.scalars(select(Product).where(Product.is_active.is_(True), Product.name.ilike(f"%{w}%")).limit(4)):
            if p not in found:
                found.append(p)
    return found[:4]


def answer(db: Session, user: User, text: str) -> dict:
    bundle = service.runtime.require("assistant")
    intent, conf, top = assistant.classify(bundle, text)
    ent = assistant.extract_entities(text, _product_names(db))
    reply, items, suggestions = "", [], list(SUGGEST[:3])

    if intent == "greeting":
        reply = f"Hello {user.username}! I can check your balance and payments, track orders, recommend products and explain your spending. What would you like?"
    elif intent == "help":
        reply = ("I can help with:\n• Balance and recent transactions\n• Your orders and delivery status\n• Product search, stock and recommendations\n"
                 "• Your spending summary and trend\n• How to transfer money, refunds and account safety\nTry one of the suggestions below.")
        suggestions = SUGGEST
    elif intent == "goodbye":
        reply = "You're welcome! I'm here whenever you need me."
        suggestions = []
    elif intent == "check_balance":
        accts = list(db.scalars(select(Account).where(Account.owner_id == user.id, Account.is_system.is_(False)).order_by(Account.created_at)))
        if not accts:
            reply = "You don't have a payment account yet."
        else:
            lines = [f"• {a.account_number}: {_money(a.balance)}" for a in accts]
            reply = f"Your balance is {_money(sum(float(a.balance) for a in accts))} (simulated funds):\n" + "\n".join(lines)
        suggestions = ["Show my recent transactions", "How much did I spend this month?"]
    elif intent == "recent_transactions":
        ids = _user_account_ids(db, user)
        rows = db.scalars(
            select(Transfer).where(or_(Transfer.source_account_id.in_(ids), Transfer.destination_account_id.in_(ids)), ~Transfer.idempotency_key.like("opening:%"))
            .order_by(Transfer.created_at.desc()).limit(5)
        ).all() if ids else []
        if not rows:
            reply = "You have no payments yet."
        else:
            lines = []
            for t in rows:
                out = t.source_account_id in ids
                lines.append(f"• {'Sent' if out else 'Received'} {_money(t.amount)} {'to' if out else 'from'} "
                             f"{t.destination.account_number if out else t.source.account_number}: {t.status.title()} ({t.reference})")
            reply = "Your latest payments:\n" + "\n".join(lines)
        suggestions = ["What is my balance?", "How much did I spend this month?"]
    elif intent == "spending_summary":
        ins = service.user_insights(db, user)
        if not ins["has_data"]:
            reply = ins["message"]
        else:
            tr = ins["trend"]
            reply = (f"This month you have spent {_money(ins['this_month'])}. You look like a \"{ins['persona']['persona']}\". "
                     f"Your spending is {tr['direction']}" + (f" ({tr['change_pct']:+.0f}%)" if tr["direction"] != "steady" else "") +
                     f", and I expect about {_money(tr['next_month'])} next month.")
            if ins["categories"]:
                reply += f" Your top category is {ins['categories'][0]['category']}."
        suggestions = ["Recommend something for me", "Show my recent transactions"]
    elif intent == "recommend_products":
        recs = service.recommend(db, user, limit=4)
        if recs:
            reply = "Here is what I think you will like:\n" + "\n".join(f"• {r['emoji']} {r['name']} ({_money(r['price'])}) — {r['reason']}" for r in recs)
            items = [{"id": r["id"], "name": r["name"], "price": r["price"], "emoji": r["emoji"], "stock": r["stock"]} for r in recs]
        else:
            reply = "I don't have recommendations yet. Browse the shop and I will learn what you like."
        suggestions = ["Where is my order?", "What is my balance?"]
    elif intent in ("order_status", "list_orders"):
        q = select(Order).order_by(Order.created_at.desc())
        if user.role != Role.ADMIN:
            q = q.where(Order.user_id == user.id)
        if intent == "order_status" and ent.get("order_reference"):
            o = db.scalar(q.where(Order.reference == ent["order_reference"]))
            reply = (f"Order {o.reference} is {o.status} ({_money(o.total)}): " + ", ".join(f"{i.quantity}× {i.name}" for i in o.items)) if o else \
                f"I couldn't find an order {ent['order_reference']} on your account."
        else:
            rows = db.scalars(q.limit(1 if intent == "order_status" else 5)).all()
            if not rows:
                reply = "You haven't placed any orders yet. Visit the Shop to get started."
            elif intent == "order_status":
                o = rows[0]
                reply = f"Your latest order {o.reference} is {o.status} ({_money(o.total)}): " + ", ".join(f"{i.quantity}× {i.name}" for i in o.items)
            else:
                reply = "Your latest orders:\n" + "\n".join(f"• {o.reference}: {o.status}, {_money(o.total)}" for o in rows)
        suggestions = ["Show my orders", "How do I get a refund?"]
    elif intent in ("search_product", "stock_info"):
        found = _find_products(db, text, ent.get("product_key"))
        if found:
            items = [_chips(p) for p in found]
            if intent == "stock_info":
                reply = "\n".join(f"• {p.emoji} {p.name}: " + (f"{p.stock} in stock" if p.stock > 0 else "currently out of stock") for p in found)
            else:
                reply = "I found:\n" + "\n".join(f"• {p.emoji} {p.name}: {_money(p.price)} ({'in stock' if p.stock > 0 else 'out of stock'})" for p in found)
        elif intent == "stock_info" and user.role == Role.ADMIN:
            low = db.scalars(select(Product).where(Product.is_active.is_(True), Product.stock <= 10).order_by(Product.stock).limit(5)).all()
            reply = ("Low stock items:\n" + "\n".join(f"• {p.name}: {p.stock} left" for p in low)) if low else "No product is running low."
        else:
            reply = "Which product do you mean? Tell me its name, for example \"do you have milk?\"."
        suggestions = ["Recommend something for me"]
    elif intent == "refund_policy":
        reply = ("Orders can be refunded while they are Paid or Shipped (not after Delivered). A refund puts the items back in stock and returns your money "
                 "with a linked reversal entry; nothing is deleted from your history. Ask the store administrator to refund the order.")
        suggestions = ["Where is my order?"]
    elif intent == "how_to_transfer":
        reply = "Open Transfer in the top menu, choose your account, enter the recipient's account number and the amount, press Review, then Confirm & send. Duplicate clicks never send money twice."
    elif intent == "fraud_safety":
        n = db.scalar(select(func.count()).select_from(FraudScore).where(FraudScore.user_id == user.id, FraudScore.flagged.is_(True))) or 0
        reply = ("Every payment is scored by an AI model that compares it with your usual behaviour (amount, timing, new recipients, rapid repeats) and with a model of normal activity. "
                 "Suspicious payments are sent to an administrator for review. "
                 + (f"{n} of your payments were flagged for review." if n else "None of your payments have been flagged.")
                 + " If you see a payment you did not make, contact the administrator with its reference.")
    else:
        reply = "I'm not sure I understood that. I can help with your balance, payments, orders, products and spending. Try one of these:"
        suggestions = SUGGEST

    return {"intent": intent, "confidence": round(float(conf), 2), "reply": reply, "items": items, "suggestions": suggestions,
            "entities": ent, "alternatives": [{"intent": i, "confidence": c} for i, c in top[:3]]}
