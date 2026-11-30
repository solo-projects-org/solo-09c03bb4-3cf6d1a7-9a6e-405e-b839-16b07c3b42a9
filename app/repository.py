"""SQLite persistence with atomic report replacement and consistent snapshots.

Every fund report is stored as a set of exact numerator/denominator pairs. A
report becomes visible only after its whole row set has been validated and
committed; a rejected report never touches the previously stored one.

Reads for a look-through query use one deferred SQLite transaction. SQLite's
WAL mode pins that read transaction to the database state at its first read, so
reports committed by concurrent requests during the query remain invisible to
the query and every report it sees comes from the same committed state.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from fractions import Fraction
from pathlib import Path
from typing import Iterable, Iterator

from .fractions_util import fraction_to_json


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS funds (
    fund_id       TEXT PRIMARY KEY,
    registered_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS fund_reports (
    fund_id      TEXT PRIMARY KEY,
    version      INTEGER NOT NULL,
    commit_seq   INTEGER NOT NULL,
    updated_at   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS report_holdings (
    fund_id     TEXT NOT NULL,
    security_id TEXT NOT NULL,
    weight_num  TEXT NOT NULL,
    weight_den  TEXT NOT NULL,
    PRIMARY KEY (fund_id, security_id),
    FOREIGN KEY (fund_id) REFERENCES fund_reports(fund_id) ON DELETE CASCADE
);
"""


