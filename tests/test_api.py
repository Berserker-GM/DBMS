"""Stage 4: the FastAPI layer, via TestClient against the real test database.

The API commits (acknowledge, resolve, POST /readings), so every test uses the
`committed` fixture, which cleans up afterwards.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api.main import app

ROOT = Path(__file__).resolve().parent.parent
WATCH = {"temperature_c": 36, "humidity_pct": 25, "wind_kmh": 8, "smoke_ppm": 20}
CRITICAL = {"temperature_c": 41, "humidity_pct": 18, "wind_kmh": 22, "smoke_ppm": 320}
SAFE = {"temperature_c": 21, "humidity_pct": 60, "wind_kmh": 6, "smoke_ppm": 4}


@pytest.fixture
def client(committed):
    app.state.dbname = committed
    with TestClient(app) as c:
        yield c
    app.state.dbname = None


def open_watch_alert(client, node="N-01"):
    r = client.post("/readings", json={"node_code": node, **WATCH})
    assert r.status_code == 201, r.text
    return r.json()["alert"]["alert_id"]


# ------------------------------------------------------------------- reads
def test_health(client):
    body = client.get("/health").json()
    assert body["database"] == "ok" and body["postgres"].startswith("18")


def test_dashboard_page(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Wildfire Early-Warning" in r.text and "/static/app.js" in r.text
    assert client.get("/static/app.js").status_code == 200


def test_zones_risk_without_data(client):
    zones = client.get("/zones/risk").json()
    assert [z["zone_name"] for z in zones] == ["Pine Ridge", "Dry Grass Plateau", "Oak Hollow", "Cedar Mixed Slopes"]
    assert all(z["risk_score"] is None and z["risk_band"] == "no data" and z["alert_severity"] is None
               for z in zones)


def test_zones_risk_shows_alert_severity_next_to_band(client):
    client.post("/readings", json={"node_code": "N-04", **CRITICAL})
    zone = next(z for z in client.get("/zones/risk").json() if z["zone_name"] == "Dry Grass Plateau")
    assert (zone["risk_band"], zone["alert_severity"], zone["alert_status"]) == ("extreme", "critical", "open")
    assert zone["reading_count"] == 1 and zone["active_node_count"] == 3


def test_nodes_latest_and_attention(client):
    assert len(client.get("/nodes/latest").json()) == 12
    client.post("/readings", json={"node_code": "N-01", **SAFE})
    attention = {n["node_code"]: n for n in client.get("/nodes/attention").json()}
    assert "N-01" not in attention                                  # it just reported
    assert attention["N-08"]["health"] == "maintenance" and attention["N-08"]["is_silent"] is False
    assert attention["N-02"]["health"] == "never reported" and attention["N-02"]["is_silent"] is True


def test_zone_readings(client):
    client.post("/readings", json={"node_code": "N-10", **SAFE})
    client.post("/readings", json={"node_code": "N-11", **SAFE})
    zone_id = next(z["zone_id"] for z in client.get("/zones/risk").json() if z["zone_name"] == "Cedar Mixed Slopes")
    body = client.get(f"/zones/{zone_id}/readings", params={"minutes": 5}).json()
    assert body["zone_name"] == "Cedar Mixed Slopes" and body["count"] == 2
    assert {r["node_code"] for r in body["readings"]} == {"N-10", "N-11"}
    assert client.get("/zones/9999/readings").status_code == 404
    assert client.get(f"/zones/{zone_id}/readings", params={"minutes": 0}).status_code == 422


# --------------------------------------------------------------- readings
def test_post_reading_opens_then_escalates_one_alert(client):
    first = client.post("/readings", json={"node_code": "N-01", **WATCH}).json()
    assert first["alert"] == {"alert_id": 1, "event": "opened", "severity": "watch", "previous_severity": None}
    second = client.post("/readings", json={"node_code": "N-02", **CRITICAL}).json()
    assert second["alert"] == {"alert_id": 1, "event": "escalated", "severity": "critical",
                               "previous_severity": "watch"}
    safe = client.post("/readings", json={"node_code": "N-03", **SAFE}).json()
    assert safe["alert"] is None


def test_post_invalid_reading_is_rejected_logged_and_listed(client):
    r = client.post("/readings", json={"node_code": "N-05", **SAFE, "humidity_pct": 150})
    assert r.status_code == 422
    assert r.json()["detail"] == "N-05: humidity 150.0 % is outside 0 to 100 %"
    rejections = client.get("/rejections").json()
    assert rejections["count"] == 1
    assert rejections["items"][0]["error_message"] == "N-05: humidity 150.0 % is outside 0 to 100 %"
    assert rejections["items"][0]["source"] == "api"


def test_post_reading_from_maintenance_node(client):
    r = client.post("/readings", json={"node_code": "N-08", **SAFE})
    assert r.status_code == 422
    assert r.json() == {"detail": "N-08: node is in maintenance, readings are only accepted from active nodes",
                        "sqlstate": "WF100", "logged_to": "rejected_reading"}


def test_post_reading_bad_requests(client):
    assert client.post("/readings", json={"node_code": "N-99", **SAFE}).status_code == 404
    both = client.post("/readings", json={"node_code": "N-01", "node_id": 1, **SAFE})
    assert both.status_code == 422 and "exactly one of node_code or node_id" in both.text
    assert client.post("/readings", json={"node_code": "N-01", "temperature_c": 20}).status_code == 422
    unknown_id = client.post("/readings", json={"node_id": 424242, **SAFE})
    assert unknown_id.status_code == 422
    assert unknown_id.json()["detail"] == "Unknown node id 424242: no such sensor node"


# ------------------------------------------------------------ alert actions
def test_acknowledge_and_resolve_happy_path(client):
    alert_id = open_watch_alert(client)
    ack = client.post(f"/alerts/{alert_id}/acknowledge", json={"name": "  Asha (ranger)  "})
    assert ack.status_code == 200
    assert (ack.json()["status"], ack.json()["acknowledged_by"]) == ("acknowledged", "Asha (ranger)")
    assert ack.json()["acknowledged_at"] is not None
    res = client.post(f"/alerts/{alert_id}/resolve")
    assert res.status_code == 200 and res.json()["status"] == "resolved" and res.json()["resolved_at"]
    assert client.get("/alerts").json() == []
    assert [a["alert_id"] for a in client.get("/alerts", params={"status": "resolved"}).json()] == [alert_id]


def test_acknowledge_requires_a_name(client):
    alert_id = open_watch_alert(client)
    for body in ({"name": ""}, {"name": "   "}, {}):
        r = client.post(f"/alerts/{alert_id}/acknowledge", json=body)
        assert r.status_code == 422, body
    assert "name must not be empty" in client.post(f"/alerts/{alert_id}/acknowledge", json={"name": " "}).text
    assert client.get("/alerts").json()[0]["status"] == "open"      # nothing changed


def test_illegal_transitions_return_409_with_database_message(client):
    alert_id = open_watch_alert(client)
    client.post(f"/alerts/{alert_id}/acknowledge", json={"name": "Asha"})

    again = client.post(f"/alerts/{alert_id}/acknowledge", json={"name": "Ravi"})
    assert again.status_code == 409
    assert again.json() == {"detail": f"Alert {alert_id} is already acknowledged by Asha"}

    client.post(f"/alerts/{alert_id}/resolve")
    for path, body in ((f"/alerts/{alert_id}/resolve", None), (f"/alerts/{alert_id}/acknowledge", {"name": "Ravi"})):
        r = client.post(path, json=body)
        assert r.status_code == 409
        assert r.json() == {"detail": f"Alert {alert_id} is resolved and final; new danger opens a new alert"}


def test_unknown_alert_is_404(client):
    r = client.post("/alerts/999/resolve")
    assert r.status_code == 404 and r.json() == {"detail": "Alert 999 does not exist"}
    assert client.post("/alerts/999/acknowledge", json={"name": "Asha"}).status_code == 404


def test_alert_status_filter(client):
    alert_id = open_watch_alert(client)
    assert [a["alert_id"] for a in client.get("/alerts", params={"status": "open"}).json()] == [alert_id]
    assert client.get("/alerts", params={"status": "acknowledged"}).json() == []
    assert len(client.get("/alerts", params={"status": "all"}).json()) == 1
    assert client.get("/alerts", params={"status": "bogus"}).status_code == 422


def test_new_danger_after_resolve_opens_new_alert_via_api(client):
    first = open_watch_alert(client)
    client.post(f"/alerts/{first}/resolve")
    second = open_watch_alert(client, node="N-02")
    assert second != first
    assert [a["alert_id"] for a in client.get("/alerts").json()] == [second]


# ------------------------------------------------------------ database down
def test_database_down_gives_clear_503(client, monkeypatch):
    monkeypatch.setenv("PGPORT", "1")                 # nothing listens there
    for path in ("/zones/risk", "/alerts", "/health"):
        r = client.get(path)
        assert r.status_code == 503
        assert r.json()["detail"] == r"Database unavailable at localhost:1. Start it with .\run.ps1 pg-start (then reload this page)."
    assert "Traceback" not in r.text
    assert client.get("/").status_code == 200        # page still loads and shows the message


# ------------------------------------------------------------- architecture
def test_api_reads_only_from_views():
    """Every FROM/JOIN in the API targets a v_* view; writes go through DB functions or ingest."""
    source = (ROOT / "api" / "main.py").read_text()
    targets = re.findall(r"\b(?:FROM|JOIN)\s+([a-z_]+)", source)
    assert targets, "expected some queries"
    assert all(t.startswith("v_") for t in targets), targets
    assert "UPDATE " not in source and "INSERT " not in source and "DELETE " not in source
