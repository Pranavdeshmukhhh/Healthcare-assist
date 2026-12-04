"""
pytest configuration and shared fixtures.

Sets DEMO_MODE=true and disables rate limiting. Uses `DATABASE_URL` when set
(e.g. PostgreSQL 16 service container in CI) or an isolated temp SQLite database.
"""
import atexit
import os
import tempfile

# ── Force demo mode — no Hindsight / Groq calls ───────────────────────────────
os.environ["DEMO_MODE"] = "true"
os.environ["HINDSIGHT_API_KEY"] = ""
os.environ["GROQ_API_KEY"] = ""
os.environ["RATELIMIT_ENABLED"] = "false"
os.environ["OUTBOX_WORKER_ENABLED"] = "false"
os.environ.setdefault("JWT_SECRET", "test-secret-key-at-least-32-bytes-long-for-hs256")

if not os.environ.get("DATABASE_URL"):
    _fd, _db_path = tempfile.mkstemp(suffix=".db", prefix="clinic_test_")
    os.close(_fd)
    os.environ["DB_PATH"] = _db_path

    def _cleanup_temp_db() -> None:
        from app.infrastructure.database import dispose_all_engines

        dispose_all_engines()
        for ext in ("", "-wal", "-shm"):
            path = _db_path + ext
            if os.path.exists(path):
                try:
                    os.unlink(path)
                except OSError:
                    pass

    atexit.register(_cleanup_temp_db)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402


@pytest.fixture(scope="session")
def client() -> TestClient:
    """
    A single TestClient for the whole test session.
    The app lifespan (init_db + seed_demo_users) runs once on first use.
    """
    from app.main import app

    with TestClient(app) as c:
        yield c


# ── Auth fixtures — log in once per session and cache the header ──────────────

@pytest.fixture(scope="session")
def doctor_headers(client: TestClient) -> dict:
    resp = client.post(
        "/auth/login", json={"username": "doctor_demo", "password": "demo1234"}
    )
    assert resp.status_code == 200, f"Doctor login failed: {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture(scope="session")
def pharmacist_headers(client: TestClient) -> dict:
    resp = client.post(
        "/auth/login", json={"username": "pharmacist_demo", "password": "demo1234"}
    )
    assert resp.status_code == 200, f"Pharmacist login failed: {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}


@pytest.fixture(scope="session")
def owner_headers(client: TestClient) -> dict:
    resp = client.post(
        "/auth/login", json={"username": "owner_demo", "password": "demo1234"}
    )
    assert resp.status_code == 200, f"Owner login failed: {resp.text}"
    return {"Authorization": f"Bearer {resp.json()['access_token']}"}
