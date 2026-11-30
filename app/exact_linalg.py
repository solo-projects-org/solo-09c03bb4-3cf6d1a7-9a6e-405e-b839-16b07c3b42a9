"""Exact linear algebra used by the look-through engine.

The absorption equations for one strongly connected group of funds are a dense
rational linear system. Solving it with :class:`fractions.Fraction` at every
arithmetic step is exact but slow for larger groups because numerators grow at
every operation. The solver here first scales each equation to integer
coefficients, then runs fraction-free (Bareiss) forward elimination in which
each step divides exactly by the previous pivot, keeping intermediate integers
at determinant size. Back substitution against the triangular system finishes
in exact rational arithmetic.

If exact divisibility ever fails (it does not for well-formed input, but the
guard keeps the solver honest), the routine falls back to plain rational
Gauss-Jordan, which is slower but unconditionally exact.
"""

from __future__ import annotations

from fractions import Fraction
from math import gcd


class SingularSystemError(ArithmeticError):
    pass


def _lcm(a: int, b: int) -> int:
    return abs(a // gcd(a, b) * b) if a and b else 0


def _scale_rows_to_int(
    matrix: list[list[Fraction]], rhs: list[list[Fraction]]
) -> tuple[list[list[int]], list[list[int]]]:
    int_matrix: list[list[int]] = []
    int_rhs: list[list[int]] = []
    for row, right in zip(matrix, rhs):
        factor = 1
        for value in row:
            factor = _lcm(factor, value.denominator)
        for value in right:
            factor = _lcm(factor, value.denominator)
        int_matrix.append([int(value * factor) for value in row])
        int_rhs.append([int(value * factor) for value in right])
    return int_matrix, int_rhs


def _fraction_free(
    matrix: list[list[int]], rhs: list[list[int]]
) -> list[list[Fraction]]:
    """Fraction-free forward elimination plus exact back substitution."""

    size = len(matrix)
    columns = len(rhs[0])
    augmented = [row + right for row, right in zip(matrix, rhs)]
    previous_pivot = 1

    for column in range(size - 1):
        pivot_row = None
        for candidate in range(column, size):
            if augmented[candidate][column] != 0:
                pivot_row = candidate
                break
        if pivot_row is None:
            raise SingularSystemError("singular absorption matrix")
        if pivot_row != column:
            augmented[column], augmented[pivot_row] = (
                augmented[pivot_row],
                augmented[column],
            )
            # Row swaps break the minor identity exact division relies on;
            # restart the division chain so later divisions are exact.
            previous_pivot = 1

        pivot = augmented[column][column]
        pivot_line = augmented[column]
        for row in range(column + 1, size):
            line = augmented[row]
            factor = line[column]
            for index in range(column + 1, size + columns):
                numerator = line[index] * pivot - factor * pivot_line[index]
                quotient, remainder = divmod(numerator, previous_pivot)
                if remainder:
                    raise _NotDivisible
                line[index] = quotient
            line[column] = 0
        previous_pivot = pivot

    if augmented[size - 1][size - 1] == 0:
        raise SingularSystemError("singular absorption matrix")

    solution: list[list[Fraction]] = [[Fraction(0)] * columns for _ in range(size)]
    for row in range(size - 1, -1, -1):
        line = augmented[row]
        for column in range(columns):
            value = Fraction(line[size + column])
            for inner in range(row + 1, size):
                if line[inner]:
                    value -= line[inner] * solution[inner][column]
            solution[row][column] = value / line[row]
    return solution


class _NotDivisible(Exception):
    pass


def _rational_gauss_jordan(
    matrix: list[list[Fraction]], rhs: list[list[Fraction]]
) -> list[list[Fraction]]:
    size = len(matrix)
    width = size + len(rhs[0])
    augmented = [
        [Fraction(value) for value in row] + [Fraction(value) for value in right]
        for row, right in zip(matrix, rhs)
    ]
    for column in range(size):
        pivot_row = next(
            (row for row in range(column, size) if augmented[row][column] != 0),
            None,
        )
        if pivot_row is None:
            raise SingularSystemError("singular absorption matrix")
        if pivot_row != column:
            augmented[column], augmented[pivot_row] = (
                augmented[pivot_row],
                augmented[column],
            )
        pivot = augmented[column][column]
        pivot_line = [value / pivot for value in augmented[column]]
        augmented[column] = pivot_line
        for row in range(size):
            if row == column:
                continue
            factor = augmented[row][column]
            if factor == 0:
                continue
            line = augmented[row]
            augmented[row] = [
                value - factor * pivot_value
                for value, pivot_value in zip(line, pivot_line)
            ]
    return [row[size:] for row in augmented]


def solve_exact(
    matrix: list[list[Fraction]], rhs: list[list[Fraction]]
) -> list[list[Fraction]]:
    """Solve ``matrix @ X = rhs`` exactly, with X of shape ``(n, m)``."""

    size = len(matrix)
    if size == 0:
        return []
    if any(len(row) != size for row in matrix):
        raise ValueError("matrix must be square")
    if len(rhs) != size:
        raise ValueError("rhs row count must match matrix")
    columns = len(rhs[0]) if rhs else 0
    if columns == 0:
        return [[] for _ in range(size)]

    int_matrix, int_rhs = _scale_rows_to_int(matrix, rhs)
    try:
        return _fraction_free(int_matrix, int_rhs)
    except _NotDivisible:
        return _rational_gauss_jordan(matrix, rhs)
