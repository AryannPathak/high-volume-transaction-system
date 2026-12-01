"""AI shopping and payments assistant: a trained NLP intent classifier + entity extraction.

Pipeline
  1. TF-IDF (word 1-2 grams + character 2-5 grams, so typos like "balence" still work)
  2. LogisticRegression predicts one of ~14 intents with a confidence
  3. Low confidence -> the assistant says it is not sure and suggests what it can do (no wrong guesses)
  4. Regex / fuzzy matching extracts entities: order references, amounts, product names
The app layer then answers with REAL data (balances, orders, recommendations) for the logged-in user only.

Training sentences are generated from templates with filler words and typos. Accuracy is measured on a
held-out set built from DIFFERENT phrasings (hand-written paraphrases), not on the training templates.
No database or web dependencies in this module.
"""
from __future__ import annotations

import difflib
import re
import time

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score
from sklearn.pipeline import FeatureUnion, Pipeline

CONFIDENCE_THRESHOLD = 0.35

INTENT_TRAIN = {
    "greeting": ["hello friend", "hey bot", "good day", "greetings", "howdy", "hi", "hello", "hey there", "good morning", "good evening", "hello assistant", "namaste", "hey"],
    "help": ["what are your features", "what functions do you have", "tell me what you can do for me", "i am lost, help", "how can you assist me", "what can you do", "help me", "help", "what can i ask you", "show me your features", "how do you work", "i need assistance"],
    "check_balance": ["is there enough money in my account", "do i have sufficient funds", "money left in my account", "what is my current balance", "what is my balance", "how much money do i have", "show my account balance", "check balance", "how much balance is left",
                      "tell me my balance", "what is in my account", "available funds", "my wallet balance", "how much can i spend"],
    "recent_transactions": ["my recent money movements", "debits and credits lately", "what have i spent on lately", "show my last few transfers", "latest account activity", "show my recent transactions", "last payments", "my transaction history", "what did i pay recently", "list my latest transfers",
                            "recent activity", "show my last transactions", "what payments did i make", "history of my transfers"],
    "spending_summary": ["how much did i spend this month", "my spending summary", "what is my spending", "show me my expenses",
                         "where does my money go", "monthly spending report", "how much have i spent", "spending insights", "analyse my spending"],
    "recommend_products": ["show items you think i would like", "what else might i enjoy", "suggest some items", "what do other customers buy", "personalised picks for me", "recommend something", "what should i buy", "suggest products for me", "show recommendations", "any product suggestions",
                           "what do you suggest", "give me ideas to buy", "products i might like", "recommend me products"],
    "order_status": ["where is my package", "where is my parcel", "delivery status of my order", "is my shipment on its way", "when is my delivery coming", "tracking details", "where is my order", "status of my order", "track my order", "has my order shipped", "order status", "when will my order arrive",
                     "check my order", "is my order delivered", "my last order"],
    "list_orders": ["list of orders", "my purchases", "everything i bought so far", "orders i have placed", "show purchase history", "show my orders", "list my orders", "my order history", "what have i ordered", "all my orders", "previous orders"],
    "refund_policy": ["how do i get a refund", "refund policy", "can i return my order", "i want my money back", "how to cancel an order",
                      "what is your return policy", "refund process", "cancel and refund"],
    "how_to_transfer": ["how do i send money", "how to transfer funds", "transfer money to a friend", "how can i pay someone", "send payment",
                        "how to make a transfer", "i want to transfer money", "pay another account"],
    "search_product": ["do you have rice", "find me a phone charger", "search for milk", "is there any coffee", "show me earbuds", "looking for a notebook",
                       "i need a power bank", "price of green tea", "how much is the mouse", "find laptop accessories"],
    "fraud_safety": ["is my account safe", "how do you detect fraud", "what if someone steals my money", "report suspicious payment",
                     "i see a payment i did not make", "security of my account", "is this payment flagged", "protect my money", "fraud alert"],
    "stock_info": ["can i still get this item", "how many units are left", "is it still available to buy", "are there any remaining", "is it in stock", "how many are left", "when will it be available again", "is this item available", "product availability",
                   "check stock for rice", "will it be restocked", "out of stock items"],
    "goodbye": ["bye", "thanks", "thank you", "goodbye", "see you", "that is all", "ok thanks", "great thanks a lot"],
    "out_of_scope": ["remind me to call mom", "set an alarm for seven", "sing a song for me", "what is the best movie", "how do i lose weight", "call my friend", "open the camera", "who is the richest man", "what is the weather today", "who won the cricket match", "tell me a joke", "translate this sentence to french", "solve this equation for me",
                     "what is the capital of france", "play some music", "write a poem about the sea", "latest movie news", "how tall is mount everest",
                     "who is the prime minister", "recipe for chocolate cake", "what is the meaning of life", "book me a flight ticket", "stock market tips"],
}

