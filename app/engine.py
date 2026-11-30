"""Exact look-through engine.

A fund report is treated as a row-stochastic transition matrix: a fund points
to terminal securities (exits), to other funds, or to missing funds. Only fund
reports reachable from the target's holdings are loaded from the supplied
snapshot.

Exposure to terminal securities is the absorption probability of the target
fund in that Markov chain. For a strongly connected group of funds, absorption
is solved exactly with fraction-free elimination over rationals, so the result
correctly accounts for arbitrary repeated looping before the mass leaves
through an exit.

Strongly connected groups with no outgoing edge at all can never exit. Their
entire entering mass is reported as an unresolved cycle group. Funds whose
report is absent from the snapshot are unresolved missing-fund sinks reported
per fund. Since every report row is positive and each report sums to exactly 1,
terminal exits plus unresolved groups always sum to exactly 1.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from fractions import Fraction
from typing import Mapping

from .exact_linalg import SingularSystemError, solve_exact
from .repository import Snapshot

Outcome = tuple[str, object]
# ("security", security_id) | ("missing", fund_id) | ("cycle", (fund_id, ...))


class LookThroughError(RuntimeError):
    """Internal invariant violation while unwinding exposure."""


@dataclass(frozen=True)
class FundData:
    fund_id: str
    holdings: Mapping[str, Fraction]
    report_version: int | None


@dataclass(frozen=True)
class MissingFund:
    fund_id: str
    weight: Fraction
    referenced_by: tuple[str, ...]


@dataclass(frozen=True)
class CycleGroupExposure:
    fund_ids: tuple[str, ...]
    weight: Fraction
    entered_from: tuple[str, ...]


@dataclass(frozen=True)
class LookThroughResult:
    fund_id: str
    snapshot_version: int
    exits: Mapping[str, Fraction]
    missing: tuple[MissingFund, ...]
    cycles: tuple[CycleGroupExposure, ...]
    reports_used: Mapping[str, int]
    reachable_funds: tuple[str, ...]

    @property
    def total_exit(self) -> Fraction:
        return sum(self.exits.values(), Fraction(0))

    @property
    def total_missing(self) -> Fraction:
        return sum((item.weight for item in self.missing), Fraction(0))

    @property
    def total_cycle(self) -> Fraction:
        return sum((item.weight for item in self.cycles), Fraction(0))

    @property
    def total_unresolved(self) -> Fraction:
        return self.total_missing + self.total_cycle

    @property
    def grand_total(self) -> Fraction:
        return self.total_exit + self.total_unresolved


def _outcome_key(outcome: Outcome) -> tuple[str, str]:
    return outcome[0], str(outcome[1])


def _gather_nodes(snapshot: Snapshot, target: str) -> dict[str, FundData]:
    """Load only reports reachable through the target's holdings.

    An identifier is a fund when it is registered or has a stored report.
    Anything else is a terminal security. A reachable fund without a stored
    report becomes a missing sink; traversal does not proceed through it.
    """

    nodes: dict[str, FundData] = {}
    queue: deque[str] = deque([target])
    while queue:
        fund_id = queue.popleft()
        if fund_id in nodes:
            continue
        report = snapshot.get_report(fund_id)
        if report is None:
            nodes[fund_id] = FundData(
                fund_id=fund_id, holdings={}, report_version=None
            )
            continue

        holdings = dict(report.holdings)
        nodes[fund_id] = FundData(
            fund_id=fund_id,
            holdings=holdings,
            report_version=report.version,
        )
        for security_id in holdings:
            if security_id in nodes:
                continue
            if snapshot.is_registered(security_id) or snapshot.has_report(security_id):
                queue.append(security_id)
    return nodes


def _is_missing(node: FundData) -> bool:
    return node.report_version is None


def _strongly_connected_components(
    nodes: Mapping[str, FundData],
    adjacency: Mapping[str, list[tuple[str, Fraction]]],
) -> list[list[str]]:
    """Iterative Kosaraju; avoids recursion limits on deep fund chains."""

    visited: set[str] = set()
    finish_order: list[str] = []
    for start in sorted(nodes):
        if start in visited:
            continue
        visited.add(start)
        stack: list[tuple[str, int]] = [(start, 0)]
        while stack:
            node, index = stack[-1]
            neighbours = sorted(target for target, _ in adjacency[node])
            if index < len(neighbours):
                stack[-1] = (node, index + 1)
                nxt = neighbours[index]
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append((nxt, 0))
            else:
                finish_order.append(node)
                stack.pop()

    reverse: dict[str, list[str]] = {node: [] for node in nodes}
    for node, targets in adjacency.items():
        for target, _ in targets:
            reverse[target].append(node)

    components: list[list[str]] = []
    visited.clear()
    for start in reversed(finish_order):
        if start in visited:
            continue
        component: list[str] = []
        stack = [start]
        visited.add(start)
        while stack:
            node = stack.pop()
            component.append(node)
            for predecessor in reverse[node]:
                if predecessor not in visited:
                    visited.add(predecessor)
                    stack.append(predecessor)
        components.append(sorted(component))
    return components


def _condensation_postorder(
    components: list[list[str]],
    scc_of: Mapping[str, int],
    adjacency: Mapping[str, list[tuple[str, Fraction]]],
) -> list[int]:
    """Components ordered downstream-first, so exits are solved first."""

    dag: list[set[int]] = [set() for _ in components]
    for fund_id, targets in adjacency.items():
        source = scc_of[fund_id]
        for target, _ in targets:
            sink = scc_of[target]
            if source != sink:
                dag[source].add(sink)

    visited: set[int] = set()
    postorder: list[int] = []
    for start in range(len(components)):
        if start in visited:
            continue
        visited.add(start)
        stack: list[tuple[int, int]] = [(start, 0)]
        while stack:
            node, index = stack[-1]
            targets = sorted(dag[node])
            if index < len(targets):
                stack[-1] = (node, index + 1)
                nxt = targets[index]
                if nxt not in visited:
                    visited.add(nxt)
                    stack.append((nxt, 0))
            else:
                postorder.append(node)
                stack.pop()
    return postorder


def _solve_absorption(
    component: list[str],
    scc_of: Mapping[str, int],
    nodes: Mapping[str, FundData],
    adjacency: Mapping[str, list[tuple[str, Fraction]]],
    absorption: Mapping[str, Mapping[Outcome, Fraction]],
) -> dict[str, dict[Outcome, Fraction]]:
    """Solve ``(I - Q) A = R`` exactly for one strongly connected group.

    ``Q`` holds transition probabilities within the group, ``R`` maps each fund
    directly to already-resolved outcomes of downstream components. Terminal
    securities count as immediate exits of the fund that holds them.
    """

    size = len(component)
    local_index = {fund_id: index for index, fund_id in enumerate(component)}
    q: list[list[Fraction]] = [[Fraction(0) for _ in range(size)] for _ in range(size)]
    r: list[dict[Outcome, Fraction]] = [dict() for _ in range(size)]

    for fund_id in component:
        row = local_index[fund_id]
        for target_id, weight in adjacency[fund_id]:
            if scc_of[target_id] == scc_of[fund_id]:
                q[row][local_index[target_id]] += weight
            else:
                for outcome, probability in absorption[target_id].items():
                    r[row][outcome] = r[row].get(outcome, Fraction(0)) + weight * probability
        for security_id, weight in nodes[fund_id].holdings.items():
            if security_id not in nodes:
                outcome: Outcome = ("security", security_id)
                r[row][outcome] = r[row].get(outcome, Fraction(0)) + weight

    outcomes = sorted({outcome for row in r for outcome in row}, key=_outcome_key)
    if not outcomes:
        raise LookThroughError(f"non-dead component {component!r} has no exit")

    matrix = [
        [
            (Fraction(1) if row == column else Fraction(0)) - q[row][column]
            for column in range(size)
        ]
        for row in range(size)
    ]
    rhs = [[r[row].get(outcome, Fraction(0)) for outcome in outcomes] for row in range(size)]
    try:
        solution = solve_exact(matrix, rhs)
    except SingularSystemError as exc:
        raise LookThroughError(
            f"singular absorption matrix for component {component!r}"
        ) from exc

    solved: dict[str, dict[Outcome, Fraction]] = {}
    for row, fund_id in enumerate(component):
        row_result = {
            outcome: value
            for outcome, value in zip(outcomes, solution[row])
            if value != 0
        }
        total = sum(row_result.values(), Fraction(0))
        if total != 1:
            raise LookThroughError(
                f"absorption for {fund_id!r} sums to {total!r}, expected 1"
            )
        solved[fund_id] = row_result
    return solved


def look_through(snapshot: Snapshot, target: str) -> LookThroughResult:
    nodes = _gather_nodes(snapshot, target)

    adjacency: dict[str, list[tuple[str, Fraction]]] = {
        fund_id: [
            (security_id, weight)
            for security_id, weight in data.holdings.items()
            if security_id in nodes
        ]
        for fund_id, data in nodes.items()
    }

    components = _strongly_connected_components(nodes, adjacency)
    scc_of = {
        fund_id: index
        for index, component in enumerate(components)
        for fund_id in component
    }
    postorder = _condensation_postorder(components, scc_of, adjacency)

    absorption: dict[str, dict[Outcome, Fraction]] = {}
    for component_index in postorder:
        component = components[component_index]
        if len(component) == 1 and _is_missing(nodes[component[0]]):
            fund_id = component[0]
            absorption[fund_id] = {("missing", fund_id): Fraction(1)}
            continue

        has_external = False
        for fund_id in component:
            for security_id in nodes[fund_id].holdings:
                if security_id not in nodes or scc_of[security_id] != component_index:
                    has_external = True
                    break
            if has_external:
                break

        if not has_external:
            # A closed loop: all entering mass is trapped forever.
            outcome: Outcome = ("cycle", tuple(sorted(component)))
            for fund_id in component:
                absorption[fund_id] = {outcome: Fraction(1)}
            continue

        absorption.update(
            _solve_absorption(component, scc_of, nodes, adjacency, absorption)
        )

    target_outcomes = absorption.get(target)
    if target_outcomes is None:
        raise LookThroughError(f"no absorption computed for target {target!r}")

    exits: dict[str, Fraction] = {}
    missing: dict[str, Fraction] = {}
    cycles: dict[tuple[str, ...], Fraction] = {}
    for outcome, weight in target_outcomes.items():
        if weight == 0:
            continue
        kind, payload = outcome
        if kind == "security":
            assert isinstance(payload, str)
            exits[payload] = exits.get(payload, Fraction(0)) + weight
        elif kind == "missing":
            assert isinstance(payload, str)
            missing[payload] = missing.get(payload, Fraction(0)) + weight
        elif kind == "cycle":
            assert isinstance(payload, tuple)
            cycles[payload] = cycles.get(payload, Fraction(0)) + weight
        else:  # pragma: no cover - defensive
            raise LookThroughError(f"unknown outcome {outcome!r}")

    missing_referrers: dict[str, set[str]] = {}
    cycle_entry: dict[tuple[str, ...], set[str]] = {}
    for fund_id, data in nodes.items():
        source_component = scc_of[fund_id]
        for security_id in data.holdings:
            if security_id not in nodes:
                continue
            if _is_missing(nodes[security_id]):
                missing_referrers.setdefault(security_id, set()).add(fund_id)
            target_component = scc_of[security_id]
            if target_component != source_component:
                members = tuple(sorted(components[target_component]))
                if members in cycles:
                    cycle_entry.setdefault(members, set()).add(fund_id)

    total = (
        sum(exits.values(), Fraction(0))
        + sum(missing.values(), Fraction(0))
        + sum(cycles.values(), Fraction(0))
    )
    if total != 1:
        raise LookThroughError(
            f"look-through of {target!r} sums to {total!r}, expected 1"
        )

    reports_used = {
        fund_id: int(data.report_version)
        for fund_id, data in nodes.items()
        if data.report_version is not None
    }

    return LookThroughResult(
        fund_id=target,
        snapshot_version=snapshot.version,
        exits=dict(sorted(exits.items())),
        missing=tuple(
            MissingFund(
                fund_id=missing_id,
                weight=weight,
                referenced_by=tuple(sorted(missing_referrers.get(missing_id, ()))),
            )
            for missing_id, weight in sorted(missing.items())
        ),
        cycles=tuple(
            CycleGroupExposure(
                fund_ids=members,
                weight=weight,
                entered_from=tuple(sorted(cycle_entry.get(members, ()))),
            )
            for members, weight in sorted(cycles.items())
        ),
        reports_used=dict(sorted(reports_used.items())),
        reachable_funds=tuple(sorted(nodes)),
    )
