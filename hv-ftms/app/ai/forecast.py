"""Demand forecasting for inventory.

One global GradientBoostingRegressor is trained across all products on normalised daily-sales features:
lags (1, 2, 7, 14 days), rolling means/std, day-of-week (circular), and a trend index.
Forecasts are produced recursively for the next 14 days and turned into restock advice (days of stock left,
suggested reorder quantity with a 20% safety margin).

Evaluation uses a time-based hold-out (last 14 days, true multi-step forecasts) against two baselines:
seasonal-naive (same weekday last week) and a 7-day moving average.

History = deterministic SYNTHETIC sales (weekly seasonality + trend + noise) plus real orders added on top.
No database or web dependencies in this module.
"""
from __future__ import annotations

import datetime as dt
import zlib

import numpy as np
from sklearn.ensemble import GradientBoostingRegressor

HORIZON = 14
MIN_HISTORY = 29
SAFETY = 1.2
CATEGORY_WEEKEND = {"Groceries": 0.35, "Dairy": 0.25, "Snacks": 0.4, "Beverages": 0.3, "Household": 0.2,
                    "Electronics": 0.15, "Fashion": 0.35, "Books": 0.1}


def synthetic_history(sku: str, category: str, price: float, days: int, end: dt.date) -> np.ndarray:
    """Daily units sold for the `days` days up to and including `end`. Deterministic per SKU."""
    r = np.random.default_rng(zlib.crc32(sku.encode()))
    base = float(np.clip(40.0 / (max(price, 20.0) / 100.0) ** 0.6, 1.5, 60.0)) * r.uniform(0.6, 1.4)
    weekend = CATEGORY_WEEKEND.get(category, 0.2)
    trend = r.uniform(-0.002, 0.006)
    out = np.zeros(days)
    for i in range(days):
        day = end - dt.timedelta(days=days - 1 - i)
        season = 1.0 + (weekend if day.weekday() >= 5 else 0.0) - (0.1 if day.weekday() == 0 else 0.0)
        out[i] = r.poisson(max(base * season * (1.0 + trend * i), 0.2))
    return out


def _features(series: np.ndarray, t: int, day: dt.date) -> np.ndarray:
    """Feature row for predicting series[t] using only values before t."""
    w7, w28 = series[max(t - 7, 0):t], series[max(t - 28, 0):t]
    scale = max(float(w28.mean()), 1.0)
    lag = lambda k: series[t - k] / scale if t - k >= 0 else w28.mean() / scale  # noqa: E731
    dow = 2 * np.pi * day.weekday() / 7.0
    return np.array([lag(1), lag(2), lag(7), lag(14), w7.mean() / scale, float(w7.std()) / scale,
                     np.sin(dow), np.cos(dow), t / 365.0, scale])


def _scale(series: np.ndarray, t: int) -> float:
    return max(float(series[max(t - 28, 0):t].mean()), 1.0)


def build_training(histories: list[np.ndarray], end: dt.date) -> tuple[np.ndarray, np.ndarray]:
    X, y = [], []
    for s in histories:
        D = len(s)
        for t in range(28, D):
            day = end - dt.timedelta(days=D - 1 - t)
            X.append(_features(s, t, day))
            y.append(s[t] / _scale(s, t))
    return np.array(X), np.array(y)


def forecast(model: GradientBoostingRegressor, histories: list[np.ndarray], end: dt.date, horizon: int = HORIZON) -> np.ndarray:
    """Recursive multi-step forecast for every series at once. Returns (n_series, horizon) of expected units/day."""
    series = [h.astype(float).copy() for h in histories]
    out = np.zeros((len(series), horizon))
    for step in range(horizon):
        day = end + dt.timedelta(days=step + 1)
        rows = np.array([_features(s, len(s), day) for s in series])
        scales = np.array([_scale(s, len(s)) for s in series])
        pred = np.maximum(model.predict(rows), 0.0) * scales
        for i, s in enumerate(series):
            series[i] = np.append(s, pred[i])
        out[:, step] = pred
    return out


