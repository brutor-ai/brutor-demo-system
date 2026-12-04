def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_card_shape(client, settings):
    r = client.get("/.well-known/agent-card.json")
    assert r.status_code == 200
    card = r.json()
    # Exactly an A2A v1.0 AgentCard: the members it defines and no other (the
    # skill's PII classification is the gateway's setting, kept beside the card).
    assert set(card) == {"name", "description", "version", "supportedInterfaces", "capabilities",
                         "defaultInputModes", "defaultOutputModes", "skills"}
    assert card["name"] == "Brutor Demo Fraud Screener"
    assert card["supportedInterfaces"] == [{"url": settings.public_url, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}]
    assert card["capabilities"] == {"streaming": False}
    assert card["defaultInputModes"] == ["text"] and card["defaultOutputModes"] == ["text"]
    assert len(card["skills"]) == 1
    skill = card["skills"][0]
    assert set(skill) == {"id", "name", "description", "tags", "inputModes", "outputModes"}
    assert skill["id"] == skill["name"] == "screening.fraud_sanctions"
    assert skill["tags"] == ["screening", "fraud", "sanctions"]


def test_card_url_follows_public_url_env(monkeypatch):
    from starlette.testclient import TestClient

    from fraud_screener.app import create_app
    from fraud_screener.config import Settings

    monkeypatch.setenv("A2A_PUBLIC_URL", "http://localhost:9200/")
    with TestClient(create_app(Settings.from_env())) as c:
        card = c.get("/.well-known/agent-card.json").json()
    assert card["supportedInterfaces"][0]["url"] == "http://localhost:9200"
