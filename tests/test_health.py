from fastapi.testclient import TestClient


def test_health_returns_ok(client: TestClient, monkeypatch) -> None:
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("FREE_TIER_ONLY", "true")
    monkeypatch.setenv("KILL_SWITCH", "false")

    response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "ok",
        "env": "test",
        "free_tier_only": True,
        "kill_switch": False,
    }
