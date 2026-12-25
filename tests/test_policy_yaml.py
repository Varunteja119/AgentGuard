from pathlib import Path

import pytest

from app.services.policy_loader import (
    MAX_POLICY_BYTES,
    PolicyError,
    load_policy,
    parse_policy,
)

EXAMPLE = Path(__file__).resolve().parents[1] / "policies" / "shop.yaml"


def test_load_example():
    policy = load_policy(EXAMPLE)
    assert policy.version == 1
    assert policy.refund.automatic_cumulative_limit == 10000
    assert policy.refund.allowed_roles == ["support"]


@pytest.mark.parametrize(
    "document",
    [
        "",
        "version: [",
        "---\nversion: 1\n---\nversion: 2",
        "!!python/object:builtins.object {}",
        "!!map [1, 2]",
        "true: value",
        "version: 1\nrefund: !!str invalid",
    ],
)
def test_invalid_yaml_policy(document):
    with pytest.raises(PolicyError):
        parse_policy(document)


def test_duplicate_key():
    with pytest.raises(PolicyError, match="duplicate policy key"):
        parse_policy(EXAMPLE.read_text() + "version: 1\n")


def test_nested_duplicate():
    document = EXAMPLE.read_text() + "  automatic_cumulative_limit: 99999\n"
    with pytest.raises(PolicyError, match="duplicate policy key"):
        parse_policy(document)


def test_anchors_and_aliases():
    with pytest.raises(PolicyError, match="anchors and aliases"):
        parse_policy("version: &v 1\ncurrency: *v")


def test_oversized_document(tmp_path):
    path = tmp_path / "large.yaml"
    path.write_bytes(b" " * (MAX_POLICY_BYTES + 1))
    with pytest.raises(PolicyError, match="size limit"):
        load_policy(path)


def test_unreadable_policy(tmp_path):
    with pytest.raises(PolicyError):
        load_policy(tmp_path / "missing.yaml")


@pytest.mark.parametrize(
    "amount",
    [
        "010000",
        "0x2710",
        "1:00",
        "10_000",
        "+10000",
        "1.0",
        "1e4",
        '"10000"',
        "!!int 10000",
        "9" * 5000,
    ],
    ids=[
        "octal",
        "hex",
        "sexagesimal",
        "underscore",
        "plus",
        "float",
        "scientific",
        "quoted",
        "explicit-tag",
        "huge-integer",
    ],
)
def test_ambiguous_amount_rejected(amount):
    document = EXAMPLE.read_text().replace(
        "automatic_cumulative_limit: 10000", f"automatic_cumulative_limit: {amount}"
    )
    with pytest.raises(PolicyError):
        parse_policy(document)


@pytest.mark.parametrize("flag", ["yes", "on", "True", "TRUE", '"true"', "1"])
def test_ambiguous_boolean_rejected(flag):
    document = EXAMPLE.read_text().replace(
        "require_approval_above_limit: true", f"require_approval_above_limit: {flag}"
    )
    with pytest.raises(PolicyError):
        parse_policy(document)


@pytest.mark.parametrize("amount", [0, 2**63 - 1])
def test_canonical_decimal_limits(amount):
    document = EXAMPLE.read_text().replace(
        "automatic_cumulative_limit: 10000", f"automatic_cumulative_limit: {amount}"
    )
    assert parse_policy(document).refund.automatic_cumulative_limit == amount
