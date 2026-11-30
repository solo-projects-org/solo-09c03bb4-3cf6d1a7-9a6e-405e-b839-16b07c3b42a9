"""HTTP interface beyond the core maths: registration, listing, validation."""

import pytest


def test_fund_listing_shows_reports_and_registration_only(client):
    client.put("/funds/R1/report", json={"holdings": [{"security_id": "S", "weight": "1"}]})
    client.put("/funds/R2")
    body = client.get("/funds").json()["funds"]
    by_id = {fund["fund_id"]: fund for fund in body}
    assert by_id["R1"]["has_report"] is True
    assert by_id["R1"]["version"] == 1
    assert by_id["R2"] == {"fund_id": "R2", "has_report": False}


def test_registering_twice_is_idempotent(client):
    first = client.put("/funds/F")
    second = client.put("/funds/F")
    assert first.status_code == 201
    assert first.json()["created"] is True
    assert second.status_code == 200
    assert second.json()["created"] is False


@pytest.mark.parametrize("fund_id", ["..", "bad/id", "%2E%2E"])
def test_invalid_fund_ids_are_not_accepted(client, fund_id):
    response = client.put(f"/funds/{fund_id}")
    assert response.status_code in (404, 422)


def test_invalid_security_ids_are_rejected(client):
    response = client.put(
        "/funds/F/report",
        json={"holdings": [{"security_id": "bad/id", "weight": "1"}]},
    )
    assert response.status_code == 422


def test_unknown_exposure_is_404(client):
    response = client.get("/funds/MISSING/exposure")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "FUND_REPORT_NOT_FOUND"


def test_report_round_trip_preserves_exact_fractions(client):
    client.put(
        "/funds/F/report",
        json={
            "holdings": [
                {"security_id": "A", "weight": "1/7"},
                {"security_id": "B", "weight": "2/7"},
                {"security_id": "C", "weight": "4/7"},
            ]
        },
    )
    stored = client.get("/funds/F/report").json()
    assert [row["weight"] for row in stored["holdings"]] == ["1/7", "2/7", "4/7"]


def test_exposure_reports_snapshot_metadata(client):
    client.put("/funds/F/report", json={"holdings": [{"security_id": "S", "weight": "1"}]})
    body = client.get("/funds/F/exposure").json()
    assert body["snapshot_state"] == "committed"
    assert body["snapshot_version"] >= 1
    assert body["funds_considered"] == ["F"]
    assert body["reports_used"] == {"F": 1}
