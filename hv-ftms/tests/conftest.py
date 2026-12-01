import os
import tempfile
import uuid

# Configure BEFORE importing the app: a throw-away SQLite file, cheap bcrypt, in-memory bus.
_tmp = tempfile.mkdtemp(prefix="hvftms-")
os.environ["DATABASE_URL"] = f"sqlite:///{_tmp}/test.db"
os.environ["BCRYPT_ROUNDS"] = "4"
os.environ["BUS_BACKEND"] = "memory"
os.environ["AUTO_CREATE_TABLES"] = "true"
os.environ["SECRET_KEY"] = "test-secret"
os.environ["PRODUCT_CACHE_SECONDS"] = "0"
os.environ["AI_MODEL_DIR"] = f"{_tmp}/models"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app, bootstrap  # noqa: E402


@pytest.fixture(autouse=True)
def clean_db():
    Base.metadata.drop_all(engine)
    bootstrap()
    yield


@pytest.fixture
def client():
    with TestClient(app) as c:
        yield c


@pytest.fixture
def db():
    with SessionLocal() as s:
        yield s


class Actor:
    def __init__(self, client, username, token):
        self.client, self.username, self.token = client, username, token
        self.headers = {"Authorization": f"Bearer {token}"}

    def accounts(self):
        return self.client.get("/api/accounts", headers=self.headers).json()

    @property
    def account(self):
        return self.accounts()[0]["account_number"]

    def balance(self, number=None):
        for a in self.accounts():
            if number is None or a["account_number"] == number:
                return a["balance"]

    def transfer(self, to, amount, key=None, source=None, mode="sync", **extra):
        body = {"source_account": source or self.account, "destination_account": to, "amount": amount, **extra}
        return self.client.post(
            f"/api/transfers?mode={mode}",
            json=body,
            headers={**self.headers, "Idempotency-Key": key or uuid.uuid4().hex},
        )


@pytest.fixture
def make_user(client):
    def _make(name=None):
        name = name or "u" + uuid.uuid4().hex[:8]
        r = client.post("/api/auth/register", json={"username": name, "password": "Passw0rd!x"})
        assert r.status_code == 201, r.text
        return Actor(client, name, r.json()["access_token"])

    return _make


@pytest.fixture
def admin(client):
    r = client.post("/api/auth/login", json={"username": "admin", "password": "Admin@12345"})
    assert r.status_code == 200, r.text
    return Actor(client, "admin", r.json()["access_token"])
