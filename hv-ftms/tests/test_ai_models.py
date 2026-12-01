"""Tests for the machine-learning models themselves. They need only numpy / scikit-learn (no web or database),
so they can be run on their own:  pytest --noconftest tests/test_ai_models.py

Thresholds are deliberately a little below the measured values so the tests are stable, but high enough to fail if a
model breaks (for example if it stops beating its baseline).
"""
import ast
import datetime as dt
from pathlib import Path

import numpy as np
import pytest

from app.ai import assistant, forecast, fraud, insights, recommender


def _demo_catalogue() -> dict:
    src = (Path(__file__).parent.parent / "app" / "catalogue.py").read_text()
    start = src.index("DEMO_PRODUCTS = [")
    rows = ast.literal_eval(src[start:src.index("\n]\n", start) + 3].split("=", 1)[1].strip())
    return {sku: {"name": n, "category": c, "description": d, "price": float(p)} for sku, n, c, p, _e, d in rows}


# ----------------------------------------------------------------------------- fraud
@pytest.fixture(scope="module")
def fraud_bundle():
    return fraud.train(seed=42)


def _ctx(**kw):
    base = dict(amount=500, user_avg=600, user_std=250, hour=14, n10=0, n1h=0, is_new=0, dest_age_h=2000, balance_before=10000, n_history=30)
    base.update(kw)
    return base


def test_fraud_model_metrics_on_held_out_test_set(fraud_bundle):
    m = fraud_bundle["metrics"]["ensemble"]
    assert m["roc_auc"] > 0.97
    assert m["precision"] > 0.8 and m["recall"] > 0.7
    assert fraud_bundle["metrics"]["test_fraud_cases"] >= 100


def test_ensemble_beats_or_matches_each_single_model(fraud_bundle):
    m = fraud_bundle["metrics"]
    assert m["ensemble"]["roc_auc"] >= m["isolation_forest_only_roc_auc"]
    assert m["isolation_forest_only_roc_auc"] > 0.9  # the unsupervised model alone already separates fraud well


def test_normal_payments_pass_and_fraud_patterns_are_flagged(fraud_bundle):
    ok = fraud.score(fraud_bundle, _ctx())
    assert not ok["flagged"][0] and ok["risk"][0] < 0.3
    drain = fraud.score(fraud_bundle, _ctx(amount=9500, is_new=1, dest_age_h=1, hour=2))
    spike = fraud.score(fraud_bundle, _ctx(amount=7000, is_new=1, dest_age_h=300))
    burst = fraud.score(fraud_bundle, _ctx(amount=1200, n10=6, n1h=8, is_new=1, dest_age_h=2))
    assert drain["flagged"][0] and spike["flagged"][0] and burst["flagged"][0]


def test_first_time_user_is_not_treated_as_fraud(fraud_bundle):
    first_order = fraud.score(fraud_bundle, _ctx(amount=649, user_avg=0, user_std=0, n_history=0))
    assert not first_order["flagged"][0]


def test_scoring_is_batch_consistent(fraud_bundle):
    raws = [_ctx(amount=a) for a in (100, 600, 9000)]
    merged = {k: [r[k] for r in raws] for k in raws[0]}
    batch = fraud.score(fraud_bundle, merged)["risk"]
    single = [fraud.score(fraud_bundle, r)["risk"][0] for r in raws]
    assert np.allclose(batch, single)


def test_explanations_name_the_real_reasons():
    reasons = " | ".join(fraud.explain(_ctx(amount=9500, is_new=1, dest_age_h=1, hour=2, n10=4)))
    assert "usual payment" in reasons and "balance" in reasons
    assert fraud.explain(_ctx()) == []


def test_admin_feedback_changes_the_training_set():
    X = fraud.build_features(_ctx(amount=800))
    b = fraud.train(seed=1, n=3000, feedback=(X, np.array([1])))
    assert b["metrics"]["feedback_samples"] == 1


def test_same_seed_gives_same_model():
    a, b = fraud.train(seed=3, n=3000), fraud.train(seed=3, n=3000)
    assert a["metrics"]["ensemble"] == b["metrics"]["ensemble"]


# ----------------------------------------------------------------------------- recommender
@pytest.fixture(scope="module")
def reco_bundle():
    return recommender.train(_demo_catalogue())


def test_recommender_beats_popularity_baseline(reco_bundle):
    m = reco_bundle["metrics"]
    assert m["hit_rate"] > m["popularity_baseline_hit_rate"] * 1.3
    assert m["hit_rate"] > 0.5


def test_recommendations_are_sensible(reco_bundle):
    rec = reco_bundle["model"]
    cat = _demo_catalogue()
    got = [k for k, _ in rec.for_items(["ELE-002", "ELE-001"], k=4)]
    assert sum(cat[k]["category"] in ("Electronics", "Books") for k in got) >= 3
    assert "ELE-002" not in got and "ELE-001" not in got            # never recommends what is already owned
    sim = [k for k, _ in rec.similar("DAI-001", k=4)]
    assert "DAI-001" not in sim and len(sim) == 4


