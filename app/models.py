"""Pydantic request/response models.

Weights are carried as exact rationals. JSON floats are rejected outright: a
client must send ``"1/3"``, ``"0.25"`` (an exact decimal), or an integer. On the
way out every weight is rendered as ``"numerator/denominator"``.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal, Union

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from .fractions_util import FractionParseError, parse_exact

SecurityId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f/.][^\x00-\x1f\x7f/]*$"),
]
FundId = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=r"^[^\x00-\x1f\x7f/.][^\x00-\x1f\x7f/]*$"),
]
WeightInput = Union[int, str]


class HoldingRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    security_id: SecurityId
    weight: WeightInput

    @field_validator("weight", mode="before")
    @classmethod
    def _reject_inexact_or_nonpositive(cls, raw: object) -> str:
        try:
            value = parse_exact(raw)
        except FractionParseError as exc:
            raise ValueError(str(exc)) from exc
        if value <= 0:
            raise ValueError("weight must be a positive fraction")
        return f"{value.numerator}/{value.denominator}"


class ReportSubmission(BaseModel):
    """A complete replacement snapshot for one fund.

    ``fund_id`` in the body is optional; when supplied it must match the path.
    """

    model_config = ConfigDict(extra="forbid")

    fund_id: FundId | None = None
    holdings: list[HoldingRow] = Field(min_length=1, max_length=5000)

    @field_validator("holdings")
    @classmethod
    def _no_duplicate_securities(cls, rows: list[HoldingRow]) -> list[HoldingRow]:
        seen: set[str] = set()
        for row in rows:
            if row.security_id in seen:
                raise ValueError(f"duplicate holding for security {row.security_id!r}")
            seen.add(row.security_id)
        return rows


class FundRegistration(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fund_id: FundId | None = None


class FundRegistrationAccepted(BaseModel):
    fund_id: str
    created: bool
    has_report: bool


class ReportAccepted(BaseModel):
    fund_id: str
    version: int
    holding_count: int
    total_weight: str
    updated_at: str


class ExitShare(BaseModel):
    security_id: str
    weight: str


class UnresolvedGroup(BaseModel):
    kind: Literal["missing", "cycle"]
    fund_ids: list[str]
    trapped_weight: str
    details: dict[str, Any] | None = None


class ExposureResponse(BaseModel):
    """Exact look-through result for one target fund.

    ``exits`` lists fully unwound terminal security exposure; ``unresolved``
    lists weight trapped in missing reports or exitless circular fund groups.
    Together, ``total_exit_weight`` and ``total_unresolved_weight`` sum to
    exactly ``1/1`` for any accepted target report.
    """

    model_config = ConfigDict(extra="forbid")

    fund_id: str
    snapshot_version: int
    snapshot_state: Literal["committed"]
    exits: list[ExitShare]
    unresolved: list[UnresolvedGroup]
    total_exit_weight: str
    total_unresolved_weight: str
    grand_total_weight: str
    funds_considered: list[str]
    reports_used: dict[str, int]