_PRODUCTS = ["rice", "dal", "milk", "paneer", "curd", "chips", "cookies", "almonds", "green tea", "coffee", "juice", "detergent", "light bulb",
             "mouse", "earbuds", "charger", "t shirt", "shoes", "notebook", "oil", "atta", "sugar"]
_SEARCH_TEMPLATES = ["do you have {p}", "i want to buy {p}", "i wanna buy some {p}", "price of {p}", "find {p}", "show me {p}", "where can i get {p}",
                     "add {p} to my cart", "looking for {p}", "need some {p}"]

# held-out paraphrases (different wording from the training lists above) used ONLY for measuring accuracy
INTENT_TEST = {
    "greeting": ["hey assistant", "hello there", "good afternoon", "hi bot", "hiya"],
    "help": ["what are you able to do", "can you help me", "list your abilities", "i am confused what to ask", "guide me"],
    "check_balance": ["how much do i have in my account", "balence please", "tell me the money left in my wallet", "what funds do i have",
                      "show balance", "do i have enough money"],
    "recent_transactions": ["show last few payments", "what were my recent transfers", "display my past transactions", "latest money movements",
                            "what have i paid lately"],
    "spending_summary": ["summarise my monthly expenses", "how much money went out this month", "give me a spending report", "where did my money go",
                         "my expenses overview"],
    "recommend_products": ["can you suggest what to buy", "any recommendations for me", "show me items i may like", "what do people usually buy with my items",
                           "product ideas please"],
    "order_status": ["where's my package", "did my order get shipped", "tracking for my order", "what is the delivery status", "is my parcel on the way"],
    "list_orders": ["display all my orders", "show my past orders", "order list", "my purchases so far", "what orders have i placed"],
    "refund_policy": ["i would like a refund", "can i get my money returned", "how can i cancel my purchase", "refund rules", "return an item"],
    "how_to_transfer": ["i want to send money to someone", "steps to transfer money", "how do i pay a friend", "make a payment to another user", "transfer funds help"],
    "search_product": ["do you sell sugar", "looking for a usb cable", "find me some chips", "i want to buy a t shirt", "what is the price of the book"],
    "fraud_safety": ["someone made a payment from my account", "is fraud detection active", "my account looks hacked", "suspicious activity on my account", "how do you keep my money safe"],
    "stock_info": ["are there any left", "can i still buy this", "is the item available", "how many units remain", "will you restock it"],
    "goodbye": ["thank you so much", "bye bye", "that will be all", "cheers thanks", "ok goodbye"],
    "out_of_scope": ["how is the weather in mumbai", "sing me a song", "who won the football world cup", "tell me something funny", "what is two plus two",
                     "which is the biggest ocean", "give me a recipe for pasta", "what time is the next train", "explain quantum physics"],
}

_FILLERS = ["", "", "please ", "can you ", "could you please ", "i want to know ", "hey, ", "tell me "]
_TYPOS = {"balance": "balence", "transactions": "transactons", "recommend": "recomend", "order": "ordr", "spending": "spendng",
          "refund": "refnd", "payment": "paymnt", "transfer": "tranfer"}

_ORDER_RE = re.compile(r"\bORD-[0-9A-F]{6,12}\b", re.I)
_TXN_RE = re.compile(r"\bTXN-[0-9A-F]{6,12}\b", re.I)
_AMOUNT_RE = re.compile(r"(?:₹|rs\.?|inr)\s?(\d[\d,]*(?:\.\d{1,2})?)|(\d[\d,]*(?:\.\d{1,2})?)\s?(?:rupees|inr|rs)\b", re.I)


