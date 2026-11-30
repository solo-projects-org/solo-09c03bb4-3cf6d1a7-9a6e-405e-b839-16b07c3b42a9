"""Exact look-through behaviour: linear chains, loops, missing funds."""

from fractions import Fraction

from tests.conftest import put_report


def build(client, fund_id, rows):
    put_report(client, fund_id, rows)


def exposure(client, fund_id):
    response = client.get(f"/funds/{fund_id}/exposure")
    assert response.status_code == 200, response.text
    return response.json()


def as_map(entries):
    return {entry["security_id"]: entry["weight"] for entry in entries}


def test_linear_chain_merges_duplicate_security(client):
    build(client, "A", [("S1", "1/2"), ("B", "1/2")])
    build(client, "B", [("S1", "1/4"), ("S2", "3/4")])
    body = exposure(client, "A")
    assert as_map(body["exits"]) == {"S1": "5/8", "S2": "3/8"}
    assert body["unresolved"] == []
    assert body["grand_total_weight"] == "1/1"
    assert body["funds_considered"] == ["A", "B"]
    assert body["reports_used"] == {"A": 1, "B": 1}


def test_two_fund_loop_counts_repeated_round_trips(client):
    # A holds 1/2 B + 1/2 X ; B holds 1/2 A + 1/2 Y.
    # Absorption: A: X 2/3, Y 1/3.
    build(client, "A", [("B", "1/2"), ("X", "1/2")])
    build(client, "B", [("A", "1/2"), ("Y", "1/2")])
    body = exposure(client, "A")
    assert as_map(body["exits"]) == {"X": "2/3", "Y": "1/3"}
    assert body["unresolved"] == []
    assert body["grand_total_weight"] == "1/1"


def test_three_fund_loop_with_one_twentieth_escape(client):
    # Loop among A, B, C: each fund keeps a little, passes a little, exits a
    # little. Exact absorption must be a rational of degree several.
    build(client, "A", [("B", "1/2"), ("C", "1/4"), ("X", "1/4")])
    build(client, "B", [("C", "1/2"), ("A", "1/4"), ("Y", "1/4")])
    build(client, "C", [("A", "1/2"), ("B", "1/4"), ("Z", "1/4")])
    body = exposure(client, "A")
    exits = {k: Fraction(v) for k, v in as_map(body["exits"]).items()}
    # Every exit is reached; mass conserves exactly.
    assert sum(exits.values(), Fraction(0)) == 1
    assert set(exits) == {"X", "Y", "Z"}
    assert body["grand_total_weight"] == "1/1"
    # Individual weights are exact rationals rendered as n/d.
    for weight in as_map(body["exits"]).values():
        assert "/" in weight


def test_closed_loop_is_reported_as_unresolved_cycle(client):
    build(client, "C", [("D", "1")])
    build(client, "D", [("C", "1")])
    build(client, "T", [("C", "1/4"), ("Z", "3/4")])
    body = exposure(client, "T")
    assert as_map(body["exits"]) == {"Z": "3/4"}
    assert len(body["unresolved"]) == 1
    group = body["unresolved"][0]
    assert group["kind"] == "cycle"
    assert group["fund_ids"] == ["C", "D"]
    assert group["trapped_weight"] == "1/4"
    assert group["details"]["entered_from"] == ["T"]
    assert body["total_exit_weight"] == "3/4"
    assert body["total_unresolved_weight"] == "1/4"
    assert body["grand_total_weight"] == "1/1"


def test_self_loop_with_exit_is_not_a_dead_cycle(client):
    build(client, "S", [("S", "1/2"), ("X", "1/2")])
    body = exposure(client, "S")
    assert as_map(body["exits"]) == {"X": "1/1"}
    assert body["unresolved"] == []


def test_self_loop_without_exit_is_trapped(client):
    build(client, "P", [("P", "1")])
    body = exposure(client, "P")
    assert body["exits"] == []
    assert body["unresolved"][0]["kind"] == "cycle"
    assert body["unresolved"][0]["fund_ids"] == ["P"]
    assert body["unresolved"][0]["trapped_weight"] == "1/1"


def test_missing_registered_fund_is_reported_per_fund(client):
    client.put("/funds/M")
    build(client, "T", [("M", "1/3"), ("Z", "2/3")])
    body = exposure(client, "T")
    assert as_map(body["exits"]) == {"Z": "2/3"}
    group = body["unresolved"][0]
    assert group["kind"] == "missing"
    assert group["fund_ids"] == ["M"]
    assert group["trapped_weight"] == "1/3"
    assert group["details"]["referenced_by"] == ["T"]
    assert body["grand_total_weight"] == "1/1"


