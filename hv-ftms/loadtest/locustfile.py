"""Repeatable load test for the transfer API (synthetic data only).

Run headless for the 10-minute controlled test from the synopsis (section 5.5):

    locust -f loadtest/locustfile.py --host http://localhost:8000 \
           --headless -u 100 -r 10 -t 10m --csv results/run1

Each simulated user registers (receiving simulated funds), then browses the shop, places orders (stock + payment
in one transaction) and transfers to other users.
~5% of requests deliberately replay an earlier Idempotency-Key to prove duplicates are never double-posted.

Environment: ADMIN_USERNAME / ADMIN_PASSWORD  -> a final reconciliation check is run when the test stops.
"""
import os
import random
import uuid
from decimal import Decimal

from locust import HttpUser, between, events, task

PRODUCTS: list[dict] = []  # catalogue loaded once per worker
ACCOUNT_POOL: list[str] = []  # destination accounts shared between simulated users
STATS = {"replay_mismatch": 0, "replays": 0, "oversold": 0}


class Customer(HttpUser):
    wait_time = between(0.05, 0.3)

    def on_start(self):
        name = "lt" + uuid.uuid4().hex[:12]
        with self.client.post("/api/auth/register", json={"username": name, "password": "LoadTest#123"}, name="register", catch_response=True) as r:
            if r.status_code != 201:
                r.failure(f"register failed: {r.status_code}")
                self.stop()
                return
            token = r.json()["access_token"]
        self.headers = {"Authorization": f"Bearer {token}"}
        self.account = self.client.get("/api/accounts", headers=self.headers, name="accounts").json()[0]["account_number"]
        ACCOUNT_POOL.append(self.account)
        self.last = None  # (key, body, reference)
        self.last_order = None  # (key, body, reference)
        if not PRODUCTS:
            r = self.client.get("/api/store/products?limit=200", name="GET /api/store/products")
            if r.status_code == 200:
                PRODUCTS.extend(r.json())

    def _dest(self):
        others = [a for a in ACCOUNT_POOL if a != self.account]
        return random.choice(others) if others else None

    @task(10)
    def transfer(self):
        dest = self._dest()
        if not dest:
            return
        body = {"source_account": self.account, "destination_account": dest, "amount": f"{random.randint(1, 500)}.{random.randint(0, 99):02d}"}
        key = uuid.uuid4().hex
        with self.client.post("/api/transfers", json=body, headers={**self.headers, "Idempotency-Key": key}, name="POST /api/transfers", catch_response=True) as r:
            if r.status_code in (201, 422):  # 422 = business failure (insufficient funds) is a valid outcome
                r.success()
                self.last = (key, body, r.json().get("reference"))
            else:
                r.failure(f"unexpected status {r.status_code}")

    @task(1)
    def replay_same_key(self):
        """Retry an earlier request. Must return the SAME transfer, never create a second one."""
        if not self.last:
            return
        key, body, ref = self.last
        with self.client.post("/api/transfers", json=body, headers={**self.headers, "Idempotency-Key": key}, name="POST /api/transfers (replay)", catch_response=True) as r:
            STATS["replays"] += 1
            if r.status_code == 200 and r.json().get("reference") == ref:
                r.success()
            else:
                STATS["replay_mismatch"] += 1
                r.failure(f"replay not idempotent: {r.status_code}")

    @task(8)
    def checkout(self):
        """Buy 1-3 random products. 201 = placed; 409 = sold out and 422 = low balance are valid business outcomes."""
        if not PRODUCTS:
            return
        picks = random.sample(PRODUCTS, k=min(len(PRODUCTS), random.randint(1, 3)))
        body = {"source_account": self.account, "items": [{"product_id": p["id"], "quantity": random.randint(1, 3)} for p in picks]}
        key = uuid.uuid4().hex
        with self.client.post("/api/store/orders", json=body, headers={**self.headers, "Idempotency-Key": key}, name="POST /api/store/orders", catch_response=True) as r:
            if r.status_code in (201, 409, 422):
                r.success()
                if r.status_code == 201:
                    self.last_order = (key, body, r.json()["reference"])
            else:
                r.failure(f"unexpected status {r.status_code}")

    @task(1)
    def replay_order(self):
        if not self.last_order:
            return
        key, body, ref = self.last_order
        with self.client.post("/api/store/orders", json=body, headers={**self.headers, "Idempotency-Key": key}, name="POST /api/store/orders (replay)", catch_response=True) as r:
            STATS["replays"] += 1
            if r.status_code == 200 and r.json().get("reference") == ref:
                r.success()
            else:
                STATS["replay_mismatch"] += 1
                r.failure(f"order replay not idempotent: {r.status_code}")

    @task(6)
    def browse_catalogue(self):
        qs = random.choice(["", "?category=Groceries", "?category=Electronics", "?q=milk", "?q=cable"])
        self.client.get("/api/store/products" + qs, name="GET /api/store/products")

    @task(2)
    def view_orders(self):
        self.client.get("/api/store/orders?limit=10", headers=self.headers, name="GET /api/store/orders")

    @task(2)
    def view_history(self):
        self.client.get("/api/transfers?limit=10", headers=self.headers, name="GET /api/transfers")

    @task(1)
    def view_accounts(self):
        self.client.get("/api/accounts", headers=self.headers, name="GET /api/accounts")


@events.test_start.add_listener
def restock(environment, **_):
    """Top up stock so the run measures throughput, not the moment the demo catalogue sells out."""
    import requests

    host = environment.host
    user, pwd = os.getenv("ADMIN_USERNAME", "admin"), os.getenv("ADMIN_PASSWORD", "Admin@12345")
    try:
        tok = requests.post(f"{host}/api/auth/login", json={"username": user, "password": pwd}, timeout=15).json()["access_token"]
        h = {"Authorization": f"Bearer {tok}"}
        for p in requests.get(f"{host}/api/store/admin/products?limit=500", headers=h, timeout=30).json():
            requests.patch(f"{host}/api/store/products/{p['id']}", json={"add_stock": 100000}, headers=h, timeout=15)
        print("[loadtest] catalogue restocked (+100000 per product)")
    except Exception as exc:  # pragma: no cover
        print(f"[loadtest] restock skipped: {exc}")


@events.test_stop.add_listener
def final_checks(environment, **_):
    print(f"\n[loadtest] replays sent: {STATS['replays']}, idempotency violations: {STATS['replay_mismatch']}")
    import requests

    host = environment.host
    user, pwd = os.getenv("ADMIN_USERNAME", "admin"), os.getenv("ADMIN_PASSWORD", "Admin@12345")
    try:
        tok = requests.post(f"{host}/api/auth/login", json={"username": user, "password": pwd}, timeout=15).json()["access_token"]
        h = {"Authorization": f"Bearer {tok}"}
        rc = requests.get(f"{host}/api/admin/reconciliation", headers=h, timeout=120).json()
        m = requests.get(f"{host}/api/admin/metrics", headers=h, timeout=30).json()
        print(f"[loadtest] reconciliation ok={rc['ok']} accounts={rc['checked_accounts']} "
              f"mismatches={len(rc['account_mismatches'])} unbalanced={len(rc['unbalanced_transfers'])} "
              f"global_sum={Decimal(rc['global_balance_sum'])}")
        print(f"[loadtest] outbox pending={m['outbox_pending']} lag={m['outbox_lag_seconds']}s dead_letters={m['dead_letters_open']}")
        if not rc["ok"] or STATS["replay_mismatch"]:
            environment.process_exit_code = 2
    except Exception as exc:  # pragma: no cover
        print(f"[loadtest] could not run final checks: {exc}")
