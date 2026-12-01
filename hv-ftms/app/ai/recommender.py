"""Hybrid product recommender.

Collaborative filtering  : item-item cosine similarity from "bought together" baskets (people who bought X also bought Y).
Content-based filtering  : TF-IDF over product name + category + description (solves the cold start for new products).
Hybrid score             : 0.7 * collaborative + 0.3 * content, plus a small popularity prior.

Evaluated offline with leave-one-out on held-out baskets (hit-rate@5 and MRR) against a "most popular" baseline.
Baskets come from real orders plus synthetic shopper personas so the demo works from day one.
No database or web dependencies in this module.
"""
from __future__ import annotations

import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

W_CF, W_CONTENT, W_POP = 0.7, 0.3, 0.05

# shopper personas -> category preferences (only categories present in the catalogue are used)
PERSONAS = {
    "home_cook": {"Groceries": 0.5, "Dairy": 0.3, "Beverages": 0.1, "Household": 0.1},
    "snacker": {"Snacks": 0.5, "Beverages": 0.3, "Dairy": 0.1, "Groceries": 0.1},
    "techie": {"Electronics": 0.7, "Books": 0.2, "Beverages": 0.1},
    "household_stocker": {"Household": 0.5, "Groceries": 0.3, "Dairy": 0.1, "Snacks": 0.1},
    "style_and_study": {"Fashion": 0.45, "Books": 0.35, "Electronics": 0.2},
}


def make_baskets(catalogue: dict[str, dict], n: int = 1500, seed: int = 42) -> list[list[str]]:
    """Synthetic shopping baskets. `catalogue` maps item key -> {"category": ...}."""
    r = np.random.default_rng(seed)
    by_cat: dict[str, list[str]] = {}
    for key, p in catalogue.items():
        by_cat.setdefault(p["category"], []).append(key)
    keys = list(catalogue)
    if not keys:
        return []
    personas = []
    for prefs in PERSONAS.values():
        cats = {c: w for c, w in prefs.items() if c in by_cat}
        if cats:
            personas.append(cats)
    baskets: list[list[str]] = []
    for _ in range(n):
        if not personas:
            baskets.append(list(r.choice(keys, size=min(len(keys), int(r.integers(2, 5))), replace=False)))
            continue
        prefs = personas[int(r.integers(len(personas)))]
        cats, w = list(prefs), np.array(list(prefs.values()), dtype=float)
        w = w / w.sum()
        size = int(r.integers(2, 6))
        basket: set[str] = set()
        for _ in range(size):
            if r.random() < 0.12:                              # impulse purchase from anywhere
                basket.add(str(r.choice(keys)))
            else:
                items = by_cat[str(r.choice(cats, p=w))]
                zipf = 1.0 / np.arange(1, len(items) + 1)       # some items are far more popular than others
                basket.add(str(r.choice(items, p=zipf / zipf.sum())))
        baskets.append(sorted(basket))
    return baskets


