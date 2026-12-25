"""Independent SQLite payment simulator; no actual financial transactions."""

import sqlite3
from contextlib import closing
from pathlib import Path
from uuid import UUID, uuid4

from app.services.payment_provider import (
    MockOutcome,
    ProviderConflict,
    ProviderTimeout,
    RefundReceipt,
    RefundRequest,
)

DEFAULT_PROVIDER_PATH = Path(__file__).resolve().parents[2] / "mock-provider.sqlite3"


class DurableMockPaymentProvider:
    supports_idempotent_retry = True

    def __init__(self, path: Path = DEFAULT_PROVIDER_PATH):
        self.path = Path(path).resolve()
        with closing(sqlite3.connect(self.path, timeout=5)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "CREATE TABLE IF NOT EXISTS identity (singleton INTEGER PRIMARY KEY CHECK (singleton=1), provider_id TEXT NOT NULL)"
            )
            db.execute("INSERT OR IGNORE INTO identity VALUES (1, ?)", (str(uuid4()),))
            db.execute("""CREATE TABLE IF NOT EXISTS receipts (
                tenant_id TEXT NOT NULL, request_id TEXT NOT NULL, order_id TEXT NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0), currency TEXT NOT NULL CHECK (currency='AED'),
                provider_reference TEXT NOT NULL UNIQUE, status TEXT NOT NULL CHECK (status IN ('succeeded', 'rejected')),
                PRIMARY KEY (tenant_id, request_id))""")
            self.provider_id = UUID(
                db.execute(
                    "SELECT provider_id FROM identity WHERE singleton=1"
                ).fetchone()[0]
            )

    def _connect(self):
        # A removed database must not silently become a new provider.
        return sqlite3.connect(f"{self.path.as_uri()}?mode=rw", uri=True, timeout=5)

    def _check_identity(self, db):
        row = db.execute(
            "SELECT provider_id FROM identity WHERE singleton=1"
        ).fetchone()
        if row is None or row[0] != str(self.provider_id):
            raise ProviderConflict("provider identity changed")

    @staticmethod
    def _lookup(db, tenant_id, request_id):
        row = db.execute(
            "SELECT order_id, amount, currency, provider_reference, status FROM receipts WHERE tenant_id=? AND request_id=?",
            (str(tenant_id), request_id),
        ).fetchone()
        if row is None:
            return None
        return RefundReceipt(
            RefundRequest(tenant_id, request_id, row[0], row[1], row[2]),
            UUID(row[3]),
            row[4],
        )

    def lookup_refund(self, tenant_id: UUID, request_id: str) -> RefundReceipt | None:
        with closing(self._connect()) as db, db:
            db.execute("BEGIN")
            self._check_identity(db)
            return self._lookup(db, tenant_id, request_id)

    def refund(
        self, request: RefundRequest, *, outcome: MockOutcome = MockOutcome.SUCCESS
    ) -> RefundReceipt:
        if not isinstance(request, RefundRequest) or not isinstance(
            outcome, MockOutcome
        ):
            raise TypeError("invalid provider request or mock outcome")
        with closing(self._connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_identity(db)
            prior = self._lookup(db, request.tenant_id, request.request_id)
            if prior is not None:
                if prior.request != request:
                    raise ProviderConflict("provider request ID conflict")
                return prior
            if outcome is MockOutcome.TIMEOUT_BEFORE:
                raise ProviderTimeout("refund response unavailable")
            receipt = RefundReceipt(
                request,
                uuid4(),
                "rejected" if outcome is MockOutcome.REJECT else "succeeded",
            )
            db.execute(
                "INSERT INTO receipts VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    str(request.tenant_id),
                    request.request_id,
                    request.order_id,
                    request.amount,
                    request.currency,
                    str(receipt.provider_reference),
                    receipt.status,
                ),
            )
        # Simulate loss of the response after the independent transaction commits.
        if outcome is MockOutcome.TIMEOUT_AFTER:
            raise ProviderTimeout("refund response unavailable")
        return receipt
