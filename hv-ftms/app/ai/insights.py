"""Spending insights: customer segmentation (KMeans) + spending trend (linear regression) + unusual-month detection.

* Segmentation  : each user is described by 8 behaviour features (monthly spend, basket size, category shares,
                  night-time share, transfer share). Features are standardised, KMeans picks the segment, and k is
                  chosen automatically with the silhouette score (k = 3..6).
* Persona names : each cluster is named from its strongest standardised features (so names always match the data).
* Trend         : least-squares line over the last months -> direction, % change, next-month forecast.
* Unusual month : a month is flagged when it is more than 2 standard deviations away from the user's own average.

Training users are SYNTHETIC archetypes. No database or web dependencies in this module.
"""
from __future__ import annotations

import time

import numpy as np
from sklearn.cluster import KMeans
from sklearn.metrics import adjusted_rand_score, silhouette_score
from sklearn.preprocessing import StandardScaler

CATEGORIES = ["Groceries", "Dairy", "Snacks", "Beverages", "Household", "Electronics", "Fashion", "Books"]
FEATURES = ["monthly_spend_log", "avg_order_log", "orders_per_month", "essentials_share", "snack_bev_share",
            "tech_fashion_share", "night_share", "transfer_share"]

# archetype -> (monthly spend, avg order, orders/month, essentials, snack+bev, tech+fashion, night share, transfer share)
ARCHETYPES = {
    "family_planner": (14000, 900, 16, 0.78, 0.08, 0.04, 0.03, 0.10),
    "snack_lover": (3500, 160, 22, 0.20, 0.62, 0.03, 0.18, 0.08),
    "tech_enthusiast": (11000, 2600, 5, 0.06, 0.08, 0.72, 0.15, 0.12),
    "bargain_hunter": (2500, 220, 9, 0.50, 0.20, 0.05, 0.05, 0.06),
    "heavy_sender": (7000, 600, 6, 0.25, 0.08, 0.10, 0.10, 0.70),
}


def category_group(category: str) -> str:
    if category in ("Groceries", "Dairy", "Household"):
        return "essentials"
    if category in ("Snacks", "Beverages"):
        return "snack_bev"
    if category in ("Electronics", "Fashion"):
        return "tech_fashion"
    return "other"


def make_users(n: int = 600, seed: int = 42) -> tuple[np.ndarray, np.ndarray]:
    r = np.random.default_rng(seed)
    names = list(ARCHETYPES)
    labels = r.integers(0, len(names), n)
    rows = []
    for lab in labels:
        spend, order, per_month, ess, snk, tech, night, xfer = ARCHETYPES[names[lab]]
        rows.append([
            np.log1p(spend * r.lognormal(0, 0.35)), np.log1p(order * r.lognormal(0, 0.3)),
            max(per_month * r.lognormal(0, 0.3), 0.5),
            float(np.clip(ess + r.normal(0, 0.08), 0, 1)), float(np.clip(snk + r.normal(0, 0.07), 0, 1)),
            float(np.clip(tech + r.normal(0, 0.07), 0, 1)), float(np.clip(night + r.normal(0, 0.04), 0, 1)),
            float(np.clip(xfer + r.normal(0, 0.05), 0, 1)),
        ])
    return np.array(rows), labels


def user_features(monthly_spend: float, orders: int, order_total: float, group_spend: dict[str, float],
                  night_txns: int, total_txns: int, transfer_spend: float, months: float = 1.0) -> np.ndarray:
    """Build one feature row from real activity (same layout as training)."""
    shop = max(sum(group_spend.values()), 1.0)
    return np.array([
        np.log1p(max(monthly_spend, 0.0)),
        np.log1p(order_total / max(orders, 1)),
        max(orders / max(months, 0.25), 0.5),
        group_spend.get("essentials", 0.0) / shop,
        group_spend.get("snack_bev", 0.0) / shop,
        group_spend.get("tech_fashion", 0.0) / shop,
        night_txns / max(total_txns, 1),
        transfer_spend / max(monthly_spend * months, 1.0),
    ])


