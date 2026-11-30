#!/usr/bin/env python3
"""End-to-end demo of the fund look-through API.

Runs against any base URL (default ``http://127.0.0.1:8000``). It seeds three
small fund universes, then exercises:

* a two-fund circular holding with exits on both sides (repeated round-trips),
* a closed loop with no exit, reported as unresolved,
* a backfilled (previously missing) fund report,
* a rejected report that leaves the previous submission intact,
* and a backfill happening while exposure queries keep running.

Usage:
    python demo/demo.py [base_url]

Requires only the Python standard library.
"""

from __future__ import annotations

import json
import sys
import threading
import time
import urllib.error
import urllib.request
from fractions import Fraction

BASE = sys.argv[1].rstrip("/") if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def request(method: str, path: str, body: dict | None = None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def submit(fund_id: str, holdings: list[tuple[str, str]]):
    status, body = request(
        "PUT",
        f"/funds/{fund_id}/report",
        {"holdings": [{"security_id": s, "weight": w} for s, w in holdings]},
    )
    print(f"  PUT /funds/{fund_id}/report -> {status} {body.get('version', body.get('detail'))}")
    return status, body


def register(fund_id: str):
    status, body = request("PUT", f"/funds/{fund_id}")
    print(f"  PUT /funds/{fund_id} -> {status} {body}")
    return status, body


def show_exposure(fund_id: str):
    status, body = request("GET", f"/funds/{fund_id}/exposure")
    print(f"  GET /funds/{fund_id}/exposure -> {status}")
    print(json.dumps(body, indent=2))
    return body


def main() -> int:
    status, health = request("GET", "/health")
    print(f"GET /health -> {status} {health}")
    if status != 200:
        print("API is not healthy; is docker compose up running?")
        return 1

    print("\n=== 1. Circular holdings with exits on both sides ===")
    print("A: 1/2 B + 1/2 X ; B: 1/2 A + 1/2 Y")
    submit("demo-A", [("demo-B", "1/2"), ("SEC-X", "1/2")])
    submit("demo-B", [("demo-A", "1/2"), ("SEC-Y", "1/2")])
    body = show_exposure("demo-A")
    exits = {row["security_id"]: row["weight"] for row in body["exits"]}
    # Exact absorption: X = 2/3, Y = 1/3.
    assert exits == {"SEC-X": "2/3", "SEC-Y": "1/3"}, exits
    assert body["grand_total_weight"] == "1/1"

    print("\n=== 2. Closed loop (no exit) is reported as unresolved ===")
    print("C: 1 D ; D: 1 C ; T: 1/4 C + 3/4 Z")
    submit("demo-C", [("demo-D", "1")])
    submit("demo-D", [("demo-C", "1")])
    submit("demo-T", [("demo-C", "1/4"), ("SEC-Z", "3/4")])
    body = show_exposure("demo-T")
    assert body["exits"] == [{"security_id": "SEC-Z", "weight": "3/4"}]
    group = body["unresolved"][0]
    assert group["kind"] == "cycle"
    assert group["fund_ids"] == ["demo-C", "demo-D"]
    assert group["trapped_weight"] == "1/4"
    assert body["grand_total_weight"] == "1/1"

    print("\n=== 3. Missing fund, then backfill (same query changes) ===")
    print("P: 1/3 demo-M + 2/3 Z ; demo-M registered without a report")
    register("demo-M")
    submit("demo-P", [("demo-M", "1/3"), ("SEC-Z", "2/3")])
    body = show_exposure("demo-P")
    assert body["unresolved"][0]["kind"] == "missing"
    assert body["unresolved"][0]["trapped_weight"] == "1/3"
    print("  backfill demo-M: 1/2 U + 1/2 V")
    submit("demo-M", [("SEC-U", "1/2"), ("SEC-V", "1/2")])
    body = show_exposure("demo-P")
    assert body["unresolved"] == []
    exits = {row["security_id"]: row["weight"] for row in body["exits"]}
    assert exits == {"SEC-Z": "2/3", "SEC-U": "1/6", "SEC-V": "1/6"}, exits
    assert body["reports_used"]["demo-M"] == 1

    print("\n=== 4. Rejected report keeps the previous table ===")
    status, rejected = submit("demo-P", [("demo-M", "1/2"), ("SEC-Z", "1/3")])
    assert status == 409, rejected
    _, stored = request("GET", "/funds/demo-P/report")
    assert stored["version"] == 1
    assert {h["security_id"]: h["weight"] for h in stored["holdings"]} == {
        "demo-M": "1/3",
        "SEC-Z": "2/3",
    }
    print(f"  previous report untouched: version={stored['version']}")

    print("\n=== 5. Query during concurrent backfill and correction ===")
    # demo-R starts missing from demo-Q's view; a writer backfills it while a
    # reader repeatedly asks for exposure. Each answer must be exactly one
    # committed state, i.e. either fully-missing or fully-backfilled.
    register("demo-R")
    submit("demo-Q", [("demo-R", "1/2"), ("SEC-W", "1/2")])
    first = request("GET", "/funds/demo-Q/exposure")[1]
    assert first["unresolved"][0]["kind"] == "missing"

    observed: list[str] = []
    stop = threading.Event()

    def writer():
        # Backfill demo-R and then keep correcting it between two valid tables.
        submit("demo-R", [("SEC-R1", "1")])
        flip = True
        while not stop.is_set():
            holdings = [("SEC-R1", "1")] if flip else [("SEC-R2", "1")]
            status, _ = request(
                "PUT",
                "/funds/demo-R/report",
                {"holdings": [{"security_id": s, "weight": w} for s, w in holdings]},
            )
            flip = not flip
            if status != 201:
                raise RuntimeError(f"backfill failed: {status}")
            time.sleep(0.01)

    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        for _ in range(40):
            _, result = request("GET", "/funds/demo-Q/exposure")
            assert result["grand_total_weight"] == "1/1"
            exits = {row["security_id"] for row in result["exits"]}
            # Every response is internally consistent: SEC-W always present at
            # 1/2, and the fund leg is either unresolved or a single R holding.
            assert "SEC-W" in exits
            state = "missing" if result["unresolved"] else "backfilled"
            assert state == "backfilled" or result["total_unresolved_weight"] == "1/2"
            if state == "backfilled":
                assert exits <= {"SEC-W", "SEC-R1", "SEC-R2"}
                assert result["reports_used"]["demo-R"] is not None
            observed.append(state)
            time.sleep(0.005)
    finally:
        stop.set()
        thread.join(timeout=10)
    print(f"  observed states during concurrent edits: {sorted(set(observed))}")

    print("\nDEMO OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
