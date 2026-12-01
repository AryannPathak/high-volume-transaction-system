"""Fraud detection: supervised Random Forest + unsupervised Isolation Forest, blended into one risk score.

Why two models?
* RandomForestClassifier learns *known* fraud patterns from labelled examples.
* IsolationForest is trained ONLY on normal behaviour and flags anything that looks unusual, so it can catch
  patterns the classifier has never seen (novelty detection).
risk = 0.7 * P(fraud | classifier) + 0.3 * anomaly_score. The alert threshold is chosen on a separate validation set
and every number we report is measured on a test set that was never used for training or threshold selection.

Training data is SYNTHETIC (generated below). No real customer data is used.
This module has no database or web dependencies, so it can be trained and evaluated on its own.
"""
from __future__ import annotations

import time
from typing import Optional

import numpy as np
from sklearn.ensemble import IsolationForest, RandomForestClassifier
from sklearn.metrics import average_precision_score, confusion_matrix, f1_score, precision_score, recall_score, roc_auc_score
from sklearn.model_selection import train_test_split

FEATURE_NAMES = [
    "log_amount",          # size of the payment
    "amount_ratio",        # amount compared with this user's usual payment
    "amount_zscore",       # same, in standard deviations
    "hour_sin",            # time of day (circular encoding)
    "hour_cos",
    "txn_last_10m",        # velocity: payments in the last 10 minutes
    "txn_last_1h",         # payments in the last hour
    "is_new_recipient",    # first time paying this account
    "recipient_age_log",   # how old the recipient account is (hours, log)
    "balance_fraction",    # share of the available balance being sent
    "history_log",         # how much history we have for this user
]

W_CLASSIFIER, W_ANOMALY = 0.7, 0.3


# ----------------------------------------------------------------------------- features
def build_features(raw: dict) -> np.ndarray:
    """Turn raw transaction context (arrays or scalars) into the model's feature matrix.

    Used both for training (synthetic data) and for live scoring (real transfers), so the two always agree.
    """
    g = {k: np.atleast_1d(np.asarray(v, dtype=float)) for k, v in raw.items()}
    amount = g["amount"]
    user_avg = np.where(g["n_history"] > 0, g["user_avg"], amount)
    user_std = np.where(g["n_history"] > 1, g["user_std"], np.maximum(0.3 * user_avg, 1.0))
    ratio = amount / np.maximum(user_avg, 1.0)
    z = np.clip((amount - user_avg) / np.maximum(user_std, 1.0), -10, 60)
    angle = 2 * np.pi * g["hour"] / 24.0
    bal_frac = np.clip(amount / np.maximum(g["balance_before"], np.maximum(amount, 1.0)), 0, 1)
    cols = [
        np.log1p(amount),
        np.clip(ratio, 0, 100),
        z,
        np.sin(angle),
        np.cos(angle),
        np.clip(g["n10"], 0, 50),
        np.clip(g["n1h"], 0, 200),
        g["is_new"],
        np.log1p(np.maximum(g["dest_age_h"], 0)),
        bal_frac,
        np.log1p(g["n_history"]),
    ]
    return np.column_stack(cols)


# ----------------------------------------------------------------------------- synthetic data
_HOUR_P = np.array([0.5, 0.3, 0.2, 0.2, 0.3, 0.8, 1.5, 3, 4.5, 5.5, 6, 6, 6.5, 6, 5.5, 5.5, 5.5, 6, 6.5, 6.5, 6, 4.5, 2.5, 1.2])
_HOUR_P = _HOUR_P / _HOUR_P.sum()


