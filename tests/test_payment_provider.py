from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from shutil import copyfile
from uuid import uuid4

import pytest

from app.services.durable_provider import DurableMockPaymentProvider
from app.services.payment_provider import (
    MockOutcome,
    MockPaymentProvider,
    ProviderConflict,
    ProviderTimeout,
    RefundRequest,
)


@pytest.fixture
def request_data():
    return RefundRequest(uuid4(), "refund-1", "A", 8000)


def test_success_and_lookup(request_data):
    provider = MockPaymentProvider()
    assert (
        provider.lookup_refund(request_data.tenant_id, request_data.request_id) is None
    )
    receipt = provider.refund(request_data)
    assert receipt.status == "succeeded"
    assert receipt.request == request_data
    assert (
        provider.lookup_refund(request_data.tenant_id, request_data.request_id)
        == receipt
    )


def test_rejection_is_terminal(request_data):
    provider = MockPaymentProvider()
    receipt = provider.refund(request_data, outcome=MockOutcome.REJECT)
    assert receipt.status == "rejected"
    assert provider.refund(request_data) == receipt
    assert (
        provider.lookup_refund(request_data.tenant_id, request_data.request_id)
        == receipt
    )


@pytest.mark.parametrize(
    "outcome, recorded",
    [
        (MockOutcome.TIMEOUT_BEFORE, False),
        (MockOutcome.TIMEOUT_AFTER, True),
    ],
)
def test_timeout_does_not_prove_failure(request_data, outcome, recorded):
    provider = MockPaymentProvider()
    with pytest.raises(ProviderTimeout, match="response unavailable"):
        provider.refund(request_data, outcome=outcome)
    receipt = provider.lookup_refund(request_data.tenant_id, request_data.request_id)
    if recorded:
        assert receipt.status == "succeeded"
        assert provider.refund(request_data) == receipt
    else:
        assert receipt is None
        assert provider.refund(request_data).status == "succeeded"


@pytest.mark.parametrize("changes", [{"amount": 9000}, {"order_id": "B"}])
def test_conflicting_payload(request_data, changes):
    provider = MockPaymentProvider()
    receipt = provider.refund(request_data)
    with pytest.raises(ProviderConflict):
        provider.refund(replace(request_data, **changes))
    assert provider.refund(request_data) == receipt


def test_tenant_isolation(request_data):
    provider = MockPaymentProvider()
    receipt = provider.refund(request_data)
    other = replace(request_data, tenant_id=uuid4())
    assert provider.lookup_refund(other.tenant_id, other.request_id) is None
    assert provider.refund(other).provider_reference != receipt.provider_reference


def test_concurrent_refunds_share_one_receipt(request_data):
    provider = MockPaymentProvider()
    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(pool.map(provider.refund, [request_data] * 20))
    assert len({receipt.provider_reference for receipt in receipts}) == 1


@pytest.mark.parametrize(
    "changes",
    [
        {"tenant_id": "invalid"},
        {"request_id": ""},
        {"order_id": " "},
        {"amount": 0},
        {"amount": True},
        {"amount": 2**63},
        {"currency": "USD"},
    ],
)
def test_invalid_request(request_data, changes):
    with pytest.raises((ValueError, TypeError)):
        replace(request_data, **changes)


@pytest.mark.parametrize(
    "outcome, recorded",
    [(MockOutcome.TIMEOUT_BEFORE, False), (MockOutcome.TIMEOUT_AFTER, True)],
)
def test_durable_timeout_survives_restart(tmp_path, request_data, outcome, recorded):
    path = tmp_path / "provider.sqlite3"
    first = DurableMockPaymentProvider(path)
    with pytest.raises(ProviderTimeout):
        first.refund(request_data, outcome=outcome)
    reopened = DurableMockPaymentProvider(path)
    assert reopened.provider_id == first.provider_id
    receipt = reopened.lookup_refund(request_data.tenant_id, request_data.request_id)
    if recorded:
        assert receipt.status == "succeeded"
        assert reopened.refund(request_data) == receipt
    else:
        assert receipt is None
        assert reopened.refund(request_data).status == "succeeded"


def test_durable_conflict_rejection_and_isolation(tmp_path, request_data):
    path = tmp_path / "provider.sqlite3"
    receipt = DurableMockPaymentProvider(path).refund(
        request_data, outcome=MockOutcome.REJECT
    )
    provider = DurableMockPaymentProvider(path)
    assert provider.refund(request_data) == receipt
    with pytest.raises(ProviderConflict):
        provider.refund(replace(request_data, amount=9000))
    other = replace(request_data, tenant_id=uuid4())
    assert provider.lookup_refund(other.tenant_id, other.request_id) is None
    assert provider.refund(other).provider_reference != receipt.provider_reference
    assert (
        DurableMockPaymentProvider(tmp_path / "other.sqlite3").provider_id
        != provider.provider_id
    )


def test_durable_concurrent_retries(tmp_path, request_data):
    path = tmp_path / "provider.sqlite3"
    providers = [DurableMockPaymentProvider(path) for _ in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        receipts = list(
            pool.map(lambda provider: provider.refund(request_data), providers)
        )
    assert len({receipt.provider_reference for receipt in receipts}) == 1


def test_replaced_provider_database_cannot_execute_under_old_identity(
    tmp_path, request_data
):
    original = DurableMockPaymentProvider(tmp_path / "original.sqlite3")
    replacement = DurableMockPaymentProvider(tmp_path / "replacement.sqlite3")
    copyfile(replacement.path, original.path)
    with pytest.raises(ProviderConflict, match="provider identity changed"):
        original.refund(request_data)
    reopened = DurableMockPaymentProvider(original.path)
    assert reopened.provider_id == replacement.provider_id
    assert (
        reopened.lookup_refund(request_data.tenant_id, request_data.request_id) is None
    )