class ReportValidationError(ValueError):
    """The submitted report is structurally valid but cannot be accepted."""

    def __init__(self, code: str, message: str, details: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details or {}


class UnknownFundError(LookupError):
    def __init__(self, fund_id: str):
        super().__init__(f"fund {fund_id!r} has no accepted report")
        self.fund_id = fund_id


@dataclass(frozen=True)
class StoredReport:
    fund_id: str
    version: int
    commit_seq: int
    updated_at: str
    holdings: tuple[tuple[str, Fraction], ...]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Database:
    def __init__(self, path: str | Path):
        self.path = str(path)
        self._init_lock = threading.Lock()
        self._initialized = False

    # -- connections -----------------------------------------------------
    def connect(self) -> sqlite3.Connection:
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(
            self.path,
            timeout=30.0,
            isolation_level=None,  # explicit transaction control
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        conn.execute("PRAGMA synchronous = FULL")
        return conn

    def initialize(self) -> None:
        with self._init_lock:
            if self._initialized:
                return
            conn = self.connect()
            try:
                conn.execute("PRAGMA journal_mode = WAL")
                conn.executescript(SCHEMA)
                conn.execute(
                    "INSERT OR IGNORE INTO meta(key, value) VALUES ('commit_seq', '0')"
                )
            finally:
                conn.close()
            self._initialized = True

    # -- write path ------------------------------------------------------
    def register_fund(self, fund_id: str) -> bool:
        self.initialize()
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            cursor = conn.execute(
                "INSERT OR IGNORE INTO funds(fund_id, registered_at) VALUES (?, ?)",
                (fund_id, utc_now()),
            )
            created = cursor.rowcount == 1
            conn.execute("COMMIT")
            return created
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def submit_report(
        self, fund_id: str, holdings: Iterable[tuple[str, Fraction]]
    ) -> StoredReport:
        """Validate and atomically replace one fund's complete report."""
        normalized = self._normalize_holdings(holdings)
        self.initialize()
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._ensure_fund_row(conn, fund_id)
            previous = conn.execute(
                "SELECT version FROM fund_reports WHERE fund_id = ?", (fund_id,)
            ).fetchone()
            version = int(previous["version"]) + 1 if previous else 1

            conn.execute(
                "UPDATE meta SET value = CAST(value AS INTEGER) + 1 WHERE key = 'commit_seq'"
            )
            seq = int(
                conn.execute(
                    "SELECT value FROM meta WHERE key = 'commit_seq'"
                ).fetchone()["value"]
            )
            now = utc_now()

            conn.execute("DELETE FROM report_holdings WHERE fund_id = ?", (fund_id,))
            conn.execute(
                """
                INSERT INTO fund_reports(fund_id, version, commit_seq, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(fund_id) DO UPDATE SET
                    version = excluded.version,
                    commit_seq = excluded.commit_seq,
                    updated_at = excluded.updated_at
                """,
                (fund_id, version, seq, now),
            )
            conn.executemany(
                """
                INSERT INTO report_holdings(fund_id, security_id, weight_num, weight_den)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (
                        fund_id,
                        security_id,
                        str(weight.numerator),
                        str(weight.denominator),
                    )
                    for security_id, weight in normalized
                ],
            )
            conn.execute("COMMIT")
            return StoredReport(
                fund_id=fund_id,
                version=version,
                commit_seq=seq,
                updated_at=now,
                holdings=tuple(normalized),
            )
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    @staticmethod
    def _ensure_fund_row(conn: sqlite3.Connection, fund_id: str) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO funds(fund_id, registered_at) VALUES (?, ?)",
            (fund_id, utc_now()),
        )

    @staticmethod
    def _normalize_holdings(
        holdings: Iterable[tuple[str, Fraction]]
    ) -> list[tuple[str, Fraction]]:
        merged: dict[str, Fraction] = {}
        for security_id, weight in holdings:
            if security_id in merged:
                raise ReportValidationError(
                    "DUPLICATE_SECURITY",
                    f"duplicate holding for security {security_id!r}",
                )
            weight = Fraction(weight)
            if weight <= 0:
                raise ReportValidationError(
                    "NON_POSITIVE_WEIGHT",
                    f"weight for {security_id!r} must be positive",
                    {"security_id": security_id, "weight": fraction_to_json(weight)},
                )
            merged[security_id] = weight
        if not merged:
            raise ReportValidationError(
                "EMPTY_REPORT", "a report must contain at least one holding"
            )
        total = sum(merged.values(), Fraction(0))
        if total != 1:
            raise ReportValidationError(
                "REPORT_TOTAL_NOT_ONE",
                "holding weights must sum to exactly 1; report was not stored",
                {
                    "total": fraction_to_json(total),
                    "expected": "1/1",
                    "difference": fraction_to_json(total - 1),
                },
            )
        return list(merged.items())

    # -- read path -------------------------------------------------------
    @contextmanager
    def snapshot(self) -> Iterator["Snapshot"]:
        self.initialize()
        conn = self.connect()
        try:
            conn.execute("BEGIN DEFERRED")
            # The first read pins the transaction to one committed WAL state.
            version = int(
                conn.execute(
                    "SELECT value FROM meta WHERE key = 'commit_seq'"
                ).fetchone()["value"]
            )
            yield Snapshot(conn, version)
        finally:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            conn.close()

    def current_report(self, fund_id: str) -> StoredReport:
        with self.snapshot() as snap:
            report = snap.get_report(fund_id)
            if report is None:
                raise UnknownFundError(fund_id)
            return report

    def has_report(self, fund_id: str) -> bool:
        with self.snapshot() as snap:
            return snap.has_report(fund_id)

    def list_reports(self) -> list[dict]:
        with self.snapshot() as snap:
            return snap.list_reports()

    def list_registered_funds(self) -> list[str]:
        with self.snapshot() as snap:
            return snap.list_registered_funds()


class Snapshot:
    """Read-only view pinned to one committed commit_seq."""

    def __init__(self, conn: sqlite3.Connection, version: int):
        self._conn = conn
        self.version = version
        self._registry: dict[str, bool] = {}
        self._reports: dict[str, StoredReport | None] = {}

    def is_registered(self, fund_id: str) -> bool:
        if fund_id not in self._registry:
            row = self._conn.execute(
                "SELECT 1 FROM funds WHERE fund_id = ?", (fund_id,)
            ).fetchone()
            self._registry[fund_id] = row is not None
        return self._registry[fund_id]

    def has_report(self, fund_id: str) -> bool:
        return self.get_report(fund_id) is not None

    def get_report(self, fund_id: str) -> StoredReport | None:
        if fund_id in self._reports:
            return self._reports[fund_id]
        row = self._conn.execute(
            "SELECT fund_id, version, commit_seq, updated_at "
            "FROM fund_reports WHERE fund_id = ?",
            (fund_id,),
        ).fetchone()
        if row is None:
            self._reports[fund_id] = None
            return None
        holding_rows = self._conn.execute(
            "SELECT security_id, weight_num, weight_den FROM report_holdings "
            "WHERE fund_id = ? ORDER BY security_id",
            (fund_id,),
        ).fetchall()
        report = StoredReport(
            fund_id=row["fund_id"],
            version=int(row["version"]),
            commit_seq=int(row["commit_seq"]),
            updated_at=row["updated_at"],
            holdings=tuple(
                (
                    h["security_id"],
                    Fraction(int(h["weight_num"]), int(h["weight_den"])),
                )
                for h in holding_rows
            ),
        )
        self._reports[fund_id] = report
        return report

    def list_reports(self) -> list[dict]:
        rows = self._conn.execute(
            "SELECT fund_id, version, commit_seq, updated_at "
            "FROM fund_reports ORDER BY fund_id"
        ).fetchall()
        return [dict(row) for row in rows]

    def list_registered_funds(self) -> list[str]:
        rows = self._conn.execute(
            "SELECT fund_id FROM funds ORDER BY fund_id"
        ).fetchall()
        return [row["fund_id"] for row in rows]
