"""Prometheus metrics. Each process (API, publisher, worker) exposes its own registry."""
from prometheus_client import Counter, Gauge, Histogram

HTTP_REQUESTS = Counter("http_requests_total", "HTTP requests", ["method", "path", "status"])
HTTP_LATENCY = Histogram(
    "http_request_duration_seconds",
    "HTTP request latency",
    ["method", "path"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10),
)

TRANSFERS = Counter("ledger_transfers_total", "Transfers by final status", ["status"])
POSTING_SECONDS = Histogram(
    "ledger_posting_seconds",
    "Time from transfer creation to posting",
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30),
)
TX_RETRIES = Counter("ledger_tx_retries_total", "Transient DB conflicts that were retried")
IDEMPOTENT_REPLAYS = Counter("ledger_idempotent_replays_total", "Duplicate requests answered from stored result")

OUTBOX_PENDING = Gauge("outbox_pending_events", "Outbox events not yet published")
OUTBOX_LAG = Gauge("outbox_lag_seconds", "Age of the oldest unpublished outbox event")
OUTBOX_PUBLISHED = Counter("outbox_published_total", "Outbox events published to the bus")
CONSUMER_EVENTS = Counter("consumer_events_total", "Consumed events by result", ["result"])
DEAD_LETTERS = Counter("consumer_dead_letters_total", "Events moved to the dead-letter table")

ORDERS = Counter("store_orders_total", "Orders by outcome", ["status"])
STOCK_REJECTIONS = Counter("store_out_of_stock_total", "Checkouts rejected because stock ran out")

FRAUD_SCORED = Counter("ai_fraud_scored_total", "Payments scored by the fraud model")
FRAUD_FLAGGED = Counter("ai_fraud_flagged_total", "Payments flagged as suspicious")
AI_ERRORS = Counter("ai_errors_total", "AI scoring/inference failures (the payment itself is never affected)", ["where"])