def test_missing_fund_behind_another_fund_is_still_counted(client):
    # T -> M (registered, no report) -> unknown. M is a sink; T's weight on M is
    # unresolved and the chain stops there.
    client.put("/funds/M")
    build(client, "T", [("M", "1/2"), ("B", "1/2")])
    build(client, "B", [("S", "1")])
    body = exposure(client, "T")
    assert as_map(body["exits"]) == {"S": "1/2"}
    assert body["unresolved"][0]["fund_ids"] == ["M"]
    assert body["unresolved"][0]["trapped_weight"] == "1/2"
    assert body["grand_total_weight"] == "1/1"


def test_unregistered_identifier_is_a_security_not_a_missing_fund(client):
    build(client, "T", [("NOT-A-FUND", "1")])
    body = exposure(client, "T")
    assert as_map(body["exits"]) == {"NOT-A-FUND": "1/1"}
    assert body["unresolved"] == []


def test_missing_and_cycle_together_sum_to_one(client):
    client.put("/funds/M")
    build(client, "C", [("D", "1")])
    build(client, "D", [("C", "1")])
    build(client, "T", [("M", "1/6"), ("C", "1/3"), ("S", "1/2")])
    body = exposure(client, "T")
    assert as_map(body["exits"]) == {"S": "1/2"}
    weights = {tuple(group["fund_ids"]): group["trapped_weight"] for group in body["unresolved"]}
    assert weights == {("M",): "1/6", ("C", "D"): "1/3"}
    assert body["total_exit_weight"] == "1/2"
    assert body["total_unresolved_weight"] == "1/2"
    assert body["grand_total_weight"] == "1/1"


def test_diamond_reconverges_without_double_counting(client):
    build(client, "T", [("L", "1/2"), ("R", "1/2")])
    build(client, "L", [("S", "1/2"), ("X", "1/2")])
    build(client, "R", [("S", "1/2"), ("Y", "1/2")])
    body = exposure(client, "T")
    assert as_map(body["exits"]) == {"S": "1/2", "X": "1/4", "Y": "1/4"}
    assert body["grand_total_weight"] == "1/1"


def test_fund_not_reachable_is_not_read(client):
    build(client, "T", [("S", "1")])
    build(client, "UNRELATED", [("Q", "1")])
    body = exposure(client, "T")
    assert body["funds_considered"] == ["T"]
    assert body["reports_used"] == {"T": 1}


def test_exposure_of_missing_report_is_404(client):
    response = client.get("/funds/NOPE/exposure")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "FUND_REPORT_NOT_FOUND"


def test_deep_chain_does_not_hit_recursion_limit(client):
    depth = 400
    for index in range(depth):
        nxt = f"F{index + 1}" if index + 1 < depth else None
        rows = [("S", "1/2"), (nxt, "1/2")] if nxt else [("S", "1")]
        build(client, f"F{index}", rows)
    body = exposure(client, "F0")
    assert as_map(body["exits"]) == {"S": "1/1"}
    assert body["grand_total_weight"] == "1/1"
    assert len(body["funds_considered"]) == depth


def response_weights_sum_to_one(body):
    total = Fraction(0)
    for row in body["exits"]:
        total += Fraction(row["weight"])
    for group in body["unresolved"]:
        total += Fraction(group["trapped_weight"])
    return total


def test_random_universe_always_balances(client):
    # Build a pseudo-random fund graph with cycles, missing funds and exits,
    # then assert every target's output sums to exactly 1.
    import random

    rng = random.Random(20261130)
    funds = [f"X{i}" for i in range(12)]
    client.put("/funds/X0")  # registered but no report -> missing everywhere
    for fund in funds[1:]:
        size = rng.randint(1, 5)
        securities = [f"SEC-{fund}-{i}" for i in range(size - 1)]
        others = [f for f in funds if f != fund]
        fund_legs = rng.sample(others, min(len(others), rng.randint(0, 2)))
        picks = securities + fund_legs
        if not picks:
            picks = [f"SEC-{fund}-only"]
        weights = [rng.randint(1, 9) for _ in picks]
        # Normalise to exact fractions summing to 1 by construction.
        total = sum(weights)
        rows = []
        for (label, weight) in zip(picks, weights):
            rows.append((label, f"{weight}/{total}"))
        assert sum(Fraction(w) for _, w in rows) == 1
        put_report(client, fund, rows)

    for fund in funds[1:]:
        body = exposure(client, fund)
        assert body["grand_total_weight"] == "1/1"
        assert response_weights_sum_to_one(body) == 1
        assert body["funds_considered"] == sorted(
            set(body["funds_considered"])
        )
