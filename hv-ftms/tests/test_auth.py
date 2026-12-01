def test_register_creates_funded_account(make_user):
    u = make_user()
    accts = u.accounts()
    assert len(accts) == 1
    assert accts[0]["balance"] == "10000.00"


def test_duplicate_username_rejected(client, make_user):
    u = make_user("alice")
    r = client.post("/api/auth/register", json={"username": "alice", "password": "Passw0rd!x"})
    assert r.status_code == 409
    assert u.username == "alice"


def test_login_and_wrong_password(client, make_user):
    make_user("bob")
    ok = client.post("/api/auth/login", json={"username": "bob", "password": "Passw0rd!x"})
    assert ok.status_code == 200 and ok.json()["role"] == "user"
    bad = client.post("/api/auth/login", json={"username": "bob", "password": "wrong-password"})
    assert bad.status_code == 401
    unknown = client.post("/api/auth/login", json={"username": "nobody", "password": "Passw0rd!x"})
    assert unknown.status_code == 401


def test_short_password_rejected(client):
    r = client.post("/api/auth/register", json={"username": "shorty", "password": "abc"})
    assert r.status_code == 422


def test_protected_routes_need_token(client):
    assert client.get("/api/accounts").status_code == 401
    assert client.get("/api/accounts", headers={"Authorization": "Bearer garbage"}).status_code == 401


def test_admin_routes_forbidden_for_users(make_user, client):
    u = make_user()
    assert client.get("/api/admin/metrics", headers=u.headers).status_code == 403
    assert client.get("/api/admin/reconciliation", headers=u.headers).status_code == 403


def test_passwords_are_hashed(db, make_user):
    from sqlalchemy import select

    from app.models import User

    u = make_user("carol")
    row = db.scalar(select(User).where(User.username == u.username))
    assert row.password_hash.startswith("$2") and "Passw0rd" not in row.password_hash