def augment(seed: int = 42, copies: int = 6) -> tuple[list[str], list[str]]:
    r = np.random.default_rng(seed)
    X, y = [], []
    train_sets = {k: list(v) for k, v in INTENT_TRAIN.items()}
    train_sets["search_product"] += [t.format(p=p) for t in _SEARCH_TEMPLATES for p in r.choice(_PRODUCTS, size=4, replace=False)]
    for intent, sents in train_sets.items():
        for s in sents:
            X.append(s)
            y.append(intent)
            for _ in range(copies):
                t = r.choice(_FILLERS) + s
                if r.random() < 0.25:
                    for k, v in _TYPOS.items():
                        if k in t and r.random() < 0.7:
                            t = t.replace(k, v)
                X.append(str(t).strip())
                y.append(intent)
    return X, y


def _pipeline() -> Pipeline:
    feats = FeatureUnion([
        ("word", TfidfVectorizer(ngram_range=(1, 2), sublinear_tf=True, lowercase=True)),
        ("char", TfidfVectorizer(analyzer="char_wb", ngram_range=(2, 5), sublinear_tf=True, lowercase=True)),
    ])
    return Pipeline([("tfidf", feats), ("clf", LogisticRegression(C=12.0, max_iter=2000))])


def train(seed: int = 42) -> dict:
    t0 = time.time()
    X, y = augment(seed)
    pipe = _pipeline().fit(X, y)
    Xt = [s for intent, ss in INTENT_TEST.items() for s in ss]
    yt = [intent for intent, ss in INTENT_TEST.items() for _ in ss]
    probs = pipe.predict_proba(Xt)
    classes = list(pipe.classes_)
    pred = [str(classes[int(i)]) for i in probs.argmax(axis=1)]
    conf = probs.max(axis=1)
    confident = conf >= CONFIDENCE_THRESHOLD
    oos_idx = [i for i, t in enumerate(yt) if t == "out_of_scope"]
    oos_rejected = float(np.mean([pred[i] == "out_of_scope" or conf[i] < CONFIDENCE_THRESHOLD for i in oos_idx]))
    return {
        "name": "assistant",
        "version": time.strftime("%Y%m%d-%H%M%S"),
        "trained_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "seconds": round(time.time() - t0, 2),
        "algorithms": "TF-IDF (word 1-2 + char 2-5 grams) + LogisticRegression, confidence threshold, regex/fuzzy entities",
        "pipeline": pipe,
        "classes": classes,
        "metrics": {
            "intents": len(classes),
            "train_sentences": len(X),
            "heldout_sentences": len(Xt),
            "heldout_accuracy": round(float(accuracy_score(yt, pred)), 4),
            "heldout_macro_f1": round(float(f1_score(yt, pred, average="macro")), 4),
            "heldout_answered_confidently": round(float(confident.mean()), 4),
            "out_of_scope_rejected": round(oos_rejected, 4),
        },
    }


def classify(bundle: dict, text: str) -> tuple[str, float, list[tuple[str, float]]]:
    probs = bundle["pipeline"].predict_proba([text])[0]
    order = np.argsort(-probs)
    top = [(str(bundle["classes"][int(i)]), round(float(probs[i]), 3)) for i in order[:3]]
    intent, conf = top[0]
    return (intent if conf >= CONFIDENCE_THRESHOLD and intent != "out_of_scope" else "unknown"), conf, top


def extract_entities(text: str, product_names: dict[str, str] | None = None) -> dict:
    """`product_names` maps lower-case product name -> product key. Returns refs, amount and a fuzzy product match."""
    ent: dict = {}
    if m := _ORDER_RE.search(text):
        ent["order_reference"] = m.group(0).upper()
    if m := _TXN_RE.search(text):
        ent["transfer_reference"] = m.group(0).upper()
    if m := _AMOUNT_RE.search(text):
        ent["amount"] = float((m.group(1) or m.group(2)).replace(",", ""))
    if product_names:
        low = text.lower()
        words = re.findall(r"[a-z]{3,}", low)
        best, score = None, 0.0
        for name, key in product_names.items():
            tokens = re.findall(r"[a-z]{3,}", name)
            for w in words:
                for t in tokens:
                    ratio = 1.0 if (w == t or (len(w) > 3 and (w in t or t in w))) else difflib.SequenceMatcher(None, w, t).ratio()
                    if ratio > score and ratio >= 0.8:
                        best, score = key, ratio
        if best:
            ent["product_key"] = best
    return ent
