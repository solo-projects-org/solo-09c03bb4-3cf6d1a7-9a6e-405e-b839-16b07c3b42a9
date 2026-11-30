"""Snapshot isolation: a query must see one committed state while writes run."""

from __future__ import annotations

import threading
import time
from fractions import Fraction

from fastapi.testclient import TestClient

from app.engine import look_through
from app.main import create_app
from app.repository import Database
from tests.conftest import put_report


def test_snapshot_pins_reports_committed_after_first_read(tmp_path):
    path = str(tmp_path / "iso.sqlite3")
    db = Database(path)
    db.initialize()
    db.submit_report("A", [("Z1", Fraction(1))])
    db.submit_report("B", [("Z2", Fraction(1))])

    other = Database(path)
    with db.snapshot() as snap:
        assert snap.version == 2
        first = snap.get_report("A")
        assert first is not None and first.holdings == (("Z1", Fraction(1)),)

        # Concurrent correction and backfill while the snapshot is open.
        other.submit_report("A", [("Z9", Fraction(1))])
        other.submit_report("B", [("Z8", Fraction(1))])
        other.submit_report("C", [("Z7", Fraction(1))])

        second = snap.get_report("B")
        third = snap.get_report("C")
        assert second is not None and second.holdings == (("Z2", Fraction(1)),)
        # A fund first reported after the snapshot began must not appear.
        assert third is None
        # Same pinned version throughout, and the stale rows are unchanged.
        assert snap.get_report("A").holdings == (("Z1", Fraction(1)),)

    fresh = db.current_report("A")
    assert fresh.holdings == (("Z9", Fraction(1)),)
    assert fresh.version == 2


def test_concurrent_writes_do_not_break_a_running_look_through(tmp_path):
    path = str(tmp_path / "race.sqlite3")
    db = Database(path)
    db.initialize()
    # Build a chain F0 -> F1 -> ... -> F399 -> SEC, then hammer updates.
    depth = 60
    for index in range(depth):
        nxt = f"F{index + 1}" if index + 1 < depth else "SEC"
        db.submit_report(f"F{index}", [(nxt, Fraction(1))])

    stop = threading.Event()
    errors: list[BaseException] = []

    def writer():
        writer_db = Database(path)
        counter = 0
        while not stop.is_set():
            fund = f"F{counter % depth}"
            nxt = f"F{int(fund[1:]) + 1}" if int(fund[1:]) + 1 < depth else "SEC"
            writer_db.submit_report(fund, [(nxt, Fraction(1))])
            counter += 1

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        for _ in range(10):
            with db.snapshot() as snap:
                result = look_through(snap, "F0")
            assert result.exits == {"SEC": Fraction(1)}
            assert result.grand_total == 1
            # Every report in one result carries the snapshot's commit_seq.
            assert all(
                snap.get_report(fund_id).commit_seq <= result.snapshot_version
                for fund_id in result.reports_used
            )
    except BaseException as exc:  # pragma: no cover - surfaced by assertion
        errors.append(exc)
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not errors


def test_write_and_query_through_http(client):
    put_report(client, "F1", [("F2", "1/2"), ("X", "1/2")])
    put_report(client, "F2", [("Y", "1")])
    first = client.get("/funds/F1/exposure").json()
    assert first["exits"] == [
        {"security_id": "X", "weight": "1/2"},
        {"security_id": "Y", "weight": "1/2"},
    ]
    version_one = first["snapshot_version"]

    # Correct F2 while F1 is unchanged.
    put_report(client, "F2", [("Z", "1")])
    second = client.get("/funds/F1/exposure").json()
    assert second["exits"] == [
        {"security_id": "X", "weight": "1/2"},
        {"security_id": "Z", "weight": "1/2"},
    ]
    assert second["snapshot_version"] > version_one
    assert second["reports_used"] == {"F1": 1, "F2": 2}


def test_http_query_never_observes_a_mixed_state(client):
    """A reader racing a writer must see one whole report version per query."""

    # T holds 1/2 U + 1/2 V. A writer flips U between two equally-valid tables,
    # incrementing its version each time. Any query must either see U's old
    # table in full (SY1) or the new table in full (SY2), never a blend.
    put_report(client, "T", [("U", "1/2"), ("V", "1/2")])
    put_report(client, "V", [("S-V", "1")])
    put_report(client, "U", [("S-U1", "1")])

    states: set[tuple[str, ...]] = set()
    versions: dict[int, set[tuple[str, ...]]] = {}
    stop = threading.Event()
    failures: list[BaseException] = []

    def writer():
        flip = False
        try:
            while not stop.is_set():
                holdings = [("S-U2", "1")] if flip else [("S-U1", "1")]
                response = client.put(
                    "/funds/U/report",
                    json={
                        "holdings": [
                            {"security_id": security_id, "weight": weight}
                            for security_id, weight in holdings
                        ]
                    },
                )
                if response.status_code != 201:
                    raise AssertionError(response.text)
                flip = not flip
        except BaseException as exc:  # pragma: no cover - surfaced below
            failures.append(exc)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        for _ in range(150):
            body = client.get("/funds/T/exposure").json()
            assert body["grand_total_weight"] == "1/1"
            exits = tuple(row["security_id"] for row in body["exits"])
            assert exits in {("S-U1", "S-V"), ("S-U2", "S-V")}, exits
            assert body["total_exit_weight"] == "1/1"
            states.add(exits)
            versions.setdefault(body["reports_used"]["U"], set()).add(exits)
    finally:
        stop.set()
        thread.join(timeout=10)
    assert not failures
    # Each distinct version of U maps to exactly one emitted exit set.
    for version, observed in versions.items():
        assert len(observed) == 1, (version, observed)
    # The race should have actually produced more than one U version.
    assert len(versions) > 1