def make_raw(n: int = 12000, fraud_rate: float = 0.04, seed: int = 42) -> tuple[dict, np.ndarray]:
    """Synthetic payment contexts with four fraud patterns plus hard, ambiguous cases in both classes."""
    r = np.random.default_rng(seed)
    n_f = max(int(n * fraud_rate), 4)
    n_l = n - n_f

    def legit(m: int) -> dict:
        avg = r.lognormal(6.0, 0.8, m)                       # typical payment ~ INR 400, wide spread across users
        amount = avg * r.lognormal(0.0, 0.5, m)
        n10 = r.poisson(0.25, m)
        d = dict(
            amount=amount, user_avg=avg, user_std=avg * r.uniform(0.3, 0.9, m),
            hour=r.choice(24, size=m, p=_HOUR_P).astype(float),
            n10=n10.astype(float), n1h=(n10 + r.poisson(0.6, m)).astype(float),
            is_new=(r.random(m) < 0.2).astype(float),
            dest_age_h=r.exponential(24 * 60, m) + 2,
            balance_before=amount * r.uniform(1.4, 40, m),
            n_history=r.integers(3, 250, m).astype(float),
        )
        # hard legitimate cases: occasional big purchases (rent, electronics) and brand-new users
        big = r.random(m) < 0.05
        d["amount"] = np.where(big, avg * r.uniform(4, 9, m), d["amount"])
        d["balance_before"] = np.maximum(d["balance_before"], d["amount"] * 1.1)
        young = r.random(m) < 0.04
        d["n_history"] = np.where(young, r.integers(0, 3, m), d["n_history"]).astype(float)
        return d

    def fraud(m: int) -> dict:
        d = legit(m)
        kind = r.integers(0, 4, m)
        hard = r.random(m) < 0.15                              # some fraud is subtle (hard to separate)
        # 0: amount spike to a new recipient
        spike = kind == 0
        d["amount"] = np.where(spike, d["user_avg"] * np.where(hard, r.uniform(3, 5, m), r.uniform(6, 25, m)), d["amount"])
        d["is_new"] = np.where(spike, (r.random(m) < 0.85).astype(float), d["is_new"])
        # 1: velocity burst (many quick payments)
        burst = kind == 1
        n10 = np.where(burst, r.poisson(np.where(hard, 2.5, 5.0), m) + 2, d["n10"])
        d["n10"] = n10.astype(float)
        d["n1h"] = np.where(burst, n10 + r.poisson(4, m), d["n1h"]).astype(float)
        d["is_new"] = np.where(burst, (r.random(m) < 0.7).astype(float), d["is_new"])
        # 2: night-time large transfer
        night = kind == 2
        d["hour"] = np.where(night, r.integers(0, 5, m).astype(float), d["hour"])
        d["amount"] = np.where(night, d["user_avg"] * r.uniform(3, 12, m), d["amount"])
        d["is_new"] = np.where(night, (r.random(m) < 0.9).astype(float), d["is_new"])
        # 3: account drain into a very new (mule) account
        drain = kind == 3
        d["balance_before"] = np.where(drain, d["amount"] / r.uniform(0.82, 0.99, m), d["balance_before"])
        d["dest_age_h"] = np.where(drain, r.exponential(6, m) + 0.2, d["dest_age_h"])
        d["is_new"] = np.where(drain, 1.0, d["is_new"])
        d["balance_before"] = np.maximum(d["balance_before"], d["amount"])
        return d

    a, b = legit(n_l), fraud(n_f)
    raw = {k: np.concatenate([a[k], b[k]]) for k in a}
    y = np.concatenate([np.zeros(n_l), np.ones(n_f)]).astype(int)
    perm = r.permutation(n)
    return {k: v[perm] for k, v in raw.items()}, y[perm]


# ----------------------------------------------------------------------------- training / scoring
def _anomaly(bundle_or_parts: dict, X: np.ndarray) -> np.ndarray:
    raw = -bundle_or_parts["iso"].score_samples(X)           # higher = more unusual
    lo, hi = bundle_or_parts["iso_lo"], bundle_or_parts["iso_hi"]
    return np.clip((raw - lo) / max(hi - lo, 1e-9), 0, 1)


def _blend(p_clf: np.ndarray, anomaly: np.ndarray) -> np.ndarray:
    return W_CLASSIFIER * p_clf + W_ANOMALY * anomaly


def _metrics(y: np.ndarray, risk: np.ndarray, thr: float) -> dict:
    pred = (risk >= thr).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, pred, labels=[0, 1]).ravel()
    return {
        "precision": round(float(precision_score(y, pred, zero_division=0)), 4),
        "recall": round(float(recall_score(y, pred, zero_division=0)), 4),
        "f1": round(float(f1_score(y, pred, zero_division=0)), 4),
        "roc_auc": round(float(roc_auc_score(y, risk)), 4),
        "pr_auc": round(float(average_precision_score(y, risk)), 4),
        "confusion_matrix": {"tn": int(tn), "fp": int(fp), "fn": int(fn), "tp": int(tp)},
        "threshold": round(float(thr), 4),
    }