class Recommender:
    def __init__(self) -> None:
        self.keys: list[str] = []
        self.index: dict[str, int] = {}
        self.sim: np.ndarray = np.zeros((0, 0))
        self.pop: np.ndarray = np.zeros(0)
        self.meta: dict[str, dict] = {}

    # ------------------------------------------------------------------ training
    def fit(self, baskets: list[list[str]], catalogue: dict[str, dict]) -> "Recommender":
        self.keys = list(catalogue)
        self.index = {k: i for i, k in enumerate(self.keys)}
        self.meta = {k: {"name": p.get("name", k), "category": p.get("category", "")} for k, p in catalogue.items()}
        n = len(self.keys)
        if n == 0:
            return self
        B = np.zeros((max(len(baskets), 1), n))
        for i, basket in enumerate(baskets):
            for k in set(basket):
                if k in self.index:
                    B[i, self.index[k]] = 1.0
        co = B.T @ B
        norms = np.sqrt(np.maximum(np.diag(co), 1e-9))
        cf = co / np.outer(norms, norms)                          # cosine similarity of purchase vectors
        np.fill_diagonal(cf, 0.0)
        docs = [f"{p.get('name', '')} {p.get('category', '')} {p.get('category', '')} {p.get('description', '') or ''}" for p in catalogue.values()]
        tfidf = TfidfVectorizer(stop_words="english", ngram_range=(1, 2)).fit_transform(docs)
        content = cosine_similarity(tfidf)
        np.fill_diagonal(content, 0.0)
        self.sim = W_CF * cf + W_CONTENT * content
        counts = B.sum(axis=0)
        self.pop = counts / max(counts.max(), 1.0)
        return self

    # ------------------------------------------------------------------ inference
    def _rank(self, scores: np.ndarray, k: int, exclude: set[int]) -> list[tuple[str, float]]:
        order = np.argsort(-scores)
        out = []
        for i in order:
            if int(i) in exclude:
                continue
            out.append((self.keys[int(i)], round(float(scores[i]), 4)))
            if len(out) >= k:
                break
        return out

    def similar(self, key: str, k: int = 5) -> list[tuple[str, float]]:
        if key not in self.index:
            return self.popular(k, exclude=[key])
        i = self.index[key]
        return self._rank(self.sim[i] + W_POP * self.pop, k, {i})

    def for_items(self, keys: list[str], k: int = 5, exclude: list[str] | None = None) -> list[tuple[str, float]]:
        idx = [self.index[x] for x in keys if x in self.index]
        skip = {self.index[x] for x in (exclude or []) if x in self.index} | set(idx)
        if not idx:
            return self.popular(k, exclude=list(exclude or []))
        scores = self.sim[idx].mean(axis=0) + W_POP * self.pop
        return self._rank(scores, k, skip)

    def popular(self, k: int = 5, exclude: list[str] | None = None) -> list[tuple[str, float]]:
        skip = {self.index[x] for x in (exclude or []) if x in self.index}
        return self._rank(self.pop, k, skip)

    # ------------------------------------------------------------------ evaluation
    def evaluate(self, baskets: list[list[str]], k: int = 5, seed: int = 42) -> dict:
        """Leave-one-out: hide one item of each held-out basket, ask for k recommendations, was it found?"""
        r = np.random.default_rng(seed)
        hits = hits_pop = 0
        rr = 0.0
        total = 0
        for basket in baskets:
            items = [b for b in set(basket) if b in self.index]
            if len(items) < 3:
                continue
            hidden = str(r.choice(items))
            rest = [b for b in items if b != hidden]
            recs = [x for x, _ in self.for_items(rest, k=k)]
            pop = [x for x, _ in self.popular(k, exclude=rest)]
            total += 1
            if hidden in recs:
                hits += 1
                rr += 1.0 / (recs.index(hidden) + 1)
            if hidden in pop:
                hits_pop += 1
        if total == 0:
            return {"cases": 0}
        return {
            "k": k,
            "cases": total,
            "hit_rate": round(hits / total, 4),
            "mrr": round(rr / total, 4),
            "popularity_baseline_hit_rate": round(hits_pop / total, 4),
            "lift_over_popularity": round((hits / max(hits_pop, 1)), 2),
        }


def train(catalogue: dict[str, dict], real_baskets: list[list[str]] | None = None, seed: int = 42) -> dict:
    """Fit on synthetic + real baskets; report metrics on held-out synthetic baskets."""
    import time

    t0 = time.time()
    synth = make_baskets(catalogue, n=2000, seed=seed)
    cut = int(len(synth) * 0.8)
    train_b, test_b = synth[:cut], synth[cut:]
    ev = Recommender().fit(train_b + list(real_baskets or []), catalogue)
    metrics = ev.evaluate(test_b, k=5, seed=seed)
    metrics["train_baskets"] = len(train_b) + len(real_baskets or [])
    metrics["real_baskets"] = len(real_baskets or [])
    model = Recommender().fit(synth + list(real_baskets or []), catalogue)   # final model uses all data
    return {
        "name": "recommender",
        "version": time.strftime("%Y%m%d-%H%M%S"),
        "trained_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "seconds": round(time.time() - t0, 2),
        "algorithms": "Item-item cosine CF (0.7) + TF-IDF content similarity (0.3) + popularity prior",
        "model": model,
        "metrics": metrics,
    }