def _name_cluster(z: np.ndarray) -> str:
    """Name a cluster from its centre (in standardised units)."""
    f = dict(zip(FEATURES, z))
    if f["transfer_share"] > 1.0:
        return "Frequent Sender"
    if f["tech_fashion_share"] > 1.0:
        return "Tech & Fashion Enthusiast"
    if f["snack_bev_share"] > 1.0 and f["orders_per_month"] > 0:
        return "Snack & Beverage Lover"
    if f["essentials_share"] > 0.8 and f["monthly_spend_log"] > 0:
        return "Household Planner"
    if f["monthly_spend_log"] < -0.4:
        return "Budget Conscious"
    return "Balanced Shopper"


def train(seed: int = 42, n: int = 600) -> dict:
    t0 = time.time()
    X, true = make_users(n, seed)
    scaler = StandardScaler().fit(X)
    Z = scaler.transform(X)
    best = None
    scores = {}
    for k in range(3, 7):
        km = KMeans(n_clusters=k, n_init=10, random_state=seed).fit(Z)
        s = float(silhouette_score(Z, km.labels_))
        scores[k] = round(s, 4)
        if best is None or s > best[0]:
            best = (s, k, km)
    s, k, km = best
    centres = km.cluster_centers_
    names: list[str] = []
    for c in centres:
        base, name, i = _name_cluster(c), None, 2
        name = base
        while name in names:                               # keep persona names unique
            name, i = f"{base} {i}", i + 1
        names.append(name)
    return {
        "name": "insights",
        "version": time.strftime("%Y%m%d-%H%M%S"),
        "trained_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "seconds": round(time.time() - t0, 2),
        "algorithms": "StandardScaler + KMeans (k by silhouette) + linear-regression trend + 2-sigma anomaly months",
        "scaler": scaler,
        "kmeans": km,
        "personas": names,
        "metrics": {
            "chosen_k": k,
            "silhouette": round(s, 4),
            "silhouette_by_k": scores,
            "adjusted_rand_vs_true_archetypes": round(float(adjusted_rand_score(true, km.labels_)), 4),
            "users": int(n),
        },
    }


def segment(bundle: dict, feats: np.ndarray) -> dict:
    z = bundle["scaler"].transform(feats.reshape(1, -1))
    km = bundle["kmeans"]
    d = np.linalg.norm(km.cluster_centers_ - z, axis=1)
    c = int(np.argmin(d))
    conf = float(1.0 - d[c] / max(d.sum(), 1e-9) * len(d) / (len(d) - 1)) if len(d) > 1 else 1.0
    centre = km.cluster_centers_[c]
    top = np.argsort(-np.abs(z[0] - 0))[:2]
    traits = [f"{FEATURES[i].replace('_', ' ')} {'high' if z[0][i] > 0 else 'low'}" for i in top]
    return {"cluster": c, "persona": bundle["personas"][c], "confidence": round(max(min(conf, 1.0), 0.0), 2), "traits": traits,
            "centre_distance": round(float(d[c]), 3), "_centre": centre.tolist()}


def trend(monthly: list[float]) -> dict:
    """monthly: oldest -> newest totals. Unusual months are found with a robust (median/MAD) score and are
    EXCLUDED from the trend line, so one big purchase does not look like a spending trend."""
    y = np.array(monthly, dtype=float)
    n = len(y)
    if n < 2:
        return {"direction": "not enough data", "change_pct": 0.0, "next_month": float(y[-1]) if n else 0.0, "unusual_months": [], "r2": 0.0}
    unusual: list[int] = []
    if n >= 4:
        med = float(np.median(y))
        mad = float(np.median(np.abs(y - med))) * 1.4826
        scale = max(mad, 0.05 * max(med, 1.0))
        unusual = [int(i) for i in range(n) if abs(y[i] - med) / scale > 3.5]
    keep = np.array([i not in unusual for i in range(n)])
    if keep.sum() < 2:
        keep = np.ones(n, dtype=bool)
    x = np.arange(n)
    slope, intercept = np.polyfit(x[keep], y[keep], 1)
    fit = slope * x + intercept
    avg = float(y[keep].mean())
    change = float(slope * (n - 1) / max(avg, 1.0) * 100)
    direction = "rising" if change > 8 else "falling" if change < -8 else "steady"
    ss_res, ss_tot = float(((y[keep] - fit[keep]) ** 2).sum()), float(((y[keep] - avg) ** 2).sum())
    return {"direction": direction, "change_pct": round(change, 1), "next_month": round(max(float(slope * n + intercept), 0.0), 2),
            "unusual_months": unusual, "r2": round(1 - ss_res / ss_tot, 3) if ss_tot > 0 else 0.0}
