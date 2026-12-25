"""Provider boundary and independent in-memory payment simulator."""

import re
from dataclasses import dataclass
from enum import Enum
from threading import Lock
from typing import Literal, Protocol
from uuid import UUID, uuid4

from app.schemas.actions import REQUEST_ID_PATTERN, Action


@dataclass(frozen=True)
class RefundRequest:
    tenant_id: UUID
    request_id: str
    order_id: str
    amount: int
    currency: str = "AED"

    def __post_init__(self):
        if not isinstance(self.tenant_id, UUID):
            raise TypeError("invalid tenant ID")
        if not isinstance(self.request_id, str) or not re.fullmatch(
            REQUEST_ID_PATTERN, self.request_id
        ):
            raise ValueError("invalid request ID")
        if self.currency != "AED":
            raise ValueError("unsupported currency")
        Action(tool="refund", order=self.order_id, amount=self.amount)


@dataclass(frozen=True)
class RefundReceipt:
    request: RefundRequest
    provider_reference: UUID
    status: Literal["succeeded", "rejected"]


class ProviderTimeout(TimeoutError):
    """Execution is unknown to the caller, not necessarily unsuccessful."""


class ProviderConflict(ValueError):
    """A provider key already belongs to a different refund request."""


class PaymentProvider(Protocol):
    provider_id: UUID
    supports_idempotent_retry: bool

    def refund(self, request: RefundRequest) -> RefundReceipt: ...

    def lookup_refund(
        self, tenant_id: UUID, request_id: str
    ) -> RefundReceipt | None: ...


class MockOutcome(Enum):
    SUCCESS = "success"
    REJECT = "reject"
    TIMEOUT_BEFORE = "timeout_before"
    TIMEOUT_AFTER = "timeout_after"


class MockPaymentProvider:
    """Separate, thread-safe provider state; not persistent across restarts."""

    supports_idempotent_retry = True

    def __init__(self):
        self.provider_id = uuid4()
        self._receipts: dict[tuple[UUID, str], RefundReceipt] = {}
        self._lock = Lock()

    def refund(
        self, request: RefundRequest, *, outcome: MockOutcome = MockOutcome.SUCCESS
    ) -> RefundReceipt:
        if not isinstance(request, RefundRequest) or not isinstance(
            outcome, MockOutcome
        ):
            raise TypeError("invalid provider request or mock outcome")
        key = (request.tenant_id, request.request_id)
        with self._lock:
            prior = self._receipts.get(key)
            if prior is not None:
                if prior.request != request:
                    raise ProviderConflict("provider request ID conflict")
                return prior
            if outcome is MockOutcome.TIMEOUT_BEFORE:
                raise ProviderTimeout("refund response unavailable")
            receipt = RefundReceipt(
                request=request,
                provider_reference=uuid4(),
                status="rejected" if outcome is MockOutcome.REJECT else "succeeded",
            )
            self._receipts[key] = receipt
            if outcome is MockOutcome.TIMEOUT_AFTER:
                raise ProviderTimeout("refund response unavailable")
            return receipt

    def lookup_refund(self, tenant_id: UUID, request_id: str) -> RefundReceipt | None:
        with self._lock:
            return self._receipts.get((tenant_id, request_id))
