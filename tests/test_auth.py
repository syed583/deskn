from fastapi.testclient import TestClient

from desk.app import create_app
from desk.auth import LoginGuard, Sessions, hash_password, verify_password
from desk.config import Settings
from desk.engine import Desk

PASSWORD = "correct horse battery"


def client(allowed=(), login=True):
    s = Settings(mode="demo", allowed_hosts=tuple(allowed),
                 login_user="owner" if login else "",
                 login_hash=hash_password(PASSWORD, iterations=1000) if login else "")
    app = create_app(Desk(s, state_file=None), settings=s)
    return TestClient(app, base_url="http://127.0.0.1")


def test_password_hash_roundtrip_and_garbage():
    stored = hash_password(PASSWORD, iterations=1000)
    assert verify_password(PASSWORD, stored)
    assert not verify_password("wrong", stored)
    assert PASSWORD not in stored
    assert not verify_password(PASSWORD, "not-a-hash")
    assert not verify_password(PASSWORD, "")


def test_pages_and_api_need_login():
    c = client()
    assert c.get("/api/state").status_code == 401
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert c.get("/login").status_code == 200
    assert c.get("/static/app.js").status_code == 200


def test_wrong_password_refused_with_generic_message():
    c = client()
    r = c.post("/api/login", json={"user": "owner", "password": "nope"})
    assert r.status_code == 401
    assert r.json() == {"detail": "Wrong user name or password"}
    assert c.get("/api/state").status_code == 401


def test_correct_login_sets_safe_cookie_and_allows_api():
    c = client()
    r = c.post("/api/login", json={"user": "owner", "password": PASSWORD})
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "httponly" in cookie and "samesite=strict" in cookie
    assert c.get("/api/state").status_code == 200


def test_logout_ends_the_session():
    c = client()
    c.post("/api/login", json={"user": "owner", "password": PASSWORD})
    assert c.get("/api/state").status_code == 200
    c.post("/api/logout")
    assert c.get("/api/state").status_code == 401


def test_lockout_after_repeated_wrong_passwords():
    c = client()
    for _ in range(5):
        c.post("/api/login", json={"user": "owner", "password": "bad"})
    r = c.post("/api/login", json={"user": "owner", "password": PASSWORD})
    assert r.status_code == 429


def test_login_refused_message_does_not_echo_password():
    c = client()
    r = c.post("/api/login", json={"user": "owner", "password": "secret-value-xyz"})
    assert "secret-value-xyz" not in r.text


def test_domain_refused_unless_allowed():
    c = client(allowed=())
    r = c.get("/login", headers={"host": "deskn.in"})
    assert r.status_code == 403
    c2 = client(allowed=("deskn.in", "www.deskn.in"))
    assert c2.get("/login", headers={"host": "deskn.in"}).status_code == 200
    assert c2.get("/login", headers={"host": "evil.example"}).status_code == 403


def test_foreign_origin_refused_even_on_allowed_host():
    c = client(allowed=("deskn.in",))
    r = c.get("/login", headers={"host": "deskn.in", "origin": "https://evil.example"})
    assert r.status_code == 403


def test_no_login_configured_keeps_local_mode_open():
    c = client(login=False)
    assert c.get("/api/state").status_code == 200


def test_sessions_expire():
    now = [1000.0]
    s = Sessions(now=lambda: now[0])
    token = s.create()
    assert s.valid(token)
    now[0] += 12 * 3600 + 1
    assert not s.valid(token)


def test_guard_unlocks_after_wait():
    now = [0.0]
    g = LoginGuard(now=lambda: now[0])
    for _ in range(5):
        g.failed("1.2.3.4")
    assert g.wait_seconds("1.2.3.4") > 0
    now[0] += 901
    assert g.wait_seconds("1.2.3.4") == 0
