"""Exact rational helpers used across the API and the look-through engine."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from fractions import Fraction


class FractionParseError(ValueError):
    """Raised when a weight cannot be interpreted as an exact fraction."""


def parse_exact(raw: object, *, field: str = "weight") -> Fraction:
    """Parse a user supplied weight into an exact ``Fraction``.

    Accepts ints, exact decimal strings (``"0.25"``), and ``"a/b"`` ratio
    strings. Floats are rejected because they cannot represent decimal
    fractions reliably; JSON clients should send the weight as a string or an
    integer.
    """
    if isinstance(raw, bool):
        raise FractionParseError(f"{field} must be a rational number, got a boolean")
    if isinstance(raw, int):
        return Fraction(raw)
    if isinstance(raw, Fraction):
        return raw
    if isinstance(raw, float):
        raise FractionParseError(
            f"{field} must not be a JSON float; send a decimal or \"a/b\" string"
        )
    if isinstance(raw, Decimal):
        if not raw.is_finite():
            raise FractionParseError(f"{field} must be finite")
        return Fraction(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise FractionParseError(f"{field} must not be empty")
        try:
            if "/" in text:
                numerator, _, denominator = text.partition("/")
                value = Fraction(int(numerator.strip()), int(denominator.strip()))
                return value
            return Fraction(Decimal(text))
        except (InvalidOperation, ValueError, ZeroDivisionError) as exc:
            raise FractionParseError(f"{field} is not a valid fraction: {raw!r}") from exc
    raise FractionParseError(f"{field} has unsupported type {type(raw).__name__}")


def fraction_to_json(value: Fraction) -> str:
    """Render a fraction as an exact ``"numerator/denominator"`` string."""
    value = Fraction(value)
    return f"{value.numerator}/{value.denominator}"
