from fastapi.testclient import TestClient
from main import (
    CATALOG_DB,
    PLANS_DB,
    RATE_LIMIT_WINDOWS,
    TRANSCRIPTS_DB,
    USERS_DB,
    app,
    seed_default_admin,
)

client = TestClient(app)


def setup_function():
    USERS_DB.clear()
    CATALOG_DB.clear()
    TRANSCRIPTS_DB.clear()
    PLANS_DB.clear()
    RATE_LIMIT_WINDOWS.clear()
    seed_default_admin()


def test_auth_lifecycle():
    res = client.post(
        "/api/v1/auth/register",
        json={"username": "s12345", "password": "MyPass1!"},
    )
    assert res.status_code == 201

    dup = client.post(
        "/api/v1/auth/register",
        json={"username": "s12345", "password": "MyPass1!"},
    )
    assert 400 <= dup.status_code < 500

    bad = client.post(
        "/api/v1/auth/login",
        json={"username": "s12345", "password": "wrong"},
    )
    assert bad.status_code == 401

    ok = client.post(
        "/api/v1/auth/login",
        json={"username": "s12345", "password": "MyPass1!"},
    )
    assert ok.status_code == 200
    body = ok.json()
    assert body["token_type"] == "bearer"
    assert len(body["access_token"]) > 20


def test_bola_history_import():
    client.post(
        "/api/v1/auth/register",
        json={"username": "111", "password": "pw1"},
    )
    client.post(
        "/api/v1/auth/register",
        json={"username": "222", "password": "pw2"},
    )
    tok_111 = client.post(
        "/api/v1/auth/login",
        json={"username": "111", "password": "pw1"},
    ).json()["access_token"]
    tok_222 = client.post(
        "/api/v1/auth/login",
        json={"username": "222", "password": "pw2"},
    ).json()["access_token"]

    html = (
        "<table><tr><td>COSC 1046</td><td>Intro CS</td>"
        "<td>25F</td><td>A</td></tr></table>"
    )

    no_tok = client.post(
        "/api/v1/students/111/history/import",
        files={"file": ("t.html", html, "text/html")},
    )
    assert no_tok.status_code == 401

    wrong_tok = client.post(
        "/api/v1/students/111/history/import",
        headers={"Authorization": f"Bearer {tok_222}"},
        files={"file": ("t.html", html, "text/html")},
    )
    assert wrong_tok.status_code == 401

    own_tok = client.post(
        "/api/v1/students/111/history/import",
        headers={"Authorization": f"Bearer {tok_111}"},
        files={"file": ("t.html", html, "text/html")},
    )
    assert own_tok.status_code == 201


def test_rbac_profile_and_plan():
    client.post(
        "/api/v1/auth/register",
        json={"username": "111", "password": "pw1"},
    )
    client.post(
        "/api/v1/auth/register",
        json={"username": "222", "password": "pw2"},
    )
    tok_111 = client.post(
        "/api/v1/auth/login",
        json={"username": "111", "password": "pw1"},
    ).json()["access_token"]
    tok_222 = client.post(
        "/api/v1/auth/login",
        json={"username": "222", "password": "pw2"},
    ).json()["access_token"]
    tok_admin = client.post(
        "/api/v1/auth/login",
        json={"username": "admin", "password": "admin"},
    ).json()["access_token"]

    assert client.get("/api/v1/students/111/profile").status_code == 401
    assert (
        client.get(
            "/api/v1/students/111/profile",
            headers={"Authorization": f"Bearer {tok_222}"},
        ).status_code
        == 401
    )
    assert (
        client.get(
            "/api/v1/students/111/profile",
            headers={"Authorization": f"Bearer {tok_111}"},
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/api/v1/students/111/profile",
            headers={"Authorization": f"Bearer {tok_admin}"},
        ).status_code
        == 200
    )
    assert (
        client.get(
            "/api/v1/students/111/plan",
            headers={"Authorization": f"Bearer {tok_admin}"},
        ).status_code
        == 200
    )


def test_rate_limiting_audit_report():
    for _ in range(10):
        res = client.get("/api/v1/students/111/audit-report")
        assert res.status_code == 200

    res_11 = client.get("/api/v1/students/111/audit-report")
    assert res_11.status_code == 429


def test_recommendations_topological_sort():
    catalog_html = (
        "<table>"
        "<tr><td>COSC 1046</td><td>Intro</td><td>3</td><td>None</td></tr>"
        "<tr><td>COSC 2006</td><td>DS</td><td>3</td><td>COSC 1046</td></tr>"
        "<tr><td>COSC 3506</td><td>SE</td><td>3</td><td>COSC 2006</td></tr>"
        "</table>"
    )
    client.post(
        "/api/v1/admin/catalog/import",
        files={"file": ("cat.html", catalog_html, "text/html")},
    )

    client.post(
        "/api/v1/auth/register",
        json={"username": "123456789", "password": "pw"},
    )
    tok = client.post(
        "/api/v1/auth/login",
        json={"username": "123456789", "password": "pw"},
    ).json()["access_token"]

    transcript_html = (
        "<table><tr><td>COSC 1046</td><td>Intro</td>"
        "<td>25F</td><td>A</td></tr></table>"
    )
    client.post(
        "/api/v1/students/123456789/history/import",
        headers={"Authorization": f"Bearer {tok}"},
        files={"file": ("tr.html", transcript_html, "text/html")},
    )

    assert (
        client.get("/api/v1/students/123456789/recommendations").status_code
        == 401
    )

    rec = client.get(
        "/api/v1/students/123456789/recommendations",
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert rec.status_code == 200
    data = rec.json()
    assert data["student_id"] == "123456789"
    pathway = data["recommended_pathway"]
    assert pathway[0]["courses"] == ["COSC 2006"]
    assert pathway[1]["courses"] == ["COSC 3506"]