def test_cold_start_users_get_popular_items(reco_bundle):
    rec = reco_bundle["model"]
    assert len(rec.for_items([], k=5)) == 5 and len(rec.similar("UNKNOWN-SKU", k=3)) == 3


# ----------------------------------------------------------------------------- forecast
@pytest.fixture(scope="module")
def forecast_bundle():
    prods = [{"sku": k, "category": v["category"], "price": v["price"]} for k, v in _demo_catalogue().items()]
    return forecast.train(prods)


def test_forecast_beats_both_baselines(forecast_bundle):
    m = forecast_bundle["metrics"]
    assert m["model"]["wape"] < m["baseline_seasonal_naive"]["wape"]
    assert m["model"]["wape"] < m["baseline_moving_average_7d"]["wape"]
    assert m["model"]["wape"] < 0.2


def test_forecast_shape_and_restock_advice(forecast_bundle):
    end = dt.date.today() - dt.timedelta(days=1)
    hist = [forecast.synthetic_history("GRO-001", "Groceries", 649.0, 120, end)]
    fc = forecast.forecast(forecast_bundle["model"], hist, end)
    assert fc.shape == (1, forecast.HORIZON) and (fc >= 0).all()
    low = forecast.advice(fc[0], stock=5)
    assert low["stock_level"] == "CRITICAL" and low["suggested_reorder_qty"] > 0
    plenty = forecast.advice(fc[0], stock=100000)
    assert plenty["stock_level"] == "OVERSTOCK" and plenty["suggested_reorder_qty"] == 0


# ----------------------------------------------------------------------------- insights
@pytest.fixture(scope="module")
def insights_bundle():
    return insights.train()


def test_segmentation_recovers_the_true_groups(insights_bundle):
    m = insights_bundle["metrics"]
    assert m["silhouette"] > 0.4 and 3 <= m["chosen_k"] <= 6
    assert m["adjusted_rand_vs_true_archetypes"] > 0.8
    assert len(set(insights_bundle["personas"])) == len(insights_bundle["personas"])  # unique names


def test_a_tech_shopper_is_named_correctly(insights_bundle):
    spend, order, pm, ess, snk, tech, night, xfer = insights.ARCHETYPES["tech_enthusiast"]
    seg = insights.segment(insights_bundle, np.array([np.log1p(spend), np.log1p(order), pm, ess, snk, tech, night, xfer]))
    assert "Tech" in seg["persona"]


def test_trend_direction_and_robustness_to_one_off_spikes():
    assert insights.trend([4000, 4200, 4600, 5100, 5400, 6000])["direction"] == "rising"
    assert insights.trend([8000, 7500, 6900, 6200, 5800, 5100])["direction"] == "falling"
    spike = insights.trend([5000, 5100, 4900, 5050, 15000, 5000])
    assert spike["direction"] == "steady" and spike["unusual_months"] == [4]   # one big purchase is not a trend
    assert insights.trend([100])["direction"] == "not enough data"


# ----------------------------------------------------------------------------- assistant
@pytest.fixture(scope="module")
def assistant_bundle():
    return assistant.train()


def test_assistant_accuracy_on_unseen_phrasings(assistant_bundle):
    m = assistant_bundle["metrics"]
    assert m["heldout_accuracy"] > 0.85 and m["heldout_macro_f1"] > 0.85
    assert m["out_of_scope_rejected"] >= 0.75


@pytest.mark.parametrize("text,intent", [
    ("whats my balence", "check_balance"), ("show my recent transactions", "recent_transactions"), ("track my order", "order_status"),
    ("recommend something for me", "recommend_products"), ("how much did i spend this month", "spending_summary"),
    ("i wanna buy some milk", "search_product"), ("thanks!", "goodbye"),
])
def test_assistant_understands_common_requests(assistant_bundle, text, intent):
    assert assistant.classify(assistant_bundle, text)[0] == intent


def test_assistant_refuses_to_guess_off_topic(assistant_bundle):
    assert assistant.classify(assistant_bundle, "what is the weather today")[0] == "unknown"


def test_entity_extraction():
    names = {"bluetooth earbuds": "ELE-002", "full cream milk 1 l": "DAI-001"}
    e = assistant.extract_entities("track ORD-AB12CD34EF and send ₹2,500 for earbud", names)
    assert e["order_reference"] == "ORD-AB12CD34EF" and e["amount"] == 2500.0 and e["product_key"] == "ELE-002"
    assert assistant.extract_entities("do you have mlk", names).get("product_key") == "DAI-001"  # typo tolerance
