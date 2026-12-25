import pytest
from pydantic import ValidationError

from app.schemas.policies import PolicyConfig


def sample():
    return {
        "version": 1,
        "currency": "AED",
        "refund": {
            "allowed_roles": ["support"],
            "automatic_cumulative_limit": 10000,
            "require_approval_above_limit": True,
        },
    }


def test_valid_policy():
    policy = PolicyConfig.model_validate(sample())
    assert policy.model_dump() == sample()


@pytest.mark.parametrize("value", [0, 1, 2**63 - 1])
def test_valid_limit(value):
    data = sample()
    data["refund"]["automatic_cumulative_limit"] = value
    assert PolicyConfig.model_validate(data).refund.automatic_cumulative_limit == value


@pytest.mark.parametrize(
    "field,value",
    [
        ("version", 0),
        ("version", "1"),
        ("version", True),
        ("currency", "USD"),
        ("extra", True),
        ("refund", None),
    ],
)
def test_invalid_top_level(field, value):
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate(sample() | {field: value})


@pytest.mark.parametrize(
    "field,value",
    [
        ("automatic_cumulative_limit", -1),
        ("automatic_cumulative_limit", "10000"),
        ("automatic_cumulative_limit", 10000.0),
        ("automatic_cumulative_limit", True),
        ("automatic_cumulative_limit", 2**63),
        ("allowed_roles", []),
        ("allowed_roles", ["support", "support"]),
        ("allowed_roles", ["*"]),
        ("allowed_roles", "support"),
        ("require_approval_above_limit", False),
        ("require_approval_above_limit", "true"),
        ("require_approval_above_limit", 1),
        ("extra", True),
    ],
)
def test_invalid_refund_policy(field, value):
    data = sample()
    data["refund"][field] = value
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate(data)


def test_missing_review_rule():
    data = sample()
    del data["refund"]["require_approval_above_limit"]
    with pytest.raises(ValidationError):
        PolicyConfig.model_validate(data)