def _errors(actual: np.ndarray, pred: np.ndarray) -> dict:
    err = pred - actual
    return {
        "mae": round(float(np.abs(err).mean()), 3),
        "rmse": round(float(np.sqrt((err ** 2).mean())), 3),
        "wape": round(float(np.abs(err).sum() / max(actual.sum(), 1.0)), 4),     # weighted absolute % error
    }


def train(products: list[dict], end: dt.date | None = None, history_days: int = 120, seed: int = 42) -> dict:
    """`products`: [{"sku","category","price", optional "real": np.ndarray of daily real sales aligned to history}]."""
    import time

    t0 = time.time()
    end = end or dt.date.today() - dt.timedelta(days=1)
    hist = []
    for p in products:
        s = synthetic_history(p["sku"], p["category"], float(p["price"]), history_days, end)
        real = p.get("real")
        if real is not None:
            s = s + real[-history_days:]
        hist.append(s)

    def fit(histories, e):
        X, y = build_training(histories, e)
        return GradientBoostingRegressor(n_estimators=250, max_depth=3, learning_rate=0.05, subsample=0.8, random_state=seed).fit(X, y)

    # honest evaluation: train on everything except the last 14 days, forecast those 14 days, compare to the truth
    cut_end = end - dt.timedelta(days=HORIZON)
    train_h = [h[:-HORIZON] for h in hist]
    ev_model = fit(train_h, cut_end)
    pred = forecast(ev_model, train_h, cut_end, HORIZON)
    actual = np.array([h[-HORIZON:] for h in hist])
    naive = np.array([np.tile(h[-HORIZON - 7:-HORIZON], 2)[:HORIZON] for h in hist])          # same weekday last week
    ma7 = np.array([np.full(HORIZON, h[-HORIZON - 7:-HORIZON].mean()) for h in hist])
    m_model, m_naive, m_ma = _errors(actual, pred), _errors(actual, naive), _errors(actual, ma7)
    metrics = {
        "model": m_model,
        "baseline_seasonal_naive": m_naive,
        "baseline_moving_average_7d": m_ma,
        "wape_improvement_vs_naive_pct": round(100 * (1 - m_model["wape"] / max(m_naive["wape"], 1e-9)), 1),
        "wape_improvement_vs_moving_average_pct": round(100 * (1 - m_model["wape"] / max(m_ma["wape"], 1e-9)), 1),
        "products": len(products),
        "holdout_days": HORIZON,
        "training_rows": int(sum(max(len(h) - HORIZON - 28, 0) for h in hist)),
    }
    final = fit(hist, end)
    return {
        "name": "forecast",
        "version": time.strftime("%Y%m%d-%H%M%S"),
        "trained_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "seconds": round(time.time() - t0, 2),
        "algorithms": "Global GradientBoostingRegressor (lags, rolling stats, weekday, trend), recursive 14-day forecast",
        "model": final,
        "history_days": history_days,
        "metrics": metrics,
    }


def advice(daily_forecast: np.ndarray, stock: int) -> dict:
    """Turn a 14-day forecast into restock advice."""
    daily = float(daily_forecast.mean()) if len(daily_forecast) else 0.0
    demand = float(daily_forecast.sum())
    days_left = (stock / daily) if daily > 0.05 else float("inf")
    reorder = int(max(0, np.ceil(demand * SAFETY - stock)))
    if days_left < 3:
        level = "CRITICAL"
    elif days_left < 7:
        level = "LOW"
    elif days_left > 60:
        level = "OVERSTOCK"
    else:
        level = "OK"
    return {
        "expected_daily_demand": round(daily, 2),
        "expected_demand_14d": round(demand, 1),
        "days_of_stock_left": None if days_left == float("inf") else round(days_left, 1),
        "suggested_reorder_qty": reorder,
        "stock_level": level,
    }
