"""Submission, rejection and atomic-replacement behaviour."""

from fractions import Fraction

import pytest
from fastapi.testclient import TestClient

from app.repository import Database, ReportValidationError
from app.main import create_app
from tests.conftest import put_report


def test_report_accepted_with_exact_total(client):
    body = put_report(client, "F1", [("SEC-A", "1/3"), ("SEC-B", "2/3")])
    assert body["fund_id"] == "F1"
    assert body["version"] == 1
    assert body["holding_count"] == 2
    assert body["total_weight"] == "1/1"

    stored = client.get("/funds/F1/report").json()
    assert stored["holdings"] == [
        {"security_id": "SEC-A", "weight": "1/3"},
        {"security_id": "SEC-B", "weight": "2/3"},
    ]


def test_decimal_and_ratio_weights_are_exact(client):
    put_report(client, "F1", [("A", "0.1"), ("B", "0.2"), ("C", "0.7")])
    holdings = client.get("/funds/F1/report").json()["holdings"]
    assert {row["security_id"]: row["weight"] for row in holdings} == {
        "A": "1/10",
        "B": "1/5",
        "C": "7/10",
    }


def test_total_not_one_rejected_and_old_report_kept(client):
    put_report(client, "F1", [("A", "1/2"), ("B", "1/2")])
    response = client.put(
        "/funds/F1/report",
        json={
            "holdings": [
                {"security_id": "A", "weight": "1/3"},
                {"security_id": "B", "weight": "1/3"},
            ]
        },
    )
    assert response.status_code == 409
    detail = response.json()["detail"]
    assert detail["code"] == "REPORT_TOTAL_NOT_ONE"
    assert detail["details"]["total"] == "2/3"

    stored = client.get("/funds/F1/report").json()
    assert stored["version"] == 1
    assert stored["holdings"] == [
        {"security_id": "A", "weight": "1/2"},
        {"security_id": "B", "weight": "1/2"},
    ]


def test_float_weights_are_rejected(client):
    response = client.put(
        "/funds/F1/report",
        json={"holdings": [{"security_id": "A", "weight": 0.5}]},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "INVALID_REQUEST"


@pytest.mark.parametrize(
    "rows,code",
    [
        ([("A", "-1/2")], "INVALID_REQUEST"),
        ([("A", "0")], "INVALID_REQUEST"),
        ([("A", "1/2"), ("A", "1/2")], "INVALID_REQUEST"),
        ([], "INVALID_REQUEST"),
        ([("A", "1"), ("B", "1")], "REPORT_TOTAL_NOT_ONE"),
    ],
)
def test_invalid_reports_rejected(client, rows, code):
    body = {
        "holdings": [
            {"security_id": security_id, "weight": weight}
            for security_id, weight in rows
        ]
    }
    response = client.put("/funds/F1/report", json=body)
    assert response.status_code in (409, 422)
    assert response.json()["detail"]["code"] == code


def test_resubmission_replaces_report_and_bumps_version(client):
    put_report(client, "F1", [("A", "1")])
    second = put_report(client, "F1", [("B", "1")])
    assert second["version"] == 2
    stored = client.get("/funds/F1/report").json()
    assert stored["holdings"] == [{"security_id": "B", "weight": "1/1"}]


def test_rejected_first_report_stores_nothing(client):
    response = client.put(
        "/funds/F1/report",
        json={"holdings": [{"security_id": "A", "weight": "3/4"}]},
    )
    assert response.status_code == 409
    assert client.get("/funds/F1/report").status_code == 404


def test_path_and_body_fund_id_must_match(client):
    response = client.put(
        "/funds/F1/report",
        json={
            "fund_id": "F2",
            "holdings": [{"security_id": "A", "weight": "1"}],
        },
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "FUND_ID_MISMATCH"


def test_registered_fund_without_report_is_missing(client):
    client.put("/funds/M1")
    response = client.get("/funds/M1/report")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "FUND_REPORT_NOT_FOUND"


def test_repository_validates_before_touching_old_rows(db):
    db.submit_report("F1", [("A", Fraction(1))])
    with pytest.raises(ReportValidationError):
        db.submit_report("F1", [("B", Fraction(1, 2)), ("C", Fraction(1, 3))])
    report = db.current_report("F1")
    assert report.version == 1
    assert report.holdings == (("A", Fraction(1)),)


def test_database_initialises_with_wal(db_path):
    database = Database(db_path)
    database.initialize()
    with database.snapshot() as snap:
        journal = snap._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert journal.lower() == "wal"
