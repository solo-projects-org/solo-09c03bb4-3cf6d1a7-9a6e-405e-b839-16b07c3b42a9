"""FastAPI application: fund report submission and look-through queries."""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import asynccontextmanager
from fractions import Fraction
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from .engine import LookThroughError, look_through
from .fractions_util import fraction_to_json
from .models import (
    ExposureResponse,
    ExitShare,
    FundRegistration,
    FundRegistrationAccepted,
    ReportAccepted,
    ReportSubmission,
    UnresolvedGroup,
)
from .repository import Database, ReportValidationError, UnknownFundError


DEFAULT_DB = Path(__file__).resolve().parent.parent / "data" / "funds.sqlite3"

FUND_ID_PATTERN = re.compile(r"^[^\x00-\x1f\x7f/.][^\x00-\x1f\x7f/]{0,127}$")


def validate_fund_id(fund_id: str) -> str:
    candidate = fund_id.strip()
    if not FUND_ID_PATTERN.fullmatch(candidate):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_FUND_ID",
                "message": "fund_id must be 1-128 characters without slashes or control characters",
                "fund_id": fund_id,
            },
        )
    return candidate


def create_app(database: Database | None = None) -> FastAPI:
    db = database or Database(os.environ.get("FUND_DB_PATH", str(DEFAULT_DB)))

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        db.initialize()
        yield

    app = FastAPI(
        title="Fund Look-Through Service",
        version="1.0.0",
        description=(
            "Accept per-fund holdings snapshots with exact rational weights and "
            "compute exact look-through exposure, including recursive circular "
            "holdings."
        ),
        lifespan=lifespan,
    )
    app.state.db = db

    @app.exception_handler(RequestValidationError)
    async def _validation_error(_: Request, exc: RequestValidationError):
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "code": "INVALID_REQUEST",
                    "message": "request body failed validation",
                    "errors": jsonable_errors(exc.errors()),
                }
            },
        )

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.put(
        "/funds/{fund_id}",
        response_model=FundRegistrationAccepted,
        status_code=201,
        responses={200: {"description": "Fund was already registered"}},
    )
    def register_fund(fund_id: str, registration: FundRegistration | None = None) -> JSONResponse:
        fund_id = validate_fund_id(fund_id)
        if registration is not None and registration.fund_id != fund_id:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "FUND_ID_MISMATCH",
                    "message": "path fund_id does not match body fund_id",
                },
            )
        created = db.register_fund(fund_id)
        has_report = db.has_report(fund_id)
        return JSONResponse(
            status_code=201 if created else 200,
            content=FundRegistrationAccepted(
                fund_id=fund_id, created=created, has_report=has_report
            ).model_dump(),
        )

    @app.put(
        "/funds/{fund_id}/report",
        response_model=ReportAccepted,
        status_code=201,
        responses={
            409: {"description": "Report rejected; the previous report is kept"},
            422: {"description": "Malformed request"},
        },
    )
    def submit_report(fund_id: str, submission: ReportSubmission) -> JSONResponse:
        fund_id = validate_fund_id(fund_id)
        if submission.fund_id is not None and submission.fund_id != fund_id:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "FUND_ID_MISMATCH",
                    "message": "path fund_id does not match body fund_id",
                    "path_fund_id": fund_id,
                    "body_fund_id": submission.fund_id,
                },
            )
        holdings = [
            (row.security_id, Fraction(*map(int, row.weight.split("/"))))
            for row in submission.holdings
        ]
        try:
            stored = db.submit_report(fund_id, holdings)
        except ReportValidationError as exc:
            return JSONResponse(
                status_code=409,
                content={
                    "detail": {
                        "code": exc.code,
                        "message": exc.message,
                        "details": exc.details,
                    }
                },
            )
        except sqlite3.OperationalError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "DATABASE_BUSY", "message": str(exc)},
            ) from exc
        total = sum((weight for _, weight in stored.holdings), Fraction(0))
        return JSONResponse(
            status_code=201,
            content=ReportAccepted(
                fund_id=stored.fund_id,
                version=stored.version,
                holding_count=len(stored.holdings),
                total_weight=fraction_to_json(total),
                updated_at=stored.updated_at,
            ).model_dump(),
        )

    @app.get("/funds/{fund_id}/report")
    def get_report(fund_id: str) -> dict:
        fund_id = validate_fund_id(fund_id)
        try:
            report = db.current_report(fund_id)
        except UnknownFundError:
            raise _not_found(fund_id)
        return {
            "fund_id": report.fund_id,
            "version": report.version,
            "updated_at": report.updated_at,
            "holdings": [
                {"security_id": sid, "weight": fraction_to_json(weight)}
                for sid, weight in report.holdings
            ],
        }

    @app.get("/funds/{fund_id}/exposure", response_model=ExposureResponse)
    def fund_exposure(fund_id: str) -> ExposureResponse:
        fund_id = validate_fund_id(fund_id)
        try:
            # One deferred transaction pins every report read here to the same
            # committed state; concurrent submissions stay invisible.
            with db.snapshot() as snapshot:
                if snapshot.get_report(fund_id) is None:
                    raise UnknownFundError(fund_id)
                result = look_through(snapshot, fund_id)
        except UnknownFundError:
            raise _not_found(fund_id)
        except LookThroughError as exc:
            raise HTTPException(
                status_code=500,
                detail={"code": "LOOK_THROUGH_FAILED", "message": str(exc)},
            ) from exc
        except sqlite3.OperationalError as exc:
            raise HTTPException(
                status_code=503,
                detail={"code": "DATABASE_BUSY", "message": str(exc)},
            ) from exc

        if result.grand_total != 1:
            raise HTTPException(
                status_code=500,
                detail={
                    "code": "INTERNAL_TOTAL_MISMATCH",
                    "message": "exposure did not sum to 1",
                    "total": fraction_to_json(result.grand_total),
                },
            )

        unresolved = [
            UnresolvedGroup(
                kind="missing",
                fund_ids=[item.fund_id],
                trapped_weight=fraction_to_json(item.weight),
                details={"referenced_by": list(item.referenced_by)},
            )
            for item in result.missing
        ]
        unresolved.extend(
            UnresolvedGroup(
                kind="cycle",
                fund_ids=list(item.fund_ids),
                trapped_weight=fraction_to_json(item.weight),
                details={"entered_from": list(item.entered_from)},
            )
            for item in result.cycles
        )
        unresolved.sort(key=lambda group: (group.kind, group.fund_ids))

        return ExposureResponse(
            fund_id=fund_id,
            snapshot_version=result.snapshot_version,
            snapshot_state="committed",
            exits=[
                ExitShare(security_id=sid, weight=fraction_to_json(weight))
                for sid, weight in result.exits.items()
            ],
            unresolved=unresolved,
            total_exit_weight=fraction_to_json(result.total_exit),
            total_unresolved_weight=fraction_to_json(result.total_unresolved),
            grand_total_weight=fraction_to_json(result.grand_total),
            funds_considered=list(result.reachable_funds),
            reports_used=result.reports_used,
        )

    @app.get("/funds")
    def list_funds() -> dict:
        reports = db.list_reports()
        registered = db.list_registered_funds()
        report_ids = {report["fund_id"] for report in reports}
        return {
            "funds": [
                {**report, "has_report": True} for report in reports
            ]
            + [
                {"fund_id": fund_id, "has_report": False}
                for fund_id in registered
                if fund_id not in report_ids
            ]
        }

    return app


def jsonable_errors(errors: list[dict]) -> list[dict]:
    cleaned = []
    for error in errors:
        item = dict(error)
        item.pop("ctx", None)
        item.pop("url", None)
        item["loc"] = [str(part) for part in item.get("loc", ())]
        cleaned.append(item)
    return cleaned


def _not_found(fund_id: str) -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={
            "code": "FUND_REPORT_NOT_FOUND",
            "message": f"fund {fund_id!r} has no accepted report",
            "fund_id": fund_id,
        },
    )


app = create_app()
