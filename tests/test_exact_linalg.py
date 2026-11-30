"""Unit tests for the exact linear algebra used by the look-through engine."""

from __future__ import annotations

import random
from fractions import Fraction

import pytest

from app.exact_linalg import (
    SingularSystemError,
    _rational_gauss_jordan,
    solve_exact,
)


def multiply(matrix, vector):
    return [
        sum((value * entry for value, entry in zip(row, vector)), Fraction(0))
        for row in matrix
    ]


def test_solves_two_by_two_exactly():
    matrix = [
        [Fraction(1), Fraction(-1, 2)],
        [Fraction(-1, 2), Fraction(1)],
    ]
    rhs = [[Fraction(1, 2)], [Fraction(1, 2)]]
    solution = solve_exact(matrix, rhs)
    assert solution == [[Fraction(1)], [Fraction(1)]]
    assert multiply(matrix, [row[0] for row in solution]) == [Fraction(1, 2), Fraction(1, 2)]


def test_handles_zero_leading_pivot():
    matrix = [
        [Fraction(0), Fraction(1)],
        [Fraction(1), Fraction(0)],
    ]
    rhs = [[Fraction(2)], [Fraction(3)]]
    assert solve_exact(matrix, rhs) == [[Fraction(3)], [Fraction(2)]]


def test_singular_system_rejected():
    matrix = [
        [Fraction(1), Fraction(2)],
        [Fraction(2), Fraction(4)],
    ]
    with pytest.raises(SingularSystemError):
        solve_exact(matrix, [[Fraction(1)], [Fraction(2)]])


def test_matches_rational_solver_on_random_systems():
    rng = random.Random(2026)
    checked = 0
    while checked < 300:
        size = rng.randint(1, 6)
        columns = rng.randint(1, 3)
        matrix = [
            [Fraction(rng.randint(-4, 4)) for _ in range(size)]
            for _ in range(size)
        ]
        rhs = [
            [Fraction(rng.randint(-4, 4)) for _ in range(columns)]
            for _ in range(size)
        ]
        try:
            solution = solve_exact(matrix, rhs)
        except SingularSystemError:
            continue
        assert solution == _rational_gauss_jordan(matrix, rhs)
        checked += 1


def test_fractional_matrix_and_rhs():
    matrix = [
        [Fraction(3, 4), Fraction(1, 4)],
        [Fraction(1, 4), Fraction(3, 4)],
    ]
    rhs = [[Fraction(1, 2)], [Fraction(1, 2)]]
    solution = solve_exact(matrix, rhs)
    assert solution == [[Fraction(1, 2)], [Fraction(1, 2)]]


def test_empty_system():
    assert solve_exact([], []) == []
