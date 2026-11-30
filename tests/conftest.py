import os
import sys
import tempfile
import warnings

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.main import create_app  # noqa: E402
from app.repository import Database  # noqa: E402

warnings.filterwarnings("ignore")


@pytest.fixture()
def db_path(tmp_path):
    return str(tmp_path / "funds.sqlite3")


@pytest.fixture()
def db(db_path):
    database = Database(db_path)
    database.initialize()
    return database


@pytest.fixture()
def client(db):
    return TestClient(create_app(db))


def put_report(client, fund_id, rows):
    body = {
        "holdings": [
            {"security_id": security_id, "weight": weight}
            for security_id, weight in rows
        ]
    }
    response = client.put(f"/funds/{fund_id}/report", json=body)
    assert response.status_code == 201, response.text
    return response.json()