def train(
    seed: int = 42,
    n: int = 12000,
    fraud_rate: float = 0.04,
    feedback: Optional[tuple[np.ndarray, np.ndarray]] = None,
    feedback_weight: float = 8.0,
) -> dict:
    """Train both models and return a self-contained bundle (models + metrics + metadata).

    `feedback` = (X, y) of transactions an administrator reviewed (CONFIRMED fraud = 1, DISMISSED = 0).
    They are added to the training set with extra weight (human-in-the-loop learning).
    """
    t0 = time.time()
    raw, y = make_raw(n, fraud_rate, seed)
    X = build_features(raw)
    X_rest, X_te, y_rest, y_te = train_test_split(X, y, test_size=0.25, stratify=y, random_state=seed)
    X_tr, X_va, y_tr, y_va = train_test_split(X_rest, y_rest, test_size=0.2, stratify=y_rest, random_state=seed)

    w = np.ones(len(y_tr))
    if feedback is not None and len(feedback[1]):
        X_tr = np.vstack([X_tr, feedback[0]])
        y_tr = np.concatenate([y_tr, feedback[1]])
        w = np.concatenate([w, np.full(len(feedback[1]), feedback_weight)])

    clf = RandomForestClassifier(
        n_estimators=150, max_depth=10, min_samples_leaf=3, class_weight="balanced_subsample", n_jobs=1, random_state=seed
    )
    clf.fit(X_tr, y_tr, sample_weight=w)

    iso = IsolationForest(n_estimators=150, contamination="auto", random_state=seed)
    iso.fit(X_tr[y_tr == 0])                                  # learn what NORMAL looks like
    raw_tr = -iso.score_samples(X_tr[y_tr == 0])
    parts = {"iso": iso, "iso_lo": float(np.percentile(raw_tr, 5)), "iso_hi": float(np.percentile(raw_tr, 99.8))}

    # choose the alert threshold on the validation set (best F1), never on the test set
    risk_va = _blend(clf.predict_proba(X_va)[:, 1], _anomaly(parts, X_va))
    grid = np.linspace(0.2, 0.9, 71)
    thr = float(grid[int(np.argmax([f1_score(y_va, (risk_va >= t).astype(int), zero_division=0) for t in grid]))])

    p_te, a_te = clf.predict_proba(X_te)[:, 1], _anomaly(parts, X_te)
    risk_te = _blend(p_te, a_te)
    metrics = {
        "ensemble": _metrics(y_te, risk_te, thr),
        "classifier_only_roc_auc": round(float(roc_auc_score(y_te, p_te)), 4),
        "isolation_forest_only_roc_auc": round(float(roc_auc_score(y_te, a_te)), 4),
        "test_size": int(len(y_te)),
        "test_fraud_cases": int(y_te.sum()),
        "train_size": int(len(y_tr)),
        "feedback_samples": int(len(feedback[1])) if feedback is not None else 0,
    }
    importances = sorted(zip(FEATURE_NAMES, map(float, clf.feature_importances_)), key=lambda kv: -kv[1])
    return {
        "name": "fraud",
        "version": time.strftime("%Y%m%d-%H%M%S"),
        "trained_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "seconds": round(time.time() - t0, 2),
        "algorithms": "RandomForestClassifier + IsolationForest (blend 0.7 / 0.3)",
        "clf": clf,
        **parts,
        "threshold": thr,
        "feature_names": FEATURE_NAMES,
        "importances": [{"feature": k, "importance": round(v, 4)} for k, v in importances],
        "metrics": metrics,
    }


def score(bundle: dict, raw: dict) -> dict:
    """Score one or many payment contexts. Returns arrays: risk, p_classifier, anomaly, features."""
    X = build_features(raw)
    p = bundle["clf"].predict_proba(X)[:, 1]
    a = _anomaly(bundle, X)
    risk = _blend(p, a)
    return {"risk": risk, "p_classifier": p, "anomaly": a, "features": X, "flagged": risk >= bundle["threshold"]}


def explain(raw: dict) -> list[str]:
    """Human-readable reason codes (shown to the reviewing administrator). Rule thresholds mirror the fraud patterns."""
    g = {k: float(np.atleast_1d(v)[0]) for k, v in raw.items()}
    avg = g["user_avg"] if g["n_history"] > 0 else g["amount"]
    ratio = g["amount"] / max(avg, 1.0)
    bal_frac = min(g["amount"] / max(g["balance_before"], g["amount"], 1.0), 1.0)
    found: list[tuple[float, str]] = []
    if g["n_history"] > 0 and ratio >= 4:
        found.append((ratio / 4, f"Amount is {ratio:.1f}x this user's usual payment"))
    if g["n10"] >= 3:
        found.append((g["n10"] / 3, f"{int(g['n10'])} payments in the last 10 minutes"))
    elif g["n1h"] >= 6:
        found.append((g["n1h"] / 6, f"{int(g['n1h'])} payments in the last hour"))
    if g["is_new"] >= 0.5:
        found.append((1.0, "First payment to this recipient"))
    if g["hour"] <= 4 or g["hour"] >= 23:
        found.append((1.2, f"Unusual time of day ({int(g['hour']):02d}:00)"))
    if bal_frac >= 0.8:
        found.append((bal_frac * 2, f"Sends {bal_frac * 100:.0f}% of the available balance"))
    if g["dest_age_h"] < 24:
        found.append((1.5, "Recipient account is less than a day old"))
    if g["n_history"] < 3:
        found.append((0.8, "Very little payment history for this user"))
    found.sort(key=lambda t: -t[0])
    return [text for _, text in found[:4]]
